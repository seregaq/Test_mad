"""Financial writes. All functions use the caller's single fenced transaction."""

from datetime import datetime
from uuid import UUID

from .db import execute, one


def lock_wallet(db, w):
    return one(db, "SELECT * FROM wallets WHERE id=:w FOR UPDATE", w=w)


def post(db, w, amount, payment=None, order=None):
    if (payment is None) == (order is None) or amount <= 0:
        raise ValueError("Invalid posting")
    delta = amount if payment else -amount
    result = one(
        db,
        """UPDATE wallets SET balance_cents=balance_cents+:d,last_entry_no=last_entry_no+1
        WHERE id=:w AND balance_cents+:d>=0 RETURNING last_entry_no,balance_cents""",
        d=delta,
        w=w,
    )
    if not result:
        raise RuntimeError("Unexpected balance change")
    # Never suppress uniqueness conflicts here. All previous changes must roll back.
    execute(
        db,
        """INSERT INTO ledger_entries(wallet_id,entry_no,payment_id,order_id,amount_cents,balance_after_cents)
         VALUES(:w,:n,:p,:o,:amount,:balance)""",
        w=w,
        n=result["last_entry_no"],
        p=payment,
        o=order,
        amount=amount,
        balance=result["balance_cents"],
    )


def lock_command(db, command_id):
    """Lock in registration order, including for failure handling and manual requeue."""
    c = one(db, "SELECT wallet_id,order_id FROM payment_commands WHERE id=:id", id=command_id)
    w = c["wallet_id"]
    wallet = lock_wallet(db, w)
    target = one(db, "SELECT * FROM orders WHERE id=:id FOR UPDATE", id=c["order_id"])
    cmd = one(
        db,
        """SELECT * FROM payment_commands WHERE wallet_id=:w
        AND status IN ('pending','processing','manual_review')
        ORDER BY sequence_no LIMIT 1 FOR UPDATE""",
        w=w,
    )
    debit = one(db, "SELECT entry_no FROM ledger_entries WHERE order_id=:id", id=target["id"])
    return wallet, target, cmd, debit


def pay(db, j):
    wallet, target, cmd, debit = lock_command(db, j["command_id"])
    if (
        not cmd
        or cmd["id"] != j["command_id"]
        or cmd["status"] != "processing"
        or target["status"] != "payment_pending"
        or debit
    ):
        raise RuntimeError("Stale command or invalid FIFO position")
    enough = wallet["balance_cents"] >= cmd["amount_cents"]
    if enough:
        post(db, wallet["id"], cmd["amount_cents"], order=target["id"])
    execute(
        db,
        """UPDATE orders SET status=:st,paid_at=CASE WHEN :ok THEN clock_timestamp() END WHERE id=:id""",
        st="paid" if enough else "rejected",
        ok=enough,
        id=target["id"],
    )
    execute(
        db,
        """UPDATE payment_commands SET status=:st,rejection_reason=:reason,completed_at=clock_timestamp()
             WHERE id=:id""",
        st="succeeded" if enough else "rejected",
        reason=None if enough else "insufficient_funds",
        id=cmd["id"],
    )


def lock_payment(db, pid):
    w = one(db, "SELECT wallet_id FROM payments WHERE id=:id", id=pid)["wallet_id"]
    lock_wallet(db, w)
    return one(db, "SELECT * FROM payments WHERE id=:id FOR UPDATE", id=pid)


def classify(p, s):
    if (
        str(p["id"]) != s["merchant_payment_id"]
        or p["provider_payment_id"]
        and str(p["provider_payment_id"]) != s["provider_payment_id"]
        or p["amount_cents"] != s["amount_cents"]
        or s["currency"] != "USD"
    ):
        return "review"
    old = p["provider_status"]
    previous = p["provider_version"] or 0
    status = s["status"]
    if s["version"] < previous:
        return "stale"
    if s["version"] == previous and (
        old != status
        or p["provider_paid_at"] != (datetime.fromisoformat(s["paid_at"]) if s["paid_at"] else None)
    ):
        return "review"
    if (
        old in ("succeeded", "declined", "cancelled")
        and old != status
        and not (old == "cancelled" and p["cancel_reason"] == "customer" and status == "succeeded")
    ):
        return "review"
    if old == "pending" and status == "created":
        return "review"
    if (status == "succeeded") != bool(s["paid_at"]) or p["status"] == "review":
        return "review"
    if status == "succeeded":
        if p["status"] == "credited" or p["status"] in ("refund_pending", "refunded"):
            return "duplicate"
        if p["cancel_reason"] == "customer":
            return "refund_started"
        return "recovered" if p["status"] in ("pending", "created") else "review"
    if status in ("cancelled", "declined") and p["status"] in ("pending", "created"):
        return "cancelled"
    return "aligned" if previous < s["version"] else "duplicate"


def apply_snapshot(db, p, s, source):
    action = classify(p, s)
    if action in ("review", "stale"):
        return action
    pid = p["id"]
    entry = one(db, "SELECT entry_no FROM ledger_entries WHERE payment_id=:id", id=pid)
    refund = one(db, "SELECT id FROM refunds WHERE payment_id=:id", id=pid)
    if bool(entry) != (p["status"] == "credited") or bool(refund) != (
        p["status"] in ("refund_pending", "refunded")
    ):
        return "review"
    if action == "recovered":
        post(db, p["wallet_id"], p["credit_cents"], payment=pid)
    if action == "refund_started":
        r = one(
            db,
            """INSERT INTO refunds(id,payment_id,amount_cents)
          VALUES(gen_random_uuid(),:p,:amount) RETURNING id""",
            p=pid,
            amount=p["amount_cents"],
        )
        execute(
            db,
            "INSERT INTO jobs(id,kind,refund_id) VALUES(gen_random_uuid(),'refund',:rid)",
            rid=r["id"],
        )
    status = {
        "recovered": "credited",
        "refund_started": "refund_pending",
        "cancelled": "cancelled",
    }.get(action, "pending" if p["status"] == "created" else p["status"])
    execute(
        db,
        """UPDATE payments SET provider_payment_id=:ext,provider_status=:ps,provider_version=:ver,
        provider_updated_at=:updated,provider_paid_at=:paid,status=:st,
        credited_at=CASE WHEN :credit THEN clock_timestamp() ELSE credited_at END,
        credit_source=CASE WHEN :credit THEN :src ELSE credit_source END,
        cancelled_at=CASE WHEN :cancel THEN clock_timestamp() ELSE cancelled_at END,
        cancel_reason=CASE WHEN :cancel THEN :reason ELSE cancel_reason END WHERE id=:id""",
        ext=UUID(s["provider_payment_id"]),
        ps=s["status"],
        ver=s["version"],
        updated=s["updated_at"],
        paid=s["paid_at"],
        st=status,
        credit=action == "recovered",
        src=source,
        cancel=action == "cancelled",
        reason="declined" if s["status"] == "declined" else "provider",
        id=pid,
    )
    return action


def finalize_run(db, run):
    r = one(db, "SELECT * FROM reconciliation_runs WHERE id=:id FOR UPDATE", id=run)
    if r["status"] == "processing" and not one(
        db,
        "SELECT 1 FROM reconciliation_items WHERE run_id=:id AND resolution='open' LIMIT 1",
        id=run,
    ):
        execute(
            db,
            """UPDATE reconciliation_runs SET finished_at=clock_timestamp(),
          status=CASE WHEN error_count>0 THEN 'partial' ELSE 'completed' END WHERE id=:id""",
            id=run,
        )


def handle_source(db, j):
    webhook = j["kind"] == "webhook"
    if webhook:
        src = one(db, "SELECT * FROM webhook_events WHERE event_id=:id", id=j["event_id"])
        snapshot = src["snapshot"]
    else:
        src = one(db, "SELECT * FROM reconciliation_items WHERE id=:id FOR UPDATE", id=j["item_id"])
        # A newer version can arrive while the only repair job is queued. The
        # scheduler locks this same owner before linking another observation.
        newer = one(
            db,
            """SELECT snapshot FROM reconciliation_items
            WHERE repair_item_id=:id AND provider_version>:version
            ORDER BY provider_version DESC LIMIT 1""",
            id=j["item_id"],
            version=src["provider_version"],
        )
        snapshot = (newer or src)["snapshot"]
    p = lock_payment(db, src["payment_id"])
    action = apply_snapshot(db, p, snapshot, "webhook" if webhook else "reconciliation")
    if webhook:
        execute(
            db,
            "UPDATE webhook_events SET result=:r,processed_at=clock_timestamp() WHERE event_id=:id",
            r=action if action in ("duplicate", "stale", "review") else "applied",
            id=j["event_id"],
        )
        return
    value = p["credit_cents"] if action == "recovered" else 0
    result = "already_resolved" if action in ("duplicate", "stale") else action
    execute(
        db,
        """UPDATE reconciliation_items SET resolution=:r,recovered_cents=:v,
         local_after=(SELECT status FROM payments WHERE id=:p), resolved_at=clock_timestamp()
         WHERE id=:id""",
        r=result,
        v=value,
        p=p["id"],
        id=j["item_id"],
    )
    run = src["run_id"]
    execute(
        db,
        """UPDATE reconciliation_runs SET recovered_count=recovered_count+:n,
        recovered_cents=recovered_cents+:v,cancelled_count=cancelled_count+:c,
        refund_count=refund_count+:f,error_count=error_count+:e WHERE id=:id""",
        id=run,
        n=int(value > 0),
        v=value,
        c=int(action == "cancelled"),
        f=int(action == "refund_started"),
        e=int(action == "review"),
    )
    finalize_run(db, run)
