"""Regression tests for the payment review. Use two empty, migrated databases without services."""

import hmac
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.update(
    DATABASE_URL=os.environ["TEST_DATABASE_URL"],
    DB_SCHEMA="store",
    WEBHOOK_SECRET=str(uuid4()),
    OPERATOR_URL="http://testserver",
    FEE_BPS="0",
    ADMIN_EMAIL="review@example.org",
    ADMIN_PASSWORD=str(uuid4()),
    SEED_DEMO="true",
)
from app import api, operator, scheduler, worker
from app.db import engine, execute, one


def post(client, path, **body):
    return client.post("/api/" + path, json=body).raise_for_status().json()


def dashboard(client):
    return client.get("/api/dashboard").raise_for_status().json()


def check_publication(provider):
    # Two independent publishers. The second must not be allowed to commit past
    # an uncommitted cursor. Rollback must release the number for reuse.
    with operator.engine.connect() as first, operator.engine.connect() as second:
        held = one(first, "SELECT next_change_no() AS n")["n"]
        assert provider.get("changes").raise_for_status().json()["upper"] == held - 1
        execute(second, "SET LOCAL lock_timeout='200ms'")
        try:
            one(second, "SELECT next_change_no()")
        except OperationalError as error:
            assert error.orig.sqlstate == "55P03"
            second.rollback()
        else:
            raise AssertionError("Concurrent publisher skipped a pending cursor")
        first.rollback()
        assert one(second, "SELECT next_change_no() AS n")["n"] == held
    print("OK  serialized publication and cursor rollback")


def check_hook(client, provider, payment):
    hook = provider.get("payments/" + payment["id"]).raise_for_status().json()
    del hook["paid_at"]
    for expected in ["accepted", "duplicate"]:
        raw = json.dumps(hook).encode()
        response = client.post(
            "/api/webhooks/payments",
            content=raw,
            headers={"X-Signature": hmac.digest(api.SECRET, raw, "sha256").hex()},
        )
        assert response.json()["result"] == expected
        hook["paid_at"] = None
    worker.perform(worker.claim())
    with engine.connect() as db:
        event = one(db, "SELECT * FROM webhook_events")
        assert event["snapshot"]["paid_at"] is None
        assert event["deliveries"] == 2 and event["result"] == "duplicate"


def approve(provider, payment):
    hook = provider.get("payments/" + payment["id"]).raise_for_status().json()
    operator.resolve(
        UUID(hook["provider_payment_id"]), operator.Decision(status="succeeded", mode="dropped")
    )


def check_reconciliation(client, provider, admin):
    payments = []
    for _ in range(2):
        payments.append(post(client, "payments", request_id=str(uuid4()), amount_cents=5000))
        worker.perform(worker.claim())
    check_hook(client, provider, payments[0])
    for payment in payments:
        approve(provider, payment)

    # The first page commits. Even a failure after writing the second page's
    # counters and jobs must leave its cursor and all its writes uncommitted.
    original = scheduler.batch

    def fail_second(db, run, items):
        original(db, run, items)
        if items[0]["merchant_payment_id"] == payments[1]["id"]:
            raise RuntimeError("injected failure")

    with patch.object(scheduler, "PAGE_SIZE", 1), patch.object(scheduler, "batch", fail_second):
        try:
            scheduler.scan()
        except RuntimeError as error:
            assert str(error) == "injected failure"
        else:
            raise AssertionError("Expected page rollback")
    with engine.begin() as db:
        assert one(db, "SELECT last_cursor FROM reconciliation_checkpoints")["last_cursor"] == 3
        assert one(db, "SELECT count(*) n FROM reconciliation_items")["n"] == 1
        execute(
            db,
            "UPDATE payments SET created_at=now()-interval '1 hour' WHERE id=:id",
            id=UUID(payments[0]["id"]),
        )
    assert scheduler.scan()
    assert scheduler.scan()
    assert scheduler.scan("stuck")
    assert scheduler.scan("full")
    assert not scheduler.scan("full", scheduled=True)

    info = admin.get("/api/admin").raise_for_status().json()
    assert [r["checked_count"] for r in info["runs"]] == [2, 1, 0, 1, 1]
    for run in info["runs"]:
        observations = [i for i in info["items"] if i["run_id"] == run["id"]]
        assert run["discrepancy_count"] == len(observations)
    repeats = [i for i in info["items"] if i["resolution"] == "already_processing"]
    assert len(repeats) == 3
    assert len([j for j in info["jobs"] if j["kind"] == "repair"]) == 2
    for item in repeats:
        owner = next(i for i in info["items"] if i["id"] == item["repair_item_id"])
        assert owner["resolution"] == "open" and owner["payment_id"] == item["payment_id"]
        assert owner["repair_job_id"] == item["repair_job_id"] and item["repair_job_id"]
    worker.perform(worker.claim())
    worker.perform(worker.claim())
    assert worker.claim() is None
    assert dashboard(client)["wallet"]["balance_cents"] == 10000

    # A new status arrives with the earlier repair still waiting in the queue.
    late = post(client, "payments", request_id=str(uuid4()), amount_cents=100)
    operator.create(operator.Creation(merchant_payment_id=late["id"], amount_cents=100))
    assert scheduler.scan()
    approve(provider, late)
    assert scheduler.scan()
    worker.perform(worker.claim())
    worker.perform(worker.claim())
    assert worker.claim() is None
    assert dashboard(client)["wallet"]["balance_cents"] == 10100
    print("OK  optional paid_at, atomic cursor, three scans, linked repairs and newer snapshot")


def order(client):
    target = post(client, "orders", request_id=str(uuid4()), amount_cents=500, description="FIFO")
    return post(client, f"orders/{target['id']}/pay", request_id=str(uuid4()))


def check_fifo(client, admin):
    first, second = order(client), order(client)
    with engine.begin() as db:
        execute(db, "UPDATE jobs SET attempt_count=7 WHERE command_id=:id", id=UUID(first["id"]))
    job = worker.claim()
    assert job["attempt_count"] == 8 and worker.claim() is None
    pay = worker.pay

    def fail_after_debit(db, job):
        pay(db, job)
        raise RuntimeError("injected after posting")

    with patch.object(worker, "pay", fail_after_debit):
        try:
            worker.perform(job)
        except worker.PaymentRolledBack as exc:
            worker.retry(job, exc)
        else:
            raise AssertionError("Expected rollback")
    assert admin.post(f"/api/admin/jobs/{job['id']}/retry").status_code == 409
    following = worker.claim()
    assert str(following["command_id"]) == second["id"]
    worker.perform(following)
    state = dashboard(client)
    assert [o["status"] for o in state["orders"]] == ["paid", "technical_failure"]
    assert state["wallet"]["balance_cents"] == 9600

    blocked = order(client)
    order(client)
    with engine.begin() as db:
        execute(db, "UPDATE jobs SET attempt_count=7 WHERE command_id=:id", id=UUID(blocked["id"]))
    job = worker.claim()
    worker.retry(job, ConnectionError("unknown commit outcome"))
    assert worker.claim() is None
    state = dashboard(client)
    assert state["payments_blocked"] and state["orders"][1]["status"] == "manual_review"
    path = f"admin/jobs/{job['id']}/retry"
    result = post(admin, path)
    assert result["attempt_count"] == 0 and result["manual_retry_count"] == 1
    assert admin.post("/api/" + path).status_code == 409
    retried = worker.claim()
    assert retried["id"] == job["id"] and retried["attempt_count"] == 1
    assert retried["lease_version"] > job["lease_version"]
    worker.perform(retried)
    worker.perform(worker.claim())

    expired = order(client)
    with engine.begin() as db:
        execute(
            db,
            """UPDATE jobs SET created_at=now()-interval '1 day'
                WHERE command_id=:id""",
            id=UUID(expired["id"]),
        )
    worker.perform(worker.claim())
    state = dashboard(client)
    assert not state["payments_blocked"]
    assert state["orders"][0]["command_status"] == "technical_failure"
    assert state["wallet"]["balance_cents"] == 8600 and len(state["ledger"]) == 6
    print("OK  rollback after debit, FIFO, manual review, retry budget and timeout")


def main():
    if not __debug__:
        raise RuntimeError("Run without -O")
    operator.engine = create_engine(
        os.environ["TEST_PROVIDER_URL"],
        connect_args={"options": "-c search_path=provider,pg_catalog"},
    )
    with engine.connect() as store, operator.engine.connect() as provider:
        if one(store, "SELECT 1 FROM users LIMIT 1") or one(
            provider, "SELECT 1 FROM payments LIMIT 1"
        ):
            raise RuntimeError("Use isolated empty databases")
    with (
        TestClient(api.app) as client,
        TestClient(api.app) as admin,
        TestClient(
            operator.app,
            base_url="http://testserver/internal/",
            headers={"X-Secret": os.environ["WEBHOOK_SECRET"]},
        ) as provider,
    ):
        scheduler.CLIENT = worker.CLIENT = provider
        check_publication(provider)
        post(client, "auth/register", email="buyer@example.org", password=str(uuid4()))
        post(
            admin,
            "auth/login",
            email=os.environ["ADMIN_EMAIL"],
            password=os.environ["ADMIN_PASSWORD"],
        )
        check_reconciliation(client, provider, admin)
        check_fifo(client, admin)


if __name__ == "__main__":
    main()
