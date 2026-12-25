"""Public HTTP regression suite. Point BASE_URL at an isolated running demo.
Use default zero commissions, seeded admin, and a scan interval below TEST_DELAY.
Every test creates a fresh customer. Demo records are retained for inspection.
"""

import os
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import httpx
import pytest

BASE = os.getenv("BASE_URL", "http://127.0.0.1:8080")
MOCK = os.getenv("MOCK_URL", BASE)
DELAY = int(os.getenv("TEST_DELAY", "24"))
TIMEOUT = float(os.getenv("TEST_TIMEOUT", str(DELAY + 30)))


def request(client, path, body=None):
    res = client.get(path) if body is None else client.post(path, json=body)
    assert res.is_success, (path, res.status_code, res.text[:500])
    return res.json()


def until(read, ready, label):
    end = time.monotonic() + TIMEOUT
    while True:
        current = read()
        if ready(current):
            return current
        if time.monotonic() > end:
            pytest.fail(f"{label} timed out. Last result {str(current)[:800]}")
        time.sleep(0.25)


@pytest.fixture()
def user():
    with httpx.Client(base_url=BASE, timeout=15, trust_env=False) as c:
        u = request(
            c,
            "/api/auth/register",
            {"email": f"test-{uuid4()}@example.org", "password": str(uuid4())},
        )
        assert u["fee_bps"] == 0, "For these checks use FEE_BPS=0"
        assert dashboard(c)["wallet"]["balance_cents"] == 0
        yield c


@pytest.fixture(scope="module")
def admin():
    with httpx.Client(base_url=BASE, timeout=15, trust_env=False) as c:
        request(
            c,
            "/api/auth/login",
            {
                "email": os.getenv("ADMIN_EMAIL", "admin@example.com"),
                "password": os.getenv("ADMIN_PASSWORD", "Admin123!"),
            },
        )
        yield c


@pytest.fixture(scope="module")
def mock():
    with httpx.Client(base_url=MOCK, timeout=15, trust_env=False) as c:
        yield c


def dashboard(user):
    d = request(user, "/api/dashboard")
    running = 0
    for i, entry in enumerate(reversed(d["ledger"]), start=1):
        assert entry["entry_no"] == i
        running += entry["delta_cents"]
        assert running == entry["balance_after_cents"] >= 0
    assert running == d["wallet"]["balance_cents"]
    return d


def create(user, cents=10000):
    payload = {"request_id": str(uuid4()), "amount_cents": cents}
    payment = request(user, "/api/payments", payload)
    assert request(user, "/api/payments", payload)["id"] == payment["id"]
    return until(
        lambda: next(p for p in dashboard(user)["payments"] if p["id"] == payment["id"]),
        lambda p: p["provider_payment_id"],
        "provider creation",
    )


def resolve(mock, payment, mode="normal", status="succeeded"):
    return request(
        mock,
        f"/mock/payments/{payment['provider_payment_id']}/resolve",
        {"mode": mode, "status": status, "delay_seconds": DELAY},
    )


def event_processed(admin, event_id, count=1):
    return until(
        lambda: next(
            (e for e in request(admin, "/api/admin")["events"] if e["event_id"] == event_id),
            None,
        ),
        lambda e: e and e["result"] and e["deliveries"] >= count,
        "webhook result",
    )


def test_webhook_success_duplicate_stale_and_decline(user, mock, admin):
    paid = create(user)
    event = resolve(mock, paid)
    event_processed(admin, event["event_id"])
    first = dashboard(user)
    assert first["wallet"]["balance_cents"] == 10000
    assert first["payments"][0]["status"] == "credited"
    request(mock, f"/mock/events/{event['event_id']}/resend", {})
    event_processed(admin, event["event_id"], 2)
    deliveries = request(mock, f"/mock/payments/{paid['provider_payment_id']}")["deliveries"]
    stale = next(d for d in deliveries if d["payment_version"] == 1)
    request(mock, f"/mock/events/{stale['event_id']}/resend", {})
    assert event_processed(admin, stale["event_id"])["result"] == "stale"
    declined = create(user, 200)
    rejected = resolve(mock, declined, "normal", "declined")
    event_processed(admin, rejected["event_id"])
    final = dashboard(user)
    assert final["ledger"] == first["ledger"]
    assert final["payments"][0]["status"] == "cancelled"
    assert final["payments"][1]["provider_version"] == event["version"]


def test_reconciliation_drop_and_late_delivery(user, mock, admin):
    dropped, delayed = create(user, 1350), create(user, 2650)
    resolve(mock, dropped, "dropped")
    later = resolve(mock, delayed, "delayed")
    state = until(
        lambda: dashboard(user),
        lambda d: d["wallet"]["balance_cents"] == 4000,
        "automatic repair",
    )
    assert len(state["ledger"]) == 2
    ids = {dropped["id"], delayed["id"]}
    info = request(admin, "/api/admin")
    for p in info["payments"]:
        if p["id"] in ids:
            assert p["credit_source"] == "reconciliation"
    assert {p["credit_source"] for p in state["payments"]} == {"reconciliation"}
    recovered = [
        it for it in info["items"] if it["payment_id"] in ids and it["resolution"] == "recovered"
    ]
    assert {it["payment_id"] for it in recovered} == ids
    assert len(recovered) == 2 and sum(it["recovered_cents"] for it in recovered) == 4000
    assert not any(e["payment_id"] == dropped["id"] for e in info["events"])
    event_processed(admin, later["event_id"])
    final = dashboard(user)
    assert final["ledger"] == state["ledger"]
    assert {p["credit_source"] for p in final["payments"]} == {"reconciliation"}


@pytest.mark.parametrize("amounts", [(8000, 8000), (7200, 6100)])
def test_fifo_concurrent_orders(user, mock, admin, amounts):
    event = resolve(mock, create(user), "duplicate")
    event_processed(admin, event["event_id"], 2)
    assert dashboard(user)["wallet"]["balance_cents"] == 10000
    orders = [
        request(
            user,
            "/api/orders",
            {"request_id": str(uuid4()), "amount_cents": a, "description": f"FIFO {i}"},
        )
        for i, a in enumerate(amounts)
    ]
    gate = Barrier(2, timeout=10)

    def pay(o):
        path = f"/api/orders/{o['id']}/pay"
        body = {"request_id": str(uuid4())}
        gate.wait()
        command = request(user, path, body)
        assert request(user, path, body)["id"] == command["id"]
        assert user.post(path, json={"request_id": str(uuid4())}).status_code == 409
        return command

    with ThreadPoolExecutor(2) as pool:
        commands = sorted(pool.map(pay, orders), key=lambda c: c["sequence_no"])
    assert [c["sequence_no"] for c in commands] == [1, 2]
    final = until(
        lambda: dashboard(user),
        lambda d: all(o["status"] in ("paid", "rejected") for o in d["orders"]),
        "payment result",
    )
    first, last = sorted(final["orders"], key=lambda o: o["sequence_no"])
    assert first["id"] == commands[0]["order_id"] and first["status"] == "paid"
    assert last["id"] == commands[1]["order_id"] and last["status"] == "rejected"
    assert last["rejection_reason"] == "insufficient_funds"
    assert len(final["ledger"]) == 2
    assert final["ledger"][0]["order_id"] == first["id"]
    assert final["wallet"]["balance_cents"] == 10000 - first["amount_cents"]


def test_late_success_after_cancel_returns_money(user, mock):
    p = create(user)
    request(user, f"/api/payments/{p['id']}/cancel", {})
    path = f"/mock/payments/{p['provider_payment_id']}"
    until(
        lambda: request(mock, path),
        lambda e: e["status"] == "cancelled",
        "external cancellation",
    )
    resolve(mock, p, "duplicate")
    final = until(
        lambda: dashboard(user),
        lambda d: d["payments"][0]["status"] == "refunded",
        "full refund",
    )
    assert not final["ledger"] and len(final["refunds"]) == 1
    assert final["refunds"][0]["amount_cents"] == 10000
    assert request(mock, path)["refund_status"] == "succeeded"


def test_access_and_signature(user, mock):
    assert user.get("/api/admin").status_code == 403
    assert user.post("/api/webhooks/payments", json={}).status_code == 401
    assert (
        user.post(
            "/api/payments", json={"amount_cents": 99, "request_id": str(uuid4())}
        ).status_code
        == 422
    )
    request(user, "/api/auth/logout", {})
    assert user.get("/api/dashboard").status_code == 401
