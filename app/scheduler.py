"""Automatic full scan, single-flight on a dedicated PostgreSQL session."""

import json
import logging
import os
import time
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from .contracts import Hook
from .db import engine, execute, one
from .finance import classify, finalize_run
from .worker import CLIENT

INTERVAL = max(1, float(os.getenv("SCAN_INTERVAL", "15")))
# NullPool physically closes the session on exit. Never reconnect under an old run ID.
scanner = create_engine(
    engine.url,
    poolclass=NullPool,
    connect_args={
        "options": "-c search_path=store,pg_catalog -c timezone=UTC -c lock_timeout=5000"
    },
)


def record(db, run, p, s, kind, error=None):
    pid = p["id"] if p else None
    item = one(
        db,
        """INSERT INTO reconciliation_items(id,run_id,payment_id,provider_payment_id,kind,
        local_before,provider_version,snapshot,resolution,resolved_at,error_code,error_message)
        VALUES(gen_random_uuid(),:run,:p,:ext,:kind,:before,:version,CAST(:snap AS jsonb),:result,
        CASE WHEN :bad THEN clock_timestamp() END,:code,:error)
        ON CONFLICT DO NOTHING RETURNING id""",
        run=run,
        p=pid,
        ext=UUID(s["provider_payment_id"]) if s else None,
        kind=kind,
        before=p["status"] if p else None,
        version=s["version"] if s else None,
        snap=json.dumps(s) if s else None,
        result="error" if error else "open",
        bad=bool(error),
        code=kind if error else None,
        error=error,
    )
    if item and not error:
        execute(
            db,
            "INSERT INTO jobs(id,kind,item_id) VALUES(gen_random_uuid(),'repair',:item)",
            item=item["id"],
        )


def batch(db, run, items):
    bad = matched = 0
    local = (
        {
            p["id"]: p
            for p in execute(
                db,
                """SELECT p.*, l.entry_no AS posting FROM payments p
        LEFT JOIN ledger_entries l ON l.payment_id=p.id WHERE p.id=ANY(:ids)""",
                ids=[UUID(s["merchant_payment_id"]) for s in items],
            ).mappings()
        }
        if items
        else {}
    )
    for s in items:
        p = local.get(UUID(s["merchant_payment_id"]))
        try:
            if not p:
                record(db, run, None, s, "unlinked", "Неизвестный платёж")
                bad += 1
                continue
            act = classify(p, s)
            if bool(p["posting"]) != (p["status"] == "credited"):
                act = "review"
            if act in ("duplicate", "stale"):
                matched += 1
                continue
            kind = {
                "recovered": "missing_credit",
                "cancelled": "declined",
                "refund_started": "late_success",
                "review": "mismatch",
            }.get(act, "state_lag")
            with db.begin_nested():
                record(db, run, p, s, kind, "Противоречие данных" if act == "review" else None)
            bad += int(act == "review")
        except Exception as exc:
            with db.begin_nested():
                record(db, run, p, None, "check_error", str(exc)[:240])
            bad += 1
    execute(
        db,
        """UPDATE reconciliation_runs SET checked_count=checked_count+:n,matched_count=matched_count+:m,
         discrepancy_count=discrepancy_count+:d,error_count=error_count+:e WHERE id=:r AND status='running'""",
        n=len(items),
        m=matched,
        d=len(items) - matched,
        e=bad,
        r=run,
    )


def scan():
    run = uuid4()
    with scanner.connect() as db:
        with db.begin():
            if not one(db, "SELECT pg_try_advisory_lock(427601) AS ok")["ok"]:
                return False
            execute(
                db,
                """UPDATE reconciliation_runs SET status='interrupted',finished_at=clock_timestamp()
                          WHERE status='running'""",
            )
            start = one(
                db, "INSERT INTO reconciliation_runs(id) VALUES(:r) RETURNING started_at", r=run
            )["started_at"]
            execute(db, "CREATE TEMP TABLE seen(id uuid PRIMARY KEY)")
        try:
            params = {"limit": 500}
            while True:
                page = CLIENT.get("scan", params=params).raise_for_status().json()
                with db.begin():
                    valid = []
                    for entry in page["items"]:
                        try:
                            hook = Hook.model_validate(entry)
                        except ValidationError:
                            record(
                                db, run, None, None, "check_error", "Некорректный снимок оператора"
                            )
                            execute(
                                db,
                                "UPDATE reconciliation_runs SET error_count=error_count+1,checked_count=checked_count+1,discrepancy_count=discrepancy_count+1 WHERE id=:r",
                                r=run,
                            )
                            continue
                        valid.append(hook.model_dump(mode="json"))
                    if valid:
                        execute(
                            db,
                            "INSERT INTO seen SELECT unnest(CAST(:ids AS uuid[])) ON CONFLICT DO NOTHING",
                            ids=[UUID(s["merchant_payment_id"]) for s in valid],
                        )
                        batch(db, run, valid)
                if not page["next"]:
                    break
                params["after"] = page["next"]
            with db.begin():
                missing = (
                    execute(
                        db,
                        """SELECT p.* FROM payments p LEFT JOIN seen ON seen.id=p.id
                     WHERE seen.id IS NULL AND p.created_at<:start AND (p.provider_payment_id IS NOT NULL
                     OR p.status IN ('created','pending'))""",
                        start=start,
                    )
                    .mappings()
                    .all()
                )
                for p in missing:
                    record(
                        db,
                        run,
                        p,
                        None,
                        "unlinked",
                        "Нет пары в ответе оператора, требуется повторная проверка",
                    )
                execute(
                    db,
                    """UPDATE reconciliation_runs SET status='processing',scan_finished_at=clock_timestamp(),
                    checked_count=checked_count+:n,error_count=error_count+:n,discrepancy_count=discrepancy_count+:n
                    WHERE id=:r""",
                    n=len(missing),
                    r=run,
                )
                finalize_run(db, run)
        except Exception as exc:
            if not db.invalidated:
                with db.begin():
                    execute(
                        db,
                        """UPDATE reconciliation_runs SET status='failed',finished_at=clock_timestamp(),
                        error_message=:err,error_count=error_count+1 WHERE id=:r AND status='running'""",
                        r=run,
                        err=str(exc)[:300],
                    )
            raise
    return True


if __name__ == "__main__":
    while True:
        try:
            scan()
        except Exception:
            logging.exception("Сбой сверки")
        time.sleep(INTERVAL)
