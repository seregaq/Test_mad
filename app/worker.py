"""Durable job dispatcher. Network calls never hold a financial transaction."""

import logging
import os
import random
import time
from uuid import UUID, uuid4

import httpx

from .db import engine, execute, one
from .finance import apply_snapshot, finalize_run, handle_source, lock_payment, pay

LEASE = int(os.getenv("LEASE_SECONDS", "30"))
CLIENT = httpx.Client(
    base_url=os.environ["OPERATOR_URL"] + "/internal/",
    headers={"X-Secret": os.environ["WEBHOOK_SECRET"]},
    timeout=6,
    trust_env=False,
)
CLAIM = """
WITH candidate AS (
 SELECT j.id FROM jobs j LEFT JOIN payment_commands c ON c.id=j.command_id
 WHERE ((j.status IN ('pending','retry') AND j.available_at<=clock_timestamp())
      OR (j.status='processing' AND j.lease_until<=clock_timestamp()))
 AND (j.kind<>'pay_order' OR (c.status='pending' AND NOT EXISTS (
   SELECT 1 FROM payment_commands h WHERE h.wallet_id=c.wallet_id
   AND h.status='pending' AND h.sequence_no<c.sequence_no)))
 AND (j.kind<>'cancel_payment' OR NOT EXISTS (
    SELECT 1 FROM jobs x WHERE x.payment_id=j.payment_id AND x.kind='create_payment'
    AND x.status NOT IN ('completed','failed')))
 ORDER BY j.available_at,j.id LIMIT 1 FOR UPDATE OF j SKIP LOCKED
)
UPDATE jobs j SET status='processing', lease_owner=:worker, lease_version=lease_version+1,
 lease_until=clock_timestamp()+make_interval(secs=>:seconds),attempt_count=attempt_count+1
FROM candidate WHERE j.id=candidate.id RETURNING j.*
"""


class LostLease(Exception):
    pass


def claim():
    with engine.begin() as db:
        return one(db, CLAIM, worker=uuid4(), seconds=LEASE)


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
            json=dict(merchant_payment_id=pid, amount_cents=p["amount_cents"], currency="USD"),
        )
    elif kind == "cancel_payment":
        response = CLIENT.post(
            f"payments/{pid}/cancel", json=dict(cancel_request_id=str(p["cancel_request_id"]))
        )
        if response.status_code == 404 and p["provider_payment_id"] is None:
            return p, None
    else:
        response = CLIENT.post(
            "refunds",
            json=dict(
                merchant_refund_id=str(p["rid"]),
                provider_payment_id=str(p["provider_payment_id"]),
                amount_cents=p["amount_cents"],
            ),
        )
    return p, response.raise_for_status().json()


def perform(j):
    kind = j["kind"]
    if kind in ("create_payment", "cancel_payment", "refund"):
        original, s = external(j)
    with engine.begin() as db:
        if kind == "pay_order":
            pay(db, j)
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
            elif s["status"] != "succeeded" or p["cancel_request_id"]:
                if apply_snapshot(db, p, s, None) == "review":
                    raise RuntimeError("Unexpected external response")
            # If a retry of create discovers success, the webhook or scanner owns the credit.
        finish(db, j)


def retry(j, exc):
    external_error = isinstance(exc, httpx.HTTPError) and (
        not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code >= 500
    )
    dead = j["attempt_count"] >= 8 and not external_error
    with engine.begin() as db:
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
            min(60, 2 ** min(6, j["attempt_count"] - 1)) + random.random(),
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
                logging.exception("job %s", job["id"])
                retry(job, exc)
        except LostLease:
            logging.warning("Lease expired. Transaction rolled back.")
        except Exception:
            logging.exception("Worker error")
            time.sleep(1)


if __name__ == "__main__":
    main()
