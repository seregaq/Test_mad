"""Independent, single-flight reconciliation schedules with durable page commits."""

import json
import logging
import os
import time
from datetime import timedelta
from threading import Thread
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from .contracts import Hook
from .db import engine, execute, one
from .finance import classify, finalize_run
from .worker import CLIENT

log = logging.getLogger(__name__)
PAGE_SIZE = 500
PROVIDER = "operator"
INTERVALS = {
    "incremental": max(1, float(os.getenv("SCAN_INTERVAL", "15"))),
    "stuck": max(1, float(os.getenv("STUCK_SCAN_INTERVAL", "120"))),
    "full": max(1, float(os.getenv("FULL_SCAN_INTERVAL", "86400"))),
}
STUCK_AGE = max(1, int(os.getenv("STUCK_PAYMENT_AGE", "300")))
LOCKS = {"incremental": 427601, "stuck": 427602, "full": 427603}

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
    repair = None
    while True:
        result = "error" if error else "already_processing" if repair else "open"
        item = one(
            db,
            """INSERT INTO reconciliation_items(id,run_id,payment_id,provider_payment_id,kind,
            local_before,provider_version,snapshot,resolution,resolved_at,error_code,error_message,
            repair_item_id)
            VALUES(gen_random_uuid(),:run,:p,:ext,:kind,:before,:version,CAST(:snap AS jsonb),
            :result,CASE WHEN :result<>'open' THEN clock_timestamp() END,:code,:error,:repair)
            ON CONFLICT (payment_id) WHERE resolution='open' DO NOTHING RETURNING id""",
            run=run,
            p=pid,
            ext=UUID(s["provider_payment_id"]) if s else None,
            kind=kind,
            before=p["status"] if p else None,
            version=s["version"] if s else None,
            snap=json.dumps(s) if s else None,
            result=result,
            code=kind if error else None,
            error=error,
            repair=repair["id"] if repair else None,
        )
        if item:
            break
        # The worker may have finished between the conflict and this SELECT.
        # If so, try to own the repair again. Otherwise it will see our snapshot.
        repair = one(
            db,
            """SELECT id FROM reconciliation_items
            WHERE payment_id=:p AND resolution='open' FOR UPDATE""",
            p=pid,
        )
    if result == "open":
        execute(
            db,
            "INSERT INTO jobs(id,kind,item_id) VALUES(gen_random_uuid(),'repair',:item)",
            item=item["id"],
        )


def count_page(db, run, checked, matched, errors):
    execute(
        db,
        """UPDATE reconciliation_runs SET checked_count=checked_count+:n,matched_count=matched_count+:m,
         discrepancy_count=discrepancy_count+:d,error_count=error_count+:e WHERE id=:r AND status='running'""",
        n=checked,
        m=matched,
        d=checked - matched,
        e=errors,
        r=run,
    )


def batch(db, run, items):
    bad = matched = 0
    local = {
        p["id"]: p
        for p in execute(
            db,
            """SELECT p.*, l.entry_no AS posting FROM payments p
            LEFT JOIN ledger_entries l ON l.payment_id=p.id WHERE p.id=ANY(:ids)""",
            ids=[UUID(s["merchant_payment_id"]) for s in items],
        ).mappings()
    }
    # Concurrent schedules take repair locks in the same order.
    for s in sorted(items, key=lambda x: x["merchant_payment_id"]):
        p = local.get(UUID(s["merchant_payment_id"]))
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
        record(db, run, p, s, kind, "Противоречие данных" if act == "review" else None)
        bad += int(act == "review")
    count_page(db, run, len(items), matched, bad)


def incremental(db, run, start):
    with db.begin():
        checkpoint = one(
            db,
            "SELECT last_cursor FROM reconciliation_checkpoints WHERE provider_name=:provider",
            provider=PROVIDER,
        )
    cursor = checkpoint["last_cursor"] if checkpoint else 0
    params = {"after": cursor, "limit": PAGE_SIZE}
    while True:
        page = CLIENT.get("changes", params=params).raise_for_status().json()
        upper = params.setdefault("upper", page["upper"])
        end = page["cursor"]
        if cursor == end == upper == page["upper"] and page["items"] == []:
            return
        if page["upper"] != upper or not cursor < end <= upper or not page["items"]:
            raise ValueError("Некорректная страница изменений")
        items = [Hook.model_validate(x).model_dump(mode="json") for x in page["items"]]
        with db.begin():
            batch(db, run, items)
            execute(
                db,
                """INSERT INTO reconciliation_checkpoints(provider_name,last_cursor)
                VALUES(:provider,:end) ON CONFLICT(provider_name) DO UPDATE
                SET last_cursor=excluded.last_cursor,updated_at=clock_timestamp()""",
                provider=PROVIDER,
                end=end,
            )
        if end == upper:
            return
        cursor = end
        params["after"] = cursor


def stuck(db, run, start):
    cutoff = start - timedelta(seconds=STUCK_AGE)
    after = None
    while True:
        with db.begin():
            rows = (
                execute(
                    db,
                    """SELECT id,created_at,status FROM payments
                WHERE status IN ('created','pending') AND created_at<:cutoff """
                    + ("AND (created_at,id)>(:ts,:id) " if after else "")
                    + "ORDER BY created_at,id LIMIT :limit",
                    cutoff=cutoff,
                    ts=after["created_at"] if after else None,
                    id=after["id"] if after else None,
                    limit=PAGE_SIZE,
                )
                .mappings()
                .all()
            )
        if not rows:
            return
        pending = {str(p["id"]): p for p in rows}
        response = CLIENT.post("lookup", json=list(pending)).raise_for_status()
        items = [Hook.model_validate(x).model_dump(mode="json") for x in response.json()]
        for item in items:
            pending.pop(item["merchant_payment_id"])
        with db.begin():
            if items:
                batch(db, run, items)
            for p in pending.values():
                record(db, run, p, None, "unlinked", "Нет пары в ответе оператора")
            if pending:
                count_page(db, run, len(pending), 0, len(pending))
        if len(rows) < PAGE_SIZE:
            return
        after = rows[-1]


def full(db, run, start):
    with db.begin():
        execute(db, "CREATE TEMP TABLE seen(id uuid PRIMARY KEY)")
    params = {"limit": PAGE_SIZE}
    while True:
        page = CLIENT.get("scan", params=params).raise_for_status().json()
        with db.begin():
            valid = []
            for entry in page["items"]:
                try:
                    valid.append(Hook.model_validate(entry).model_dump(mode="json"))
                except ValidationError:
                    record(db, run, None, None, "check_error", "Некорректный снимок оператора")
                    count_page(db, run, 1, 0, 1)
            if valid:
                execute(
                    db,
                    "INSERT INTO seen SELECT unnest(CAST(:ids AS uuid[]))",
                    ids=[UUID(s["merchant_payment_id"]) for s in valid],
                )
                batch(db, run, valid)
        if not page["next"]:
            break
        params["after"] = page["next"]
    with db.begin():
        missing = execute(
            db,
            """INSERT INTO reconciliation_items(id,run_id,payment_id,kind,local_before,
                resolution,resolved_at,error_code,error_message)
            SELECT gen_random_uuid(),:run,p.id,'unlinked',p.status,'error',clock_timestamp(),
                'unlinked','Нет пары в ответе оператора, требуется повторная проверка'
            FROM payments p LEFT JOIN seen ON seen.id=p.id
            WHERE seen.id IS NULL AND p.created_at<:start AND (p.provider_payment_id IS NOT NULL
                OR p.status IN ('created','pending'))""",
            run=run,
            start=start,
        ).rowcount
        count_page(db, run, missing, 0, missing)


def scan(mode="incremental", *, scheduled=False):
    run = uuid4()
    with scanner.connect() as db:
        with db.begin():
            if not one(db, "SELECT pg_try_advisory_lock(:key) AS ok", key=LOCKS[mode])["ok"]:
                return False
            execute(
                db,
                """UPDATE reconciliation_runs SET status='interrupted',finished_at=clock_timestamp()
                WHERE status='running' AND mode=:mode""",
                mode=mode,
            )
            if scheduled and one(
                db,
                """SELECT 1 FROM reconciliation_runs WHERE mode=:mode
                AND scan_finished_at>now()-make_interval(secs=>:interval) LIMIT 1""",
                mode=mode,
                interval=INTERVALS[mode],
            ):
                return False
            start = one(
                db,
                "INSERT INTO reconciliation_runs(id,mode) VALUES(:r,:mode) RETURNING started_at",
                r=run,
                mode=mode,
            )["started_at"]
        try:
            {"incremental": incremental, "stuck": stuck, "full": full}[mode](db, run, start)
            with db.begin():
                execute(
                    db,
                    """UPDATE reconciliation_runs SET status='processing',
                    scan_finished_at=clock_timestamp() WHERE id=:r""",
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


def schedule(mode):
    while True:
        try:
            if scan(mode, scheduled=True):
                time.sleep(INTERVALS[mode])
                continue
        except Exception:
            log.exception("Сбой сверки %s", mode)
        # Another scheduler may own the scan, or a previous run is still recent.
        time.sleep(min(15, INTERVALS[mode]))


if __name__ == "__main__":
    for background in ("full", "stuck"):
        Thread(target=schedule, args=(background,), daemon=True).start()
    schedule("incremental")
