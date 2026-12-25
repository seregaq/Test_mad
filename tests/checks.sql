-- Проверки схемы магазина на тестовой БД. Все изменения откатываются.
BEGIN;
SET LOCAL search_path=store,pg_catalog;
DO $test$
DECLARE
 u uuid:=gen_random_uuid(); v uuid:=gen_random_uuid();
 w uuid:=gen_random_uuid(); x uuid:=gen_random_uuid();
 p uuid:=gen_random_uuid(); o uuid:=gen_random_uuid();
 c uuid:=gen_random_uuid(); j uuid:=gen_random_uuid();
BEGIN
 INSERT INTO users(id,email,password_hash) VALUES(u,u::text,'test'),(v,v::text,'test');
 INSERT INTO wallets(id,user_id) VALUES(w,u),(x,v);
 INSERT INTO payments(id,wallet_id,request_id,amount_cents,status,provider_payment_id,provider_status,provider_version,provider_updated_at,provider_paid_at,credited_at,credit_source)
 VALUES(p,w,gen_random_uuid(),10000,'credited',gen_random_uuid(),'succeeded',2,now(),now(),now(),'reconciliation');
 BEGIN
  INSERT INTO ledger_entries(wallet_id,entry_no,payment_id,amount_cents,balance_after_cents) VALUES(x,1,p,10000,10000);
  RAISE EXCEPTION 'Чужой кошелёк';
 EXCEPTION WHEN foreign_key_violation THEN NULL;
 END;
 BEGIN
  INSERT INTO ledger_entries(wallet_id,entry_no,payment_id,amount_cents,balance_after_cents) VALUES(w,1,p,9999,9999);
  RAISE EXCEPTION 'Неверная сумма';
 EXCEPTION WHEN foreign_key_violation THEN NULL;
 END;
 INSERT INTO ledger_entries(wallet_id,entry_no,payment_id,amount_cents,balance_after_cents) VALUES(w,1,p,10000,10000);
 UPDATE wallets SET balance_cents=10000,last_entry_no=1 WHERE id=w;
 BEGIN
  INSERT INTO ledger_entries(wallet_id,entry_no,payment_id,amount_cents,balance_after_cents) VALUES(w,2,p,10000,20000);
  RAISE EXCEPTION 'Двойное зачисление';
 EXCEPTION WHEN unique_violation THEN NULL;
 END;
 BEGIN
  UPDATE wallets SET balance_cents=-1 WHERE id=w;
  RAISE EXCEPTION 'Отрицательный баланс';
 EXCEPTION WHEN check_violation THEN NULL;
 END;
 INSERT INTO orders(id,wallet_id,request_id,description,amount_cents,status) VALUES(o,w,gen_random_uuid(),'Демо',8000,'payment_pending');
 INSERT INTO payment_commands(id,order_id,wallet_id,amount_cents,request_id,sequence_no) VALUES(c,o,w,8000,gen_random_uuid(),1);
 UPDATE wallets SET last_command_no=1 WHERE id=w;
 INSERT INTO jobs(id,kind,command_id,status,lease_owner,lease_version,lease_until)
 VALUES(j,'pay_order',c,'processing',u,2,clock_timestamp()+interval '1 minute');
 BEGIN
  UPDATE wallets SET balance_cents=2000,last_entry_no=2 WHERE id=w;
  INSERT INTO ledger_entries(wallet_id,entry_no,order_id,amount_cents,balance_after_cents) VALUES(w,2,o,8000,2000);
  UPDATE jobs SET status='completed',lease_until=NULL,lease_owner=NULL,completed_at=now()
    WHERE id=j AND status='processing' AND lease_version=1 AND lease_owner=v AND lease_until>clock_timestamp();
  IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='P0010'; END IF;
 EXCEPTION WHEN SQLSTATE 'P0010' THEN NULL;
 END;
 IF (SELECT balance_cents FROM wallets WHERE id=w) <> 10000 OR EXISTS(SELECT FROM ledger_entries WHERE order_id=o)
 THEN RAISE EXCEPTION 'Потеря владения не привела к откату'; END IF;
 UPDATE wallets SET balance_cents=2000,last_entry_no=2 WHERE id=w;
 INSERT INTO ledger_entries(wallet_id,entry_no,order_id,amount_cents,balance_after_cents) VALUES(w,2,o,8000,2000);
 UPDATE orders SET status='paid',paid_at=now() WHERE id=o;
 UPDATE payment_commands SET status='succeeded',completed_at=now() WHERE id=c;
 UPDATE jobs SET status='completed',lease_until=NULL,lease_owner=NULL,completed_at=now()
    WHERE id=j AND status='processing' AND lease_version=2 AND lease_owner=u AND lease_until>clock_timestamp();
 IF NOT FOUND THEN RAISE EXCEPTION 'Владелец не смог завершить задание'; END IF;
 IF (SELECT sum(delta_cents) FROM ledger_entries WHERE wallet_id=w)<>2000 THEN RAISE EXCEPTION 'Сумма журнала'; END IF;
 BEGIN
  INSERT INTO ledger_entries(wallet_id,entry_no,order_id,amount_cents,balance_after_cents) VALUES(w,3,o,8000,0);
  RAISE EXCEPTION 'Повторное списание';
 EXCEPTION WHEN unique_violation THEN NULL;
 END;
 INSERT INTO reconciliation_runs(id) VALUES(gen_random_uuid());
 BEGIN
  INSERT INTO reconciliation_runs(id) VALUES(gen_random_uuid());
  RAISE EXCEPTION 'Два активных сканирования';
 EXCEPTION WHEN unique_violation THEN NULL;
 END;
 RAISE NOTICE 'OK';
END
$test$;
ROLLBACK;
