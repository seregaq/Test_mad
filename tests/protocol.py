"""Лабораторный протокол PostgreSQL. Только отдельная пустая база с тестовой схемой.
Python 3.12+, psycopg[binary] 3.x. Запуск без -O. После прогона тестовые данные сохраняются."""

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4 as uid

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


def connect():
    return psycopg.connect(
        os.environ["TEST_DSN"],
        row_factory=dict_row,
        options="-c search_path=store,pg_catalog -c statement_timeout=8000 -c default_transaction_isolation=read\\ committed",
    )


def row(db, sql, *args):
    return db.execute(sql, args).fetchone()


def parallel(*functions):
    gate = Barrier(len(functions), timeout=10)

    def run(f):
        gate.wait()
        return f()

    with ThreadPoolExecutor(len(functions)) as pool:
        return list(pool.map(run, functions))


def wallet():
    u, w = uid(), uid()
    with connect() as db:
        db.execute(
            "INSERT INTO users(id,email,password_hash) VALUES(%s,%s,'disabled')",
            (u, str(u) + "@example.test"),
        )
        db.execute("INSERT INTO wallets(id,user_id) VALUES(%s,%s)", (w, u))
    return w


def order(w):
    with connect() as db:
        return row(
            db,
            """INSERT INTO orders(id,wallet_id,request_id,description,amount_cents)
            VALUES(gen_random_uuid(),%s,gen_random_uuid(),'Demo',8000) RETURNING id""",
            w,
        )["id"]


def lock_wallet(db, w):
    return row(db, "SELECT * FROM wallets WHERE id=%s FOR UPDATE", w)


def register(w, o, key):
    with connect() as db:
        lock_wallet(db, w)
        previous = row(
            db, "SELECT * FROM payment_commands WHERE wallet_id=%s AND request_id=%s", w, key
        )
        if previous:
            if previous["order_id"] != o:
                raise ValueError("request_id уже относится к другому заказу")
            return previous
        target = row(db, "SELECT * FROM orders WHERE wallet_id=%s AND id=%s FOR UPDATE", w, o)
        if not target or target["status"] != "created":
            raise ValueError("Заказ не допускает новую оплату")
        n = row(
            db,
            "UPDATE wallets SET last_command_no=last_command_no+1 WHERE id=%s RETURNING last_command_no",
            w,
        )
        cmd = row(
            db,
            """INSERT INTO payment_commands(id,order_id,wallet_id,amount_cents,request_id,sequence_no)
            VALUES(gen_random_uuid(),%s,%s,%s,%s,%s) RETURNING *""",
            o,
            w,
            target["amount_cents"],
            key,
            n["last_command_no"],
        )
        db.execute("UPDATE orders SET status='payment_pending' WHERE id=%s", (o,))
        db.execute(
            "INSERT INTO jobs(id,kind,command_id) VALUES(gen_random_uuid(),'pay_order',%s)",
            (cmd["id"],),
        )
        return cmd


# Для теста выбираем только задания заданного вида. Вся таблица изолирована от других приложений.
CLAIM = """
WITH candidate AS (
 SELECT j.id FROM jobs j LEFT JOIN payment_commands c ON c.id=j.command_id
 WHERE j.kind=%s
 AND ((j.status IN ('pending','retry') AND j.available_at<=clock_timestamp())
      OR (j.status='processing' AND j.lease_until<=clock_timestamp()))
 AND (j.kind<>'pay_order' OR (c.status='pending' AND NOT EXISTS (
   SELECT 1 FROM payment_commands h WHERE h.wallet_id=c.wallet_id
   AND h.status='pending' AND h.sequence_no<c.sequence_no)))
 ORDER BY j.available_at,j.id LIMIT 1 FOR UPDATE OF j SKIP LOCKED
)
UPDATE jobs j SET status='processing', lease_owner=%s, lease_version=lease_version+1,
 lease_until=clock_timestamp()+interval '60 seconds',attempt_count=attempt_count+1
FROM candidate WHERE j.id=candidate.id RETURNING j.*
"""


def claim(kind="pay_order"):
    with connect() as db:
        return row(db, CLAIM, kind, uid())


class LostLease(Exception):
    pass


def finish(db, j):
    ok = row(
        db,
        """UPDATE jobs SET status='completed',lease_owner=NULL,lease_until=NULL,completed_at=clock_timestamp()
        WHERE id=%s AND status='processing' AND lease_owner=%s AND lease_version=%s
        AND lease_until>clock_timestamp() RETURNING id""",
        j["id"],
        j["lease_owner"],
        j["lease_version"],
    )
    if not ok:
        raise LostLease()


def post(db, w, amount, p=None, o=None):
    change = amount if p else -amount
    result = row(
        db,
        """UPDATE wallets SET balance_cents=balance_cents+%s,last_entry_no=last_entry_no+1
        WHERE id=%s AND balance_cents+%s>=0 RETURNING last_entry_no,balance_cents""",
        change,
        w,
        change,
    )
    if not result:
        raise RuntimeError("Нарушена проверка остатка")
    db.execute(
        """INSERT INTO ledger_entries(wallet_id,entry_no,payment_id,order_id,amount_cents,balance_after_cents)
        VALUES(%s,%s,%s,%s,%s,%s)""",
        (w, result["last_entry_no"], p, o, amount, result["balance_cents"]),
    )


def pay(j):
    with connect() as db:
        c = row(db, "SELECT wallet_id,order_id FROM payment_commands WHERE id=%s", j["command_id"])
        w = c["wallet_id"]
        account = lock_wallet(db, w)
        target = row(db, "SELECT * FROM orders WHERE id=%s FOR UPDATE", c["order_id"])
        cmd = row(
            db,
            """SELECT * FROM payment_commands WHERE wallet_id=%s AND status='pending'
            ORDER BY sequence_no LIMIT 1 FOR UPDATE""",
            w,
        )
        if not cmd or cmd["id"] != j["command_id"] or target["status"] != "payment_pending":
            raise RuntimeError("Устаревшая команда или неправильный порядок")
        enough = account["balance_cents"] >= cmd["amount_cents"]
        if enough:
            post(db, w, cmd["amount_cents"], o=target["id"])
        db.execute(
            """UPDATE orders SET status=%s,paid_at=CASE WHEN %s THEN clock_timestamp() END WHERE id=%s""",
            ("paid" if enough else "rejected", enough, target["id"]),
        )
        db.execute(
            """UPDATE payment_commands SET status=%s,rejection_reason=%s,completed_at=clock_timestamp()
            WHERE id=%s""",
            (
                "succeeded" if enough else "rejected",
                None if enough else "insufficient_funds",
                cmd["id"],
            ),
        )
        finish(db, j)
        return enough


def sources(w, amount=10000):
    # Два независимых подтверждения одного и того же успеха. Получение по сети заменено фикстурой.
    p, ext, event, item, run = [uid() for _ in range(5)]
    snap = Jsonb(
        dict(
            merchant=str(p),
            external=str(ext),
            version=2,
            status="succeeded",
            cents=amount,
            currency="USD",
            paid_at="2026-01-02T00:00:00Z",
        )
    )
    with connect() as db:
        db.execute(
            """INSERT INTO payments(id,wallet_id,request_id,provider_payment_id,amount_cents,status,
            provider_status,provider_version,provider_updated_at)
            VALUES(%s,%s,gen_random_uuid(),%s,%s,'pending','pending',1,'2026-01-01')""",
            (p, w, ext, amount),
        )
        db.execute(
            """INSERT INTO webhook_events(event_id,provider_payment_id,merchant_payment_id,payment_id,provider_version,snapshot)
            VALUES(%s,%s,%s,%s,2,%s)""",
            (event, ext, p, p, snap),
        )
        db.execute(
            """INSERT INTO reconciliation_runs(id,status,checked_count,discrepancy_count,scan_finished_at)
            VALUES(%s,'processing',1,1,now())""",
            (run,),
        )
        db.execute(
            """INSERT INTO reconciliation_items(id,run_id,payment_id,provider_payment_id,kind,provider_version,snapshot)
            VALUES(%s,%s,%s,%s,'missing_credit',2,%s)""",
            (item, run, p, ext, snap),
        )
        db.execute(
            """INSERT INTO jobs(id,kind,event_id,item_id) VALUES(gen_random_uuid(),'webhook',%s,NULL),
            (gen_random_uuid(),'repair',NULL,%s)""",
            (event, item),
        )
    return p, run, claim("webhook"), claim("repair")


def credit(j):
    # Только ветвь подтверждённого успеха согласованного платежа с комиссией 0%.
    hook = j["kind"] == "webhook"
    with connect() as db:
        src = (
            row(db, "SELECT * FROM webhook_events WHERE event_id=%s", j["event_id"])
            if hook
            else row(db, "SELECT * FROM reconciliation_items WHERE id=%s", j["item_id"])
        )
        p, s = src["payment_id"], src["snapshot"]
        w = row(db, "SELECT wallet_id FROM payments WHERE id=%s", p)["wallet_id"]
        lock_wallet(db, w)
        payment = row(db, "SELECT * FROM payments WHERE id=%s FOR UPDATE", p)
        if (
            s["merchant"] != str(p)
            or s["external"] != str(payment["provider_payment_id"])
            or s["currency"] != "USD"
            or s["cents"] != payment["amount_cents"]
            or s["status"] != "succeeded"
            or payment["status"] not in ("pending", "credited")
            or s["version"] < payment["provider_version"]
            or (
                s["version"] == payment["provider_version"]
                and payment["provider_status"] != "succeeded"
            )
        ):
            raise ValueError("Вне сценария теста")
        entry = row(db, "SELECT entry_no FROM ledger_entries WHERE payment_id=%s", p)
        if bool(entry) != (payment["status"] == "credited"):
            raise RuntimeError("Несогласованный журнал")
        value = payment["credit_cents"] if not entry else 0
        if not entry:
            post(db, w, value, p=p)
            db.execute(
                """UPDATE payments SET status='credited',provider_status='succeeded',provider_version=%s,
                provider_paid_at=%s,provider_updated_at=%s,credited_at=clock_timestamp(),credit_source=%s WHERE id=%s""",
                (
                    s["version"],
                    s["paid_at"],
                    s["paid_at"],
                    "webhook" if hook else "reconciliation",
                    p,
                ),
            )
        if hook:
            db.execute(
                "UPDATE webhook_events SET result=%s,processed_at=now() WHERE event_id=%s",
                ("duplicate" if entry else "applied", j["event_id"]),
            )
        else:
            db.execute(
                """UPDATE reconciliation_items SET resolution=%s,recovered_cents=%s,local_after='credited',
                resolved_at=now() WHERE id=%s""",
                ("already_resolved" if entry else "recovered", value, j["item_id"]),
            )
            db.execute(
                """UPDATE reconciliation_runs SET recovered_count=%s,recovered_cents=%s,
                status='completed',finished_at=now() WHERE id=%s""",
                (int(not entry), value, src["run_id"]),
            )
        finish(db, j)
        return value


def balance(w, expected, count):
    with connect() as db:
        a = row(db, "SELECT * FROM wallets WHERE id=%s", w)
        b = row(
            db,
            """SELECT count(*) n,coalesce(sum(delta_cents),0) total FROM ledger_entries WHERE wallet_id=%s""",
            w,
        )
        assert (
            a["balance_cents"] == b["total"] == expected and a["last_entry_no"] == b["n"] == count
        )


def run():
    if not __debug__:
        raise RuntimeError("Запускайте без -O")
    with connect() as db:
        if row(db, "SELECT 1 FROM users LIMIT 1") or row(db, "SELECT 1 FROM jobs LIMIT 1"):
            raise RuntimeError("Требуется пустая тестовая БД")
    for mode in ["repair", "webhook"] + ["race"] * 10:
        w = wallet()
        p, r, h, f = sources(w)
        if mode == "race":
            assert sorted(parallel(lambda: credit(h), lambda: credit(f))) == [0, 10000]
        else:
            first, second = (f, h) if mode == "repair" else (h, f)
            assert credit(first) == 10000 and credit(second) == 0
        balance(w, 10000, 1)
        with connect() as db:
            stats = row(
                db,
                """SELECT credit_source,recovered_count,recovered_cents FROM payments CROSS JOIN
                reconciliation_runs r WHERE payments.id=%s AND r.id=%s""",
                p,
                r,
            )
            assert stats["recovered_count"] == int(stats["credit_source"] == "reconciliation")
            assert stats["recovered_cents"] == 10000 * stats["recovered_count"]
            if mode != "race":
                assert stats["credit_source"] == (
                    "webhook" if mode == "webhook" else "reconciliation"
                )
    print(
        "OK  2 fixed orders + 10 concurrent webhook/repair pairs, single credit and source accounting"
    )
    a, b = order(w), order(w)
    k = uid()
    first = parallel(lambda: register(w, a, k), lambda: register(w, a, k))
    assert first[0]["id"] == first[1]["id"]
    try:
        register(w, b, k)
    except ValueError:
        pass
    else:
        raise AssertionError("Conflicting request_id")
    try:
        register(w, a, uid())
    except ValueError:
        pass
    else:
        raise AssertionError("Second order attempt")
    second = register(w, b, uid())
    assert second["sequence_no"] == 2
    print("OK  repeated registration, conflicting key, same order with new key")
    with connect() as db:
        row(db, "SELECT * FROM jobs WHERE command_id=%s FOR UPDATE", first[0]["id"])
        assert claim() is None
    with connect() as db:
        db.execute(
            "UPDATE jobs SET status='retry',available_at=now()+interval '1 hour' WHERE command_id=%s",
            (first[0]["id"],),
        )
    assert claim() is None
    with connect() as db:
        db.execute(
            "UPDATE jobs SET status='failed',completed_at=now() WHERE command_id=%s",
            (first[0]["id"],),
        )
    assert claim() is None
    # Проверяем независимость другого счёта, пока первая команда заблокирована.
    x = wallet()
    register(x, order(x), uid())
    assert pay(claim()) is False
    with connect() as db:
        db.execute(
            "UPDATE jobs SET status='retry',completed_at=NULL,available_at=now() WHERE command_id=%s",
            (first[0]["id"],),
        )
    old = claim()
    assert claim() is None
    with connect() as db:
        db.execute(
            "UPDATE jobs SET lease_until=now()-interval '1 second' WHERE id=%s", (old["id"],)
        )
    new = claim()
    assert new["id"] == old["id"] and new["lease_version"] > old["lease_version"]
    try:
        pay(old)
    except LostLease:
        pass
    else:
        raise AssertionError("Old owner committed")
    balance(w, 10000, 1)
    assert pay(new) and not pay(claim())
    balance(w, 2000, 2)
    print("OK  locked head, retry, failed, other wallet, lease takeover, rollback and FIFO")
    y = wallet()
    register(y, order(y), uid())
    j = claim()
    _, _, h, f = sources(y)
    assert credit(h) == 10000 and pay(j) and credit(f) == 0
    balance(y, 2000, 2)
    print("OK  independent credit while command is leased, late reconciliation after debit")
    for i in range(10):
        w = wallet()
        _, _, h, f = sources(w)
        credit(f)
        credit(h)
        a, b = order(w), order(w)
        commands = parallel(lambda: register(w, a, uid()), lambda: register(w, b, uid()))
        head = min(commands, key=lambda x: x["sequence_no"])
        winners = [j for j in parallel(claim, claim) if j]
        assert len(winners) == 1 and winners[0]["command_id"] == head["id"]
        assert pay(winners[0]) and not pay(claim())
        balance(w, 2000, 2)
        with connect() as db:
            results = db.execute(
                """SELECT sequence_no,c.status,o.status AS os,rejection_reason FROM payment_commands c
                JOIN orders o ON o.id=c.order_id WHERE c.wallet_id=%s ORDER BY sequence_no""",
                (w,),
            ).fetchall()
            assert [
                (r["sequence_no"], r["status"], r["os"], r["rejection_reason"]) for r in results
            ] == [(1, "succeeded", "paid", None), (2, "rejected", "rejected", "insufficient_funds")]
    print("OK  10 concurrent registration/claim pairs: 10000 - 8000 = 2000, one debit")


if __name__ == "__main__":
    run()
