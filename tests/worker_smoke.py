"""Integration with real SQLAlchemy workers, isolated empty PostgreSQL, no running services."""
import os
import sys
from pathlib import Path
from uuid import uuid4
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
os.environ.update(DATABASE_URL=os.environ["TEST_DATABASE_URL"],DB_SCHEMA="store",
                  WEBHOOK_SECRET=str(uuid4()),OPERATOR_URL="http://127.0.0.1:1",SEED_DEMO="false")
from app.worker import claim, perform, LostLease
from app.scheduler import scan
from app.db import engine,one,execute
from app.api import app
from fastapi.testclient import TestClient

def run():
    with engine.begin() as db:
        assert not one(db,"SELECT 1 FROM users LIMIT 1")
        assert one(db,"SELECT pg_try_advisory_xact_lock(427601) AS ok")['ok']
        assert scan() is False
    with TestClient(app) as c:
        c.post("/api/auth/register",json={"email":f"{uuid4()}@example.org","password":str(uuid4())}).raise_for_status()
        p=c.post("/api/payments",json={"request_id":str(uuid4()),"amount_cents":10000}).json()
        with engine.begin() as db:
            # Fixture models a successfully delivered external snapshot. No HTTP call to provider.
            execute(db,"UPDATE jobs SET status='completed',completed_at=now() WHERE kind='create_payment'")
            execute(db,"""UPDATE payments SET provider_payment_id=gen_random_uuid(),status='pending',
                   provider_status='pending',provider_version=1,provider_updated_at=now()""")
            external=one(db,"SELECT provider_payment_id AS ext FROM payments")["ext"]
        import json,hmac
        event={"event_id":str(uuid4()),"merchant_payment_id":p["id"],"provider_payment_id":str(external),
            "version":2,"status":"succeeded","amount_cents":10000,"currency":"USD",
            "paid_at":"2026-01-02T00:00:00Z","updated_at":"2026-01-02T00:00:00Z"}
        for _ in range(2):
            event['event_id']=str(uuid4())
            raw=json.dumps(event).encode()
            c.post("/api/webhooks/payments",content=raw,headers={"X-Signature":hmac.digest(os.environ["WEBHOOK_SECRET"].encode(),raw,"sha256").hex()}).raise_for_status()
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(perform,[claim(),claim()]))
        read=lambda: c.get('/api/dashboard').json()
        assert len(read()['ledger'])==1 and read()['wallet']['balance_cents']==10000
        for i in [8000,4000]:
            o=c.post("/api/orders",json={"request_id":str(uuid4()),"description":"order","amount_cents":i}).json()
            c.post(f"/api/orders/{o['id']}/pay",json={"request_id":str(uuid4())}).raise_for_status()
        old=claim()
        assert claim() is None
        with engine.begin() as db:
            execute(db,"UPDATE jobs SET lease_until=now()-interval '1 second' WHERE id=:id",id=old['id'])
        current=claim()
        assert current['id']==old['id'] and current['lease_version']>old['lease_version']
        try:
            perform(old)
        except LostLease:
            pass
        else:
            raise AssertionError('stale worker committed')
        assert len(read()['ledger'])==1 and read()['wallet']['balance_cents']==10000
        perform(current)
        perform(claim())
        assert len(read()['ledger'])==2 and read()['wallet']['balance_cents']==2000
        assert [x['status'] for x in sorted(read()['orders'],key=lambda x:x['sequence_no'])]==['paid','rejected']
        print('OK  single flight, two event IDs, real job fencing and FIFO')
if __name__=="__main__":
    run()
