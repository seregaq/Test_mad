"""Store API. Accept business intents atomically with their durable jobs."""

import hashlib
import hmac
import logging
import os
import secrets
from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Request,
    Response,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    ValidationError,
)
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool

from .contracts import Hook
from .db import engine, execute, one
from .finance import lock_command

log = logging.getLogger(__name__)
FEE_BPS = int(os.getenv("FEE_BPS", "0"))
if not 0 <= FEE_BPS < 10000:
    raise ValueError("FEE_BPS must be between 0 and 9999")
SECRET = os.environ["WEBHOOK_SECRET"].encode()
if not SECRET:
    raise ValueError("Empty WEBHOOK_SECRET")
SESSION_COOKIE = "shop_session"
SESSION_LIFETIME = 7 * 86400
MAX_CENTS = 10_000_000_000


def many(db, sql, **params):
    return [dict(row) for row in db.execute(text(sql), params).mappings()]


def hash_secret(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.scrypt(
        password.encode(),
        salt=bytes.fromhex(salt),
        n=2**15,
        r=8,
        p=3,
        maxmem=64 * 1024**2,
    )
    return salt + "$" + digest.hex()


def create_user(db, email, password_hash, role):
    user = one(
        db,
        """
        INSERT INTO users (id,email,password_hash,role)
        VALUES (gen_random_uuid(),:email,:password_hash,:role)
        ON CONFLICT DO NOTHING RETURNING id,email,role
        """,
        email=email,
        password_hash=password_hash,
        role=role,
    )
    if user:
        db.execute(
            text("INSERT INTO wallets (id,user_id) VALUES (gen_random_uuid(),:id)"),
            {"id": user["id"]},
        )
    return user


def seed_accounts():
    if os.getenv("SEED_DEMO", "true").lower() not in {"1", "true", "yes"}:
        return
    accounts = [
        ("ADMIN", "admin@example.com", "Admin123!", "admin"),
        ("DEMO", "demo@example.com", "Demo123!", "customer"),
    ]
    for prefix, email, password, role in accounts:
        email = os.getenv(prefix + "_EMAIL", email).lower().strip()
        password = os.getenv(prefix + "_PASSWORD", password)
        if not password or not email:
            raise ValueError(f"{prefix} credentials must be nonempty")
        with engine.begin() as db:
            if not one(db, "SELECT id FROM users WHERE lower(email)=:email", email=email):
                create_user(db, email, hash_secret(password), role)


@asynccontextmanager
async def lifespan(app):
    await run_in_threadpool(seed_accounts)
    yield
    engine.dispose()


app = FastAPI(title="Магазин · расчёты", lifespan=lifespan)
router = APIRouter(prefix="/api")


@app.middleware("http")
async def browser_guard(request: Request, call_next):
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        origin = request.headers.get("origin")
        if request.headers.get("sec-fetch-site") == "cross-site" or (
            origin
            and origin.lower()
            != f"{request.url.scheme}://{request.headers.get('host', '').lower()}"
        ):
            return JSONResponse({"detail": "Запрос с другого сайта запрещён"}, status_code=403)
    result = await call_next(request)
    result.headers["Cache-Control"] = "no-store"
    return result


@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    field = exc.errors()[0].get("loc", [""])[-1]
    detail = {
        "email": "Укажите корректную электронную почту",
        "password": "Введите пароль длиной от 8 до 256 символов",
        "amount_cents": "Недопустимая сумма",
        "description": "Укажите название заказа длиной до 200 символов",
        "request_id": "Неверный идентификатор запроса",
    }.get(field, "Проверьте параметры запроса")
    return JSONResponse({"detail": detail}, status_code=422)


@router.get("/health")
def health():
    with engine.connect() as db:
        db.execute(text("SELECT 1 FROM wallets LIMIT 1"))
    return {"ok": True}


class Credentials(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=256)


def session_digest(request):
    return hashlib.sha256(request.cookies.get(SESSION_COOKIE, "").encode()).digest()


def current_user(request: Request):
    with engine.connect() as db:
        user = one(
            db,
            """
            SELECT u.id,u.email,u.role,w.id AS wallet_id
            FROM sessions s JOIN users u ON u.id=s.user_id
            LEFT JOIN wallets w ON w.user_id=u.id
            WHERE s.token_digest=:digest AND u.active AND s.revoked_at IS NULL
              AND s.expires_at>clock_timestamp()
        """,
            digest=session_digest(request),
        )
    if not user:
        raise HTTPException(401, "Войдите в аккаунт")
    return user


User = Annotated[dict, Depends(current_user)]


def public_user(user):
    return {
        "id": user["id"],
        "email": user["email"],
        "role": user["role"],
        "fee_bps": FEE_BPS,
    }


def issue_session(db, response, user):
    token = secrets.token_urlsafe(32)
    db.execute(
        text("""INSERT INTO sessions(token_digest,user_id,expires_at)
        VALUES (:digest,:uid,now() + make_interval(secs => :duration))"""),
        {
            "digest": hashlib.sha256(token.encode()).digest(),
            "uid": user["id"],
            "duration": SESSION_LIFETIME,
        },
    )
    response.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        samesite="strict",
        max_age=SESSION_LIFETIME,
        path="/api",
        secure=os.getenv("COOKIE_SECURE", "false").lower() == "true",
    )
    return public_user(user)


@router.post("/auth/register", status_code=201)
def register(data: Credentials, response: Response):
    encoded = hash_secret(data.password)
    with engine.begin() as db:
        user = create_user(db, data.email.lower(), encoded, "customer")
        if not user:
            raise HTTPException(409, "Эта почта уже зарегистрирована")
        return issue_session(db, response, user)


@router.post("/auth/login")
def login(data: Credentials, response: Response):
    with engine.connect() as db:
        user = one(
            db,
            "SELECT * FROM users WHERE lower(email)=:email",
            email=data.email.lower(),
        )
    expected = user["password_hash"] if user else ""
    actual = hash_secret(data.password, expected.split("$")[0] if "$" in expected else None)
    if not hmac.compare_digest(actual, expected) or not user or not user["active"]:
        raise HTTPException(401, "Неверная почта или пароль")
    with engine.begin() as db:
        return issue_session(db, response, user)


@router.get("/auth/me")
def me(user: User):
    return public_user(user)


@router.post("/auth/logout")
def logout(request: Request, response: Response):
    with engine.begin() as db:
        db.execute(
            text(
                "UPDATE sessions SET revoked_at=now() WHERE token_digest=:digest AND revoked_at IS NULL"
            ),
            {"digest": session_digest(request)},
        )
    response.delete_cookie(SESSION_COOKIE, path="/api")
    return {"ok": True}


class Intent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID | None = None

    def key(self, header):
        if self.request_id and header and self.request_id != header:
            raise HTTPException(409, "Ключи запроса не совпадают")
        if not self.request_id and not header:
            raise HTTPException(422, "Укажите request_id или Idempotency-Key")
        return header or self.request_id


class PaymentIntent(Intent):
    amount_cents: int = Field(strict=True, ge=100, le=MAX_CENTS)


class OrderIntent(Intent):
    amount_cents: int = Field(strict=True, gt=0, le=MAX_CENTS)
    description: str = Field(min_length=1, max_length=200)


def lock_wallet(db, user):
    wallet = one(db, "SELECT id FROM wallets WHERE id=:w FOR UPDATE", w=user["wallet_id"])
    if not wallet:
        raise HTTPException(409, "Кошелёк не создан")
    return wallet["id"]


def repeated(entity, **fields):
    if any(entity[k] != value for k, value in fields.items()):
        raise HTTPException(409, "Ключ запроса уже использован для другой операции")
    return dict(entity)


@router.post("/payments", status_code=202)
def topup(
    data: PaymentIntent,
    user: User,
    idempotency_key: Annotated[UUID | None, Header()] = None,
):
    key = data.key(idempotency_key)
    with engine.begin() as db:
        w = lock_wallet(db, user)
        old = one(
            db,
            "SELECT * FROM payments WHERE wallet_id=:w AND request_id=:k",
            w=w,
            k=key,
        )
        if old:
            return repeated(old, amount_cents=data.amount_cents)
        fee = (data.amount_cents * FEE_BPS + 5000) // 10000
        if data.amount_cents <= fee:
            raise HTTPException(422, "Сумма должна быть больше комиссии")
        p = one(
            db,
            """INSERT INTO payments(id,wallet_id,request_id,amount_cents,fee_bps,fee_cents)
            VALUES(gen_random_uuid(),:w,:k,:a,:rate,:fee) RETURNING *""",
            w=w,
            k=key,
            a=data.amount_cents,
            rate=FEE_BPS,
            fee=fee,
        )
        db.execute(
            text(
                "INSERT INTO jobs(id,kind,payment_id) VALUES(gen_random_uuid(),'create_payment',:id)"
            ),
            {"id": p["id"]},
        )
        return dict(p)


@router.post("/payments/{payment_id}/cancel", status_code=202)
def cancel(payment_id: UUID, user: User):
    with engine.begin() as db:
        w = lock_wallet(db, user)
        p = one(
            db,
            "SELECT * FROM payments WHERE id=:id AND wallet_id=:w FOR UPDATE",
            id=payment_id,
            w=w,
        )
        if not p:
            raise HTTPException(404, "Пополнение не найдено")
        if p["cancel_request_id"]:
            return dict(p)
        if p["status"] not in ("created", "pending"):
            raise HTTPException(409, "Это пополнение уже нельзя отменить")
        p = one(
            db,
            """UPDATE payments SET status='cancelled',cancelled_at=clock_timestamp(),
            cancel_reason='customer', cancel_request_id=gen_random_uuid() WHERE id=:id RETURNING *""",
            id=payment_id,
        )
        db.execute(
            text(
                "INSERT INTO jobs(id,kind,payment_id) VALUES(gen_random_uuid(),'cancel_payment',:id)"
            ),
            {"id": payment_id},
        )
        return dict(p)


@router.post("/orders", status_code=201)
def order(
    data: OrderIntent,
    user: User,
    idempotency_key: Annotated[UUID | None, Header()] = None,
):
    key = data.key(idempotency_key)
    description = data.description.strip()
    if not description:
        raise HTTPException(422, "Название заказа не может быть пустым")
    with engine.begin() as db:
        w = lock_wallet(db, user)
        old = one(db, "SELECT * FROM orders WHERE wallet_id=:w AND request_id=:k", w=w, k=key)
        if old:
            return repeated(old, description=description, amount_cents=data.amount_cents)
        return dict(
            one(
                db,
                """INSERT INTO orders(id,wallet_id,request_id,description,amount_cents)
            VALUES(gen_random_uuid(),:w,:k,:d,:a) RETURNING *""",
                w=w,
                k=key,
                d=description,
                a=data.amount_cents,
            )
        )


@router.post("/orders/{order_id}/pay", status_code=202)
def pay(
    order_id: UUID,
    user: User,
    data: Intent | None = None,
    idempotency_key: Annotated[UUID | None, Header()] = None,
):
    key = (data or Intent()).key(idempotency_key)
    with engine.begin() as db:
        # COMMIT while holding this wallet lock establishes the order of registrations.
        w = lock_wallet(db, user)
        old = one(
            db,
            "SELECT * FROM payment_commands WHERE wallet_id=:w AND request_id=:k",
            w=w,
            k=key,
        )
        if old:
            return repeated(old, order_id=order_id)
        target = one(
            db,
            "SELECT * FROM orders WHERE id=:id AND wallet_id=:w FOR UPDATE",
            id=order_id,
            w=w,
        )
        if not target:
            raise HTTPException(404, "Заказ не найден")
        if target["status"] != "created":
            raise HTTPException(409, "Оплата этого заказа уже зарегистрирована")
        seq = one(
            db,
            "UPDATE wallets SET last_command_no=last_command_no+1 WHERE id=:w RETURNING last_command_no",
            w=w,
        )
        command = one(
            db,
            """INSERT INTO payment_commands(id,order_id,wallet_id,amount_cents,request_id,sequence_no)
            VALUES(gen_random_uuid(),:o,:w,:a,:k,:seq) RETURNING *""",
            o=order_id,
            w=w,
            a=target["amount_cents"],
            k=key,
            seq=seq["last_command_no"],
        )
        db.execute(
            text("UPDATE orders SET status='payment_pending' WHERE id=:o"),
            {"o": order_id},
        )
        db.execute(
            text("INSERT INTO jobs(id,kind,command_id) VALUES(gen_random_uuid(),'pay_order',:id)"),
            {"id": command["id"]},
        )
        return dict(command)


@router.get("/dashboard")
def dashboard(user: User):
    # All panels are read from one snapshot even if a worker commits while we query them.
    with engine.connect() as db:
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        w = user["wallet_id"]
        wallet = one(db, "SELECT * FROM wallets WHERE id=:w", w=w)
        if not wallet:
            raise HTTPException(409, "Кошелёк не создан")
        return {
            "wallet": dict(wallet),
            "payments_blocked": bool(
                one(
                    db,
                    "SELECT 1 FROM payment_commands WHERE wallet_id=:w AND status='manual_review' LIMIT 1",
                    w=w,
                )
            ),
            "payments": many(
                db,
                "SELECT * FROM payments WHERE wallet_id=:w ORDER BY created_at DESC,id",
                w=w,
            ),
            "orders": many(
                db,
                """SELECT o.*, c.id AS command_id,c.status AS command_status,
                c.sequence_no,c.rejection_reason,c.created_at AS attempted_at,c.completed_at
                FROM orders o LEFT JOIN payment_commands c ON c.order_id=o.id
                WHERE o.wallet_id=:w ORDER BY o.created_at DESC,o.id""",
                w=w,
            ),
            "ledger": many(
                db,
                "SELECT * FROM ledger_entries WHERE wallet_id=:w ORDER BY entry_no DESC",
                w=w,
            ),
            "refunds": many(
                db,
                """SELECT r.* FROM refunds r JOIN payments p ON p.id=r.payment_id
                WHERE p.wallet_id=:w ORDER BY r.created_at DESC""",
                w=w,
            ),
        }


@router.get("/admin")
def admin(user: User):
    if user["role"] != "admin":
        raise HTTPException(403, "Нужны права администратора")
    with engine.connect() as db:
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        return {
            "payments": many(
                db,
                """SELECT p.*,u.email FROM payments p
                JOIN wallets w ON p.wallet_id=w.id JOIN users u ON w.user_id=u.id ORDER BY p.created_at DESC""",
            ),
            "runs": many(
                db,
                "SELECT * FROM reconciliation_runs ORDER BY started_at DESC LIMIT 100",
            ),
            "items": many(
                db,
                """SELECT i.*,j.id AS repair_job_id FROM reconciliation_items i
                LEFT JOIN jobs j ON j.item_id=coalesce(i.repair_item_id,i.id)
                ORDER BY i.detected_at DESC""",
            ),
            "events": many(db, "SELECT * FROM webhook_events ORDER BY received_at DESC"),
            "jobs": many(
                db,
                """SELECT j.id,j.kind,j.event_id,j.command_id,j.item_id,j.refund_id,j.payment_id,
                j.status,j.available_at,j.attempt_count,j.manual_retry_count,j.restarted_at,
                j.lease_version,j.lease_until,j.created_at,j.completed_at,
                (j.last_error IS NOT NULL) AS has_error,c.status AS command_status,c.wallet_id
                FROM jobs j LEFT JOIN payment_commands c ON c.id=j.command_id
                ORDER BY j.created_at DESC""",
            ),
            "refunds": many(db, "SELECT * FROM refunds ORDER BY created_at DESC"),
            "commands": many(db, "SELECT * FROM payment_commands ORDER BY created_at DESC"),
        }


@router.post("/admin/jobs/{job_id}/retry", status_code=202)
def retry_payment(job_id: UUID, user: User):
    """Retry the blocked head without replacing its business command or FIFO number."""
    if user["role"] != "admin":
        raise HTTPException(403, "Нужны права администратора")
    with engine.begin() as db:
        target = one(
            db,
            "SELECT command_id FROM jobs WHERE kind='pay_order' AND id=:j",
            j=job_id,
        )
        if not target:
            raise HTTPException(404, "Задание оплаты не найдено")
        _, order, head, debit = lock_command(db, target["command_id"])
        if (
            not head
            or head["id"] != target["command_id"]
            or head["status"] not in ("manual_review", "pending")
            or order["status"] not in ("manual_review", "payment_pending")
        ):
            raise HTTPException(409, "Команда не является первой ожидающей оплатой")
        if debit:
            raise HTTPException(409, "Списание уже зарегистрировано, требуется проверка")
        job = one(
            db,
            """UPDATE jobs SET status='retry',completed_at=NULL,available_at=clock_timestamp(),
            last_error=NULL,attempt_count=0,manual_retry_count=manual_retry_count+1,
            restarted_at=clock_timestamp()
            WHERE id=:j AND command_id=:c AND status='failed'
            RETURNING id,status,attempt_count,manual_retry_count""",
            j=job_id,
            c=head["id"],
        )
        if not job:
            raise HTTPException(409, "Задание уже возобновлено или завершено")
        execute(db, "UPDATE payment_commands SET status='pending' WHERE id=:c", c=head["id"])
        execute(db, "UPDATE orders SET status='payment_pending' WHERE id=:o", o=order["id"])
        log.warning("Admin %s requeued job %s for command %s", user["id"], job_id, head["id"])
        return dict(job)


def accept_hook(raw: bytes):
    try:
        ev = Hook.model_validate_json(raw)
    except ValidationError:
        raise HTTPException(422, "Некорректное уведомление")
    with engine.begin() as db:
        inserted = one(
            db,
            """INSERT INTO webhook_events(event_id,provider_payment_id,merchant_payment_id,
            payment_id,provider_version,snapshot)
            VALUES (:event,:external,:merchant,(SELECT id FROM payments WHERE id=:merchant),:version,CAST(:payload AS jsonb))
            ON CONFLICT(event_id) DO NOTHING RETURNING event_id,payment_id""",
            event=ev.event_id,
            external=ev.provider_payment_id,
            merchant=ev.merchant_payment_id,
            version=ev.version,
            payload=ev.model_dump_json(),
        )
        if not inserted:
            # Pre-upgrade snapshots may use another ISO offset or omit optional fields.
            previous = one(
                db, "SELECT snapshot FROM webhook_events WHERE event_id=:event", event=ev.event_id
            )
            if Hook.model_validate(previous["snapshot"]) != ev:
                log.warning("Conflicting webhook payload, event_id=%s", ev.event_id)
                raise HTTPException(409, "Содержимое уведомления изменилось")
            row = one(
                db,
                """UPDATE webhook_events SET deliveries=deliveries+1,last_received_at=clock_timestamp()
                WHERE event_id=:event RETURNING deliveries""",
                event=ev.event_id,
            )
            return {"result": "duplicate", "deliveries": row["deliveries"]}
        if not inserted["payment_id"]:
            db.execute(
                text(
                    "UPDATE webhook_events SET result='review',processed_at=now() WHERE event_id=:id"
                ),
                {"id": ev.event_id},
            )
            return {"result": "review"}
        db.execute(
            text("INSERT INTO jobs(id,kind,event_id) VALUES(gen_random_uuid(),'webhook',:id)"),
            {"id": ev.event_id},
        )
        return {"result": "accepted"}


@router.post("/webhooks/payments")
async def webhook(request: Request, x_signature: Annotated[str, Header()] = ""):
    raw = await request.body()
    if len(raw) > 16384:
        raise HTTPException(413, "Слишком большое уведомление")
    signature = hmac.new(SECRET, raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(x_signature.encode(), signature.encode()):
        raise HTTPException(401, "Неверная подпись")
    return await run_in_threadpool(accept_hook, raw)


app.include_router(router)
