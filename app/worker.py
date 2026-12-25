"""Durable job dispatcher. Network calls never hold a financial transaction."""

import logging
import os
import random
import time
from uuid import UUID, uuid4

import httpx

from .db import engine, execute, one
from .finance import apply_snapshot, finalize_run, handle_source, lock_command, lock_payment, pay

log = logging.getLogger(__name__)
LEASE = int(os.getenv("LEASE_SECONDS", "30"))
MAX_ATTEMPTS = 8
PAYMENT_WAIT = max(1, int(os.getenv("PAYMENT_WAIT_SECONDS", "300")))
CLIENT = httpx.Client(
    base_url=os.environ["OPERATOR_URL"] + "/internal/",
    headers={"X-Secret": os.environ["WEBHOOK_SECRET"]},
    timeout=6,
    trust_env=False,
)
CLAIM = """
WITH candidate AS (
 SELECT j.id FROM jobs j LEFT JOIN payment_commands c ON c.id=j.command_id
 WHERE ((j.status IN ('pending','retry') AND (j.available_at<=clock_timestamp()
           OR (j.kind='pay_order' AND COALESCE(j.restarted_at,j.created_at)
               <=now()-make_interval(secs=>:wait))))
      OR (j.status='processing' AND j.lease_until<=clock_timestamp()))
 AND (j.kind<>'pay_order' OR (c.status IN ('pending','processing') AND NOT EXISTS (
   SELECT 1 FROM payment_commands h WHERE h.wallet_id=c.wallet_id
   AND h.status IN ('pending','processing','manual_review') AND h.sequence_no<c.sequence_no)))
 AND (j.kind<>'cancel_payment' OR NOT EXISTS (
    SELECT 1 FROM jobs x WHERE x.payment_id=j.payment_id AND x.kind='create_payment'
    AND x.status NOT IN ('completed','failed')))
 ORDER BY j.available_at,j.id LIMIT 1 FOR UPDATE OF j SKIP LOCKED
)
UPDATE jobs j SET status='processing', lease_owner=:worker, lease_version=lease_version+1,
 lease_until=clock_timestamp()+make_interval(secs=>:seconds),attempt_count=attempt_count+1
FROM candidate WHERE j.id=candidate.id RETURNING j.*,
 COALESCE(j.restarted_at,j.created_at)<=now()-make_interval(secs=>:wait) AS overdue
"""


class LostLease(Exception):
    pass


class PaymentRolledBack(Exception):
    """The payment failed before COMMIT and rollback succeeded."""


def claim():
    with engine.begin() as db:
        job = one(db, CLAIM, worker=uuid4(), seconds=LEASE, wait=PAYMENT_WAIT)
        if job and job["command_id"]:
            execute(
                db,
                """UPDATE payment_commands SET status='processing'
                WHERE id=:id AND status='pending'""",
                id=job["command_id"],
            )
        return job


def finish(db, j, state="completed", error=None, delay=0):
    ok = one(
        db,
        """UPDATE jobs SET status=:state,lease_until=NULL,lease_owner=NULL,
        completed_at=CASE WHEN :state<>'retry' THEN clock_timestamp() END,
        last_error=:error,available_at=clock_timestamp()+make_interval(secs=>:delay)
        WHERE id=:id AND status='processing' AND lease_owner=:owner AND lease_version=:version
        AND lease_until>clock_timestamp() RETURNING id""",
        state=state,
        error=error,
        delay=delay,
        id=j["id"],
        owner=j["lease_owner"],
        version=j["lease_version"],
    )
    if not ok:
        raise LostLease()


def external(j):
    kind = j["kind"]
    with engine.connect() as db:
        if kind == "refund":
            p = one(
                db,
                """SELECT p.*,r.id rid FROM payments p JOIN refunds r ON r.payment_id=p.id
             WHERE r.id=:id""",
                id=j["refund_id"],
            )
        else:
            p = one(db, "SELECT * FROM payments WHERE id=:id", id=j["payment_id"])
    pid = str(p["id"])
    if kind == "create_payment":
        if p["cancel_request_id"] or p["provider_payment_id"]:
            return p, None
        response = CLIENT.post(
            "payments",
            json={"merchant_payment_id": pid, "amount_cents": p["amount_cents"], "currency": "USD"},
        )
    elif kind == "cancel_payment":
        response = CLIENT.post(
            f"payments/{pid}/cancel", json={"cancel_request_id": str(p["cancel_request_id"])}
        )
        if response.status_code == 404 and p["provider_payment_id"] is None:
            return p, None
    else:
        response = CLIENT.post(
            "refunds",
            json={
                "merchant_refund_id": str(p["rid"]),
                "provider_payment_id": str(p["provider_payment_id"]),
                "amount_cents": p["amount_cents"],
            },
        )
    return p, response.raise_for_status().json()


def perform(j):
    kind = j["kind"]
    if kind in ("create_payment", "cancel_payment", "refund"):
        original, s = external(j)
    with engine.begin() as db:
        if kind == "pay_order":
            if j["overdue"] or j["attempt_count"] > MAX_ATTEMPTS:
                payment_error(db, j, "Превышен срок ожидания или лимит попыток", rolled_back=True)
                return
            try:
                pay(db, j)
            except Exception as exc:
                # Exceptions during rollback or the later COMMIT are not proof
                # of a rollback. They must take the manual-review path.
                db.rollback()
                raise PaymentRolledBack(str(exc)) from exc
        elif kind in ("webhook", "repair"):
            handle_source(db, j)
        elif s:
            p = lock_payment(db, original["id"])
            if kind == "refund":
                if (
                    s["status"] != "succeeded"
                    or UUID(s["merchant_refund_id"]) != j["refund_id"]
                    or p["status"] != "refund_pending"
                ):
                    raise RuntimeError("Refund not confirmed")
                execute(
                    db,
                    "UPDATE refunds SET status='succeeded',provider_refund_id=:ext,completed_at=clock_timestamp() WHERE id=:id",
                    ext=UUID(s["provider_refund_id"]),
                    id=j["refund_id"],
                )
                execute(db, "UPDATE payments SET status='refunded' WHERE id=:id", id=p["id"])
            elif (s["status"] != "succeeded" or p["cancel_request_id"]) and apply_snapshot(
                db, p, s, None
            ) == "review":
                raise RuntimeError("Unexpected external response")
            # If a retry of create discovers success, the webhook or scanner owns the credit.
        finish(db, j)


def payment_error(db, j, error, *, rolled_back):
    wallet, order, cmd, debit = lock_command(db, j["command_id"])
    if not cmd or cmd["id"] != j["command_id"] or cmd["status"] != "processing":
        raise LostLease()
    if not rolled_back or debit or order["status"] != "payment_pending":
        status = "manual_review"
        log.error("Оплаты кошелька %s заблокированы, задание %s", wallet["id"], j["id"])
    elif j["overdue"] or j["attempt_count"] >= MAX_ATTEMPTS:
        status = "technical_failure"
    else:
        status = "pending"
    execute(
        db,
        """UPDATE payment_commands SET status=:status,
        completed_at=CASE WHEN :status='technical_failure' THEN clock_timestamp() END
        WHERE id=:id""",
        status=status,
        id=cmd["id"],
    )
    if status != "pending" and order["status"] == "payment_pending":
        execute(db, "UPDATE orders SET status=:s WHERE id=:id", s=status, id=order["id"])
    # The lease fence also covers the command and order changes above.
    finish(db, j, "retry" if status == "pending" else "failed", error, backoff(j))


def backoff(j):
    return min(60, 2 ** min(6, j["attempt_count"] - 1)) + random.random()


def retry(j, exc):
    external_error = isinstance(exc, httpx.HTTPError) and (
        not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code >= 500
    )
    dead = j["attempt_count"] >= MAX_ATTEMPTS and not external_error
    with engine.begin() as db:
        if j["kind"] == "pay_order":
            payment_error(db, j, str(exc)[:400], rolled_back=isinstance(exc, PaymentRolledBack))
            return
        if dead and j["item_id"]:
            item = one(
                db,
                """UPDATE reconciliation_items SET resolution='error',resolved_at=now(),
                error_code='job_failed' WHERE id=:id RETURNING run_id""",
                id=j["item_id"],
            )
            execute(
                db,
                "UPDATE reconciliation_runs SET error_count=error_count+1 WHERE id=:id",
                id=item["run_id"],
            )
            finalize_run(db, item["run_id"])
        if dead and j["refund_id"]:
            execute(db, "UPDATE refunds SET status='review' WHERE id=:id", id=j["refund_id"])
        finish(
            db,
            j,
            "failed" if dead else "retry",
            str(exc)[:400],
            backoff(j),
        )


def main():
    logging.basicConfig(level=logging.WARNING)
    while True:
        try:
            job = claim()
            if not job:
                time.sleep(0.12)
                continue
            try:
                perform(job)
            except LostLease:
                raise
            except Exception as exc:
                log.exception("job %s", job["id"])
                retry(job, exc)
        except LostLease:
            log.warning("Lease expired. Transaction rolled back.")
        except Exception:
            log.exception("Worker error")
            time.sleep(1)


if __name__ == "__main__":
    main()
