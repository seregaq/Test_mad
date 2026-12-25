"""Демонстрационный оператор. HTTP API и отдельный воркер доставки на одной БД."""

import base64
import hashlib
import hmac
import json
import logging
import os
import time
from typing import Literal
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from pydantic import AwareDatetime, BaseModel, Field, ValidationError
from sqlalchemy import text

from .db import engine, one

app = FastAPI(title="Платёжный оператор · демо")
log = logging.getLogger("operator")


def all_rows(db, sql, **params):
    return db.execute(text(sql), params).mappings().all()


@app.get("/health")
@app.get("/mock/health")
def health():
    with engine.connect() as db:
        db.execute(text("SELECT 1 FROM payments LIMIT 1"))
    return {"ok": True}


def find_payment(db, payment_id: UUID, *, lock=False):
    p = one(
        db,
        "SELECT * FROM payments WHERE id=:pid" + (" FOR UPDATE" if lock else ""),
        pid=payment_id,
    )
    if p is None:
        raise HTTPException(404, "Платёж не найден")
    return p


def enqueue(db, event_id, status="ready", delay=0):
    return one(
        db,
        """
        INSERT INTO deliveries(id,event_id,status,available_at)
        VALUES (:id,:event,:status,clock_timestamp()+make_interval(secs=>:seconds))
        RETURNING *
    """,
        id=uuid4(),
        event=event_id,
        status=status,
        seconds=delay,
    )


def claim():
    # Каждый повтор доставки сохраняет исходный идентификатор события.
    with engine.begin() as db:
        return one(
            db,
            """
            WITH next_job AS (
                SELECT id FROM deliveries
                WHERE (status='ready' AND available_at<=clock_timestamp())
                   OR (status='sending' AND lease_until<=clock_timestamp())
                ORDER BY available_at,id LIMIT 1 FOR UPDATE SKIP LOCKED
            )
            UPDATE deliveries d SET status='sending',lease_version=d.lease_version+1,
                lease_until=clock_timestamp()+interval '30 seconds',attempt_count=d.attempt_count+1
            FROM next_job n, events e
            WHERE d.id=n.id AND d.event_id=e.id
            RETURNING d.id,d.lease_version,d.attempt_count,e.id AS event_id,e.snapshot
        """,
        )


def complete(job, code, error):
    if error is None:
        status = "sent"
    elif job["attempt_count"] >= 8 or (
        code is not None and 400 <= code < 500 and code not in (408, 429)
    ):
        status = "failed"
    else:
        status = "ready"
    with engine.begin() as db:
        db.execute(
            text("""
            UPDATE deliveries SET status=:status,lease_until=NULL,
                sent_at=CASE WHEN :status='sent' THEN clock_timestamp() END,
                available_at=CASE WHEN :status='ready'
                    THEN clock_timestamp()+make_interval(secs=>:seconds) ELSE available_at END,
                last_http_status=:code,last_error=:error
            WHERE id=:id AND status='sending' AND lease_version=:token
              AND lease_until>clock_timestamp()
        """),
            {
                "status": status,
                "seconds": min(60, 2 ** (job["attempt_count"] - 1)),
                "code": code,
                "error": error,
                "id": job["id"],
                "token": job["lease_version"],
            },
        )


def secret():
    return os.environ["WEBHOOK_SECRET"].encode()


def internal_only(x_secret: str = Header(default="")):
    if not x_secret or not hmac.compare_digest(x_secret.encode(), secret()):
        raise HTTPException(403, "Требуется ключ магазина")


internal = APIRouter(prefix="/internal", dependencies=[Depends(internal_only)])


class Creation(BaseModel):
    merchant_payment_id: UUID
    amount_cents: int = Field(ge=100, le=2**63 - 1)
    currency: Literal["USD"] = "USD"


class Cancellation(BaseModel):
    cancel_request_id: UUID


class Refund(BaseModel):
    merchant_refund_id: UUID
    provider_payment_id: UUID
    amount_cents: int = Field(ge=100, le=2**63 - 1)


class Decision(BaseModel):
    status: Literal["succeeded", "declined"]
    mode: Literal["normal", "dropped", "delayed", "duplicate", "manual"] = "normal"
    delay_seconds: int = Field(default=30, ge=0, le=86400)


def emit(db, payment, mode="normal", delay=0):
    # Снимок неизменяем, поэтому отложенная доставка не видит более новые версии.
    event_id = uuid4()
    snapshot = jsonable_encoder(
        {
            "event_id": event_id,
            "provider_payment_id": payment["id"],
            **{
                k: payment[k]
                for k in (
                    "merchant_payment_id",
                    "version",
                    "status",
                    "amount_cents",
                    "currency",
                    "updated_at",
                    "paid_at",
                )
            },
        }
    )
    db.execute(
        text("""
        INSERT INTO events(id,payment_id,payment_version,snapshot)
        VALUES (:id,:pid,:version,CAST(:snapshot AS jsonb))
    """),
        {
            "id": event_id,
            "pid": payment["id"],
            "version": payment["version"],
            "snapshot": json.dumps(snapshot),
        },
    )
    enqueue(
        db,
        event_id,
        mode if mode in ("dropped", "manual") else "ready",
        delay if mode == "delayed" else 0,
    )
    if mode == "duplicate":
        enqueue(db, event_id)
    return snapshot


LATEST = """
    SELECT e.snapshot FROM payments p
    JOIN events e ON p.id=e.payment_id AND e.payment_version=p.version
"""


@internal.post("/payments")
def create(body: Creation):
    with engine.begin() as db:
        payment = one(
            db,
            """
            INSERT INTO payments(id,merchant_payment_id,amount_cents,status)
            VALUES (:id,:merchant,:cents,'pending')
            ON CONFLICT(merchant_payment_id) DO NOTHING RETURNING *
        """,
            id=uuid4(),
            merchant=body.merchant_payment_id,
            cents=body.amount_cents,
        )
        if payment:
            return emit(db, payment, mode="manual")
        existing = one(
            db,
            LATEST + " WHERE p.merchant_payment_id=:merchant",
            merchant=body.merchant_payment_id,
        )["snapshot"]
        if existing["amount_cents"] != body.amount_cents:
            raise HTTPException(409, "Нельзя менять сумму созданного платежа")
        return existing


@internal.get("/payments")
def scan(offset: int = 0, limit: int = 500):
    if offset < 0 or not 1 <= limit <= 5000:
        raise HTTPException(422, "Некорректная страница")
    with engine.connect() as db:
        return [
            r["snapshot"]
            for r in all_rows(
                db,
                LATEST + " ORDER BY p.created_at,p.id OFFSET :off LIMIT :lim",
                off=offset,
                lim=limit,
            )
        ]


class ScanCursor(BaseModel):
    seen_at: AwareDatetime
    seen_id: UUID
    upper_at: AwareDatetime
    upper_id: UUID


@internal.get("/changes")
def changes(
    after: int = Query(0, ge=0),
    upper: int | None = Query(None, ge=0),
    limit: int = Query(500, ge=1, le=5000),
):
    """Return each changed payment once, at its last version within a fixed journal range."""
    with engine.connect() as db:
        published = one(db, "SELECT last_cursor FROM change_cursor")["last_cursor"]
        if upper is None:
            upper = published
        if not after <= upper <= published:
            raise HTTPException(422, "Некорректный диапазон изменений")
        if after == upper:
            return {"items": [], "cursor": after, "upper": upper}
        rows = all_rows(
            db,
            """SELECT e.change_no,e.snapshot FROM events e
            WHERE e.change_no>:after AND e.change_no<=:upper
              AND NOT EXISTS (
                  SELECT 1 FROM events newer WHERE newer.payment_id=e.payment_id
                  AND newer.payment_version>e.payment_version AND newer.change_no<=:upper)
            ORDER BY e.change_no LIMIT :limit""",
            after=after,
            upper=upper,
            limit=limit,
        )
        return {
            "items": [r["snapshot"] for r in rows],
            "cursor": rows[-1]["change_no"] if rows else upper,
            "upper": upper,
        }


@internal.post("/lookup")
def lookup(merchant_ids: list[UUID]):
    """Batch lookup for the store's old pending payments."""
    if not 1 <= len(merchant_ids) <= 500:
        raise HTTPException(422, "Ожидается от 1 до 500 идентификаторов")
    with engine.connect() as db:
        rows = all_rows(db, LATEST + " WHERE p.merchant_payment_id=ANY(:ids)", ids=merchant_ids)
        return [r["snapshot"] for r in rows]


@internal.get("/scan")
def scan_page(after: str | None = None, limit: int = 500):
    """High watermark фиксируется на первую страницу. Новые платежи попадут в следующий проход."""
    if not 1 <= limit <= 5000:
        raise HTTPException(422, "Некорректный размер страницы")
    with engine.connect() as db:
        if after:
            try:
                state = ScanCursor.model_validate_json(base64.urlsafe_b64decode(after))
            except (ValueError, ValidationError) as err:
                raise HTTPException(422, "Некорректный курсор сверки") from err
            params = state.model_dump()
            lower = "AND (p.created_at,p.id)>(:seen_at,:seen_id)"
        else:
            bound = one(
                db,
                "SELECT created_at AS upper_at,id AS upper_id FROM payments ORDER BY created_at DESC,id DESC LIMIT 1",
            )
            if bound is None:
                return {"items": [], "next": None}
            params = dict(bound)
            lower = ""
        rows = all_rows(
            db,
            """
            SELECT e.snapshot,p.created_at,p.id FROM payments p
            JOIN events e ON p.id=e.payment_id AND e.payment_version=p.version
            WHERE (p.created_at,p.id)<=(:upper_at,:upper_id)
        """
            + lower
            + " ORDER BY p.created_at,p.id LIMIT :lim",
            **params,
            lim=limit + 1,
        )
        next_page = None
        if len(rows) > limit:
            last = rows[limit - 1]
            params.update(seen_at=last["created_at"], seen_id=last["id"])
            encoded = ScanCursor(**params).model_dump_json().encode()
            next_page = base64.urlsafe_b64encode(encoded).decode()
        return {"items": [r["snapshot"] for r in rows[:limit]], "next": next_page}


@internal.get("/payments/{merchant_payment_id}")
def get_payment(merchant_payment_id: UUID):
    with engine.connect() as db:
        payment = one(
            db,
            LATEST + " WHERE p.merchant_payment_id=:merchant",
            merchant=merchant_payment_id,
        )
        if not payment:
            raise HTTPException(404, "Платёж не найден")
        return payment["snapshot"]


@internal.post("/payments/{merchant_payment_id}/cancel")
def cancel(merchant_payment_id: UUID, body: Cancellation):
    with engine.begin() as db:
        p = one(
            db,
            "SELECT * FROM payments WHERE merchant_payment_id=:mid FOR UPDATE",
            mid=merchant_payment_id,
        )
        if p is None:
            raise HTTPException(404, "Платёж не найден")
        if p["cancel_request_id"] and p["cancel_request_id"] != body.cancel_request_id:
            raise HTTPException(409, "Заявка на отмену уже зарегистрирована")
        if p["status"] not in ("created", "pending"):
            return one(db, LATEST + " WHERE p.id=:pid", pid=p["id"])["snapshot"]
        p = one(
            db,
            """
            UPDATE payments SET status='cancelled',cancel_request_id=:request,
                version=version+1,updated_at=clock_timestamp()
            WHERE id=:pid RETURNING *
        """,
            request=body.cancel_request_id,
            pid=p["id"],
        )
        return emit(db, p)


@internal.post("/refunds")
def refund(body: Refund):
    with engine.begin() as db:
        p = find_payment(db, body.provider_payment_id, lock=True)
        if p["status"] != "succeeded" or p["amount_cents"] != body.amount_cents:
            raise HTTPException(409, "Доступен только полный возврат успешного платежа")
        db.execute(
            text("""
            INSERT INTO refunds(id,merchant_refund_id,payment_id,amount_cents,status,completed_at)
            VALUES (:id,:rid,:pid,:cents,'succeeded',clock_timestamp()) ON CONFLICT DO NOTHING
        """),
            {
                "id": uuid4(),
                "rid": body.merchant_refund_id,
                "pid": p["id"],
                "cents": body.amount_cents,
            },
        )
        response = one(
            db,
            """
            SELECT id AS provider_refund_id,merchant_refund_id,status FROM refunds
            WHERE merchant_refund_id=:rid AND payment_id=:pid AND amount_cents=:cents
        """,
            rid=body.merchant_refund_id,
            pid=p["id"],
            cents=body.amount_cents,
        )
        if not response:
            raise HTTPException(
                409, "Идентификатор или платёж уже использован для другого возврата"
            )
        return dict(response)


app.include_router(internal)

PUBLIC = """
    SELECT e.snapshot,p.created_at,r.status AS refund_status,
      (SELECT status FROM deliveries WHERE event_id=e.id ORDER BY created_at DESC,id DESC LIMIT 1)
          AS delivery_status
    FROM payments p
    JOIN events e ON p.id=e.payment_id AND e.payment_version=p.version
    LEFT JOIN refunds r ON r.payment_id=p.id
"""


def public(row):
    return {
        **row["snapshot"],
        "created_at": row["created_at"],
        "delivery_status": row["delivery_status"],
        "refund_status": row["refund_status"],
    }


@app.get("/mock/payments")
def payments():
    with engine.connect() as db:
        return [public(r) for r in all_rows(db, PUBLIC + " ORDER BY p.created_at DESC,p.id")]


@app.get("/mock/payments/{provider_payment_id}")
def payment_details(provider_payment_id: UUID):
    with engine.connect() as db:
        p = one(db, PUBLIC + " WHERE p.id=:pid", pid=provider_payment_id)
        if not p:
            raise HTTPException(404, "Платёж не найден")
        rows = all_rows(
            db,
            """
            SELECT d.id,d.event_id,d.status,d.available_at,d.created_at,d.sent_at,
                   d.attempt_count,d.last_http_status,d.last_error,e.payment_version
            FROM deliveries d JOIN events e ON e.id=d.event_id
            WHERE e.payment_id=:pid ORDER BY d.created_at DESC,d.id
        """,
            pid=provider_payment_id,
        )
        return {**public(p), "deliveries": [dict(r) for r in rows]}


@app.post("/mock/payments/{provider_payment_id}/resolve")
def resolve(provider_payment_id: UUID, body: Decision):
    with engine.begin() as db:
        p = find_payment(db, provider_payment_id, lock=True)
        if p["status"] != body.status:
            late = p["status"] == "cancelled" and body.status == "succeeded"
            if p["status"] not in ("created", "pending") and not late:
                raise HTTPException(409, "Платёж уже завершён")
            p = one(
                db,
                """
                UPDATE payments SET status=:status,version=version+1,updated_at=statement_timestamp(),
                    paid_at=CASE WHEN :status='succeeded' THEN statement_timestamp() END
                WHERE id=:pid RETURNING *
            """,
                status=body.status,
                pid=p["id"],
            )
            emit(db, p, body.mode, body.delay_seconds)
        return public(one(db, PUBLIC + " WHERE p.id=:pid", pid=p["id"]))


@app.post("/mock/events/{event_id}/resend")
def resend(event_id: UUID):
    with engine.begin() as db:
        if not one(db, "SELECT id FROM events WHERE id=:id", id=event_id):
            raise HTTPException(404, "Событие не найдено")
        return dict(enqueue(db, event_id))


def deliver(client, job):
    raw = json.dumps(job["snapshot"], separators=(",", ":"), sort_keys=True).encode()
    signature = hmac.new(secret(), raw, hashlib.sha256).hexdigest()
    try:
        response = client.post(
            os.environ["WEBHOOK_URL"],
            content=raw,
            headers={
                "Content-Type": "application/json",
                "X-Signature": signature,
            },
        )
    except httpx.HTTPError as error:
        complete(job, None, str(error)[:250])
    else:
        complete(
            job,
            response.status_code,
            None if response.is_success else f"HTTP {response.status_code}",
        )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    with httpx.Client(timeout=5, trust_env=False) as client:
        while True:
            try:
                current = claim()
                if current is None:
                    time.sleep(0.2)
                else:
                    deliver(client, current)
            except Exception:
                log.exception("Ошибка воркера доставки")
                time.sleep(1)
