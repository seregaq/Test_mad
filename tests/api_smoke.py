"""Run after loading store.sql in a NEW isolated database. Do not start workers.
From project root run TEST_DATABASE_URL=postgresql+psycopg://... python tests/api_smoke.py
"""

import hmac
import json
import os
import sys
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient


def uuid():
    return str(uuid4())


def check():
    if not __debug__:
        raise RuntimeError("Run without -O")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    os.environ.update(
        DATABASE_URL=os.environ["TEST_DATABASE_URL"],
        DB_SCHEMA="store",
        SEED_DEMO="true",
        WEBHOOK_SECRET=uuid(),
        FEE_BPS="250",
        ADMIN_EMAIL="smoke-admin@example.com",
        ADMIN_PASSWORD=uuid(),
        DEMO_EMAIL="smoke-demo@example.com",
        DEMO_PASSWORD=uuid(),
    )
    from app.api import app
    from app.db import engine, one

    with engine.connect() as db:
        if one(db, "SELECT id FROM users LIMIT 1"):
            raise RuntimeError("Use an isolated, empty test database")

    with TestClient(app) as c:

        def post(path, expected=200, **body):
            r = c.post("/api/" + path, json=body)
            assert r.status_code == expected, (path, r.text)
            return r.json()

        def get(path, expected=200):
            r = c.get("/api/" + path)
            assert r.status_code == expected, (path, r.text)
            return r.json()

        get("health")
        get("auth/me", 401)
        post("auth/register", 201, email="User@example.com", password="mypassword")
        post("auth/register", 409, email="user@example.com", password="mypassword")
        get("auth/me")
        get("admin", 403)
        assert get("dashboard")["wallet"]["balance_cents"] == 0
        key = uuid()
        post("payments", 422, request_id=key, amount_cents=99)
        payment = post("payments", 202, request_id=key, amount_cents=5020)
        assert payment["fee_cents"] == 126 and payment["credit_cents"] == 4894
        assert payment == post("payments", 202, request_id=key, amount_cents=5020)
        post("payments", 409, request_id=key, amount_cents=5001)
        cancel = post("payments/" + payment["id"] + "/cancel", 202)
        assert cancel == post("payments/" + payment["id"] + "/cancel", 202)
        order = post("orders", 201, request_id=uuid(), description="TEST", amount_cents=5000)
        key = uuid()
        cmd = post("orders/" + order["id"] + "/pay", 202, request_id=key)
        assert cmd == post("orders/" + order["id"] + "/pay", 202, request_id=key)
        post("orders/" + order["id"] + "/pay", 409, request_id=uuid())
        assert get("dashboard")["orders"][0]["sequence_no"] == 1
        post("auth/logout")
        get("auth/me", 401)
        post(
            "auth/login",
            email=os.environ["ADMIN_EMAIL"],
            password=os.environ["ADMIN_PASSWORD"],
        )
        assert get("dashboard")["payments"] == []
        post("payments/" + payment["id"] + "/cancel", 404)

        hook = {
            "event_id": uuid(),
            "merchant_payment_id": payment["id"],
            "provider_payment_id": uuid(),
            "version": 1,
            "status": "succeeded",
            "amount_cents": 5020,
            "currency": "USD",
            "updated_at": "2026-01-01T04:05:06Z",
            "paid_at": "2026-01-01T04:05:06Z",
        }
        for i, expected in enumerate([401, 200, 200, 409]):
            if i == 3:
                hook["amount_cents"] += 1
            raw = json.dumps(hook).encode()
            signature = hmac.digest(os.environ["WEBHOOK_SECRET"].encode(), raw, "sha256").hex()
            r = c.post(
                "/api/webhooks/payments",
                content=raw,
                headers={"X-Signature": signature if i else "bad"},
            )
            assert r.status_code == expected, r.text
        admin = get("admin")
        assert len(admin["events"]) == 1 and admin["events"][0]["deliveries"] == 2
        assert len(admin["jobs"]) == 4
        job = next(j for j in admin["jobs"] if j["kind"] == "pay_order")
        path = f"admin/jobs/{job['id']}/retry"
        post(path, 409)
        with engine.begin() as db:
            one(
                db,
                "UPDATE jobs SET status='failed', completed_at=now() WHERE id=:j RETURNING id",
                j=job["id"],
            )
        assert post(path, 202)["status"] == "retry"
        post(path, 409)
        assert get("admin")["commands"] == admin["commands"]
        assert (
            c.post("/api/auth/logout", headers={"Origin": "https://other.example.com"}).status_code
            == 403
        )
        print(
            "OK  auth, ownership, idempotency, commission, cancellation, HMAC and duplicate notifications"
        )


if __name__ == "__main__":
    check()
