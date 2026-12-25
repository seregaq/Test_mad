-- Магазин • проект 0.1 • запуск в пустой store_db. Идентификаторы UUID генерирует приложение.
BEGIN;
CREATE SCHEMA store;
SET LOCAL search_path = store, pg_catalog;

-- Учётная запись. Регистрация покупателя и кошелька атомарна.
CREATE TABLE users (
 id uuid PRIMARY KEY,
 email text NOT NULL CHECK (email = btrim(email) AND email <> ''),
 password_hash text NOT NULL,
 role text NOT NULL DEFAULT 'customer' CHECK (role IN ('customer','admin')),
 active boolean NOT NULL DEFAULT true,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX users_email_ci ON users(lower(email));

-- Серверные сессии. В БД хранится только дайджест случайного токена.
CREATE TABLE sessions (
 token_digest bytea PRIMARY KEY,
 user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 created_at timestamptz NOT NULL DEFAULT now(),
 expires_at timestamptz NOT NULL,
 revoked_at timestamptz,
 CHECK (expires_at > created_at)
);
CREATE INDEX sessions_user ON sessions(user_id);
CREATE INDEX sessions_expiry ON sessions(expires_at);

-- Счёт. Оба счётчика изменяются под блокировкой строки.
CREATE TABLE wallets (
 id uuid PRIMARY KEY,
 user_id uuid NOT NULL UNIQUE REFERENCES users(id),
 currency text NOT NULL DEFAULT 'USD' CHECK (currency='USD'),
 balance_cents bigint NOT NULL DEFAULT 0 CHECK (balance_cents >= 0),
 last_command_no bigint NOT NULL DEFAULT 0 CHECK (last_command_no >= 0),
 last_entry_no bigint NOT NULL DEFAULT 0 CHECK (last_entry_no >= 0),
 created_at timestamptz NOT NULL DEFAULT now()
);

-- Зафиксированная цена при оформлении. Владелец и валюта определяются через кошелёк.
CREATE TABLE orders (
 id uuid PRIMARY KEY,
 wallet_id uuid NOT NULL REFERENCES wallets(id),
 request_id uuid NOT NULL,
 description text NOT NULL,
 amount_cents bigint NOT NULL CHECK (amount_cents > 0),
 status text NOT NULL DEFAULT 'created' CHECK (status IN ('created','payment_pending','paid','rejected')),
 created_at timestamptz NOT NULL DEFAULT now(),
 paid_at timestamptz,
 CHECK ((status='paid') = (paid_at IS NOT NULL)),
 UNIQUE (wallet_id,request_id),
 UNIQUE (id,wallet_id,amount_cents)
);
CREATE INDEX orders_history ON orders(wallet_id,created_at DESC,id);

-- Одна бизнес-попытка на заказ. Технические повторы сохраняют идентичность команды.
CREATE TABLE payment_commands (
 id uuid PRIMARY KEY,
 order_id uuid NOT NULL UNIQUE,
 wallet_id uuid NOT NULL REFERENCES wallets(id),
 amount_cents bigint NOT NULL,
 request_id uuid NOT NULL,
 sequence_no bigint NOT NULL CHECK (sequence_no > 0),
 status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','succeeded','rejected')),
 rejection_reason text,
 created_at timestamptz NOT NULL DEFAULT now(),
 completed_at timestamptz,
 FOREIGN KEY (order_id,wallet_id,amount_cents) REFERENCES orders(id,wallet_id,amount_cents),
 UNIQUE (wallet_id,request_id),
 UNIQUE (wallet_id,sequence_no),
 CHECK ((status='pending') = (completed_at IS NULL)),
 CHECK ((status='rejected') = (rejection_reason IS NOT NULL))
);
CREATE INDEX commands_head ON payment_commands(wallet_id,sequence_no) WHERE status='pending';

-- Пополнение. id передаётся оператору как merchant_payment_id. Ставка и комиссия фиксируются при создании.
CREATE TABLE payments (
 id uuid PRIMARY KEY,
 wallet_id uuid NOT NULL REFERENCES wallets(id),
 request_id uuid NOT NULL,
 provider_payment_id uuid UNIQUE,
 amount_cents bigint NOT NULL CHECK (amount_cents >= 100),
 fee_bps smallint NOT NULL DEFAULT 0 CHECK (fee_bps BETWEEN 0 AND 10000),
 fee_cents bigint NOT NULL DEFAULT 0 CHECK (fee_cents >= 0 AND fee_cents < amount_cents),
 credit_cents bigint GENERATED ALWAYS AS (amount_cents-fee_cents) STORED,
 status text NOT NULL DEFAULT 'created' CHECK (status IN ('created','pending','credited','cancelled','refund_pending','refunded','review')),
 provider_status text CHECK (provider_status IN ('created','pending','succeeded','declined','cancelled')),
 provider_version bigint CHECK (provider_version > 0),
 provider_updated_at timestamptz,
 provider_paid_at timestamptz,
 credited_at timestamptz,
 credit_source text CHECK (credit_source IN ('webhook','reconciliation')),
 cancelled_at timestamptz,
 cancel_reason text CHECK (cancel_reason IN ('customer','declined','provider')),
 cancel_request_id uuid UNIQUE,
 created_at timestamptz NOT NULL DEFAULT now(),
 UNIQUE (wallet_id,request_id),
 UNIQUE (id,wallet_id,credit_cents),
 UNIQUE (id,amount_cents),
 CHECK (num_nonnulls(provider_status,provider_version,provider_updated_at) IN (0,3)),
 CHECK (provider_status IS NULL OR provider_payment_id IS NOT NULL),
 CHECK ((provider_status IS NOT DISTINCT FROM 'succeeded') = (provider_paid_at IS NOT NULL)),
 CHECK ((status='credited') = (credited_at IS NOT NULL)),
 CHECK ((status='credited') = (credit_source IS NOT NULL)),
 CHECK (status NOT IN ('credited','refund_pending','refunded') OR provider_paid_at IS NOT NULL),
 CHECK ((cancel_reason IS NULL) = (cancelled_at IS NULL)),
 CHECK ((cancel_reason IS NOT DISTINCT FROM 'customer') = (cancel_request_id IS NOT NULL)),
 CHECK (status NOT IN ('cancelled','refund_pending','refunded') OR cancelled_at IS NOT NULL),
 CHECK (status NOT IN ('created','pending','credited') OR cancelled_at IS NULL),
 CHECK (status NOT IN ('refund_pending','refunded') OR cancel_request_id IS NOT NULL)
);
CREATE INDEX payments_history ON payments(wallet_id,created_at DESC,id);
CREATE INDEX payments_open ON payments(created_at,id) WHERE status IN ('created','pending','refund_pending','review');

-- Возврат на исходный способ оплаты. id сохраняется при всех повторах.
CREATE TABLE refunds (
 id uuid PRIMARY KEY,
 payment_id uuid NOT NULL UNIQUE,
 amount_cents bigint NOT NULL,
 provider_refund_id uuid UNIQUE,
 status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','processing','succeeded','review')),
 created_at timestamptz NOT NULL DEFAULT now(),
 completed_at timestamptz,
 FOREIGN KEY (payment_id,amount_cents) REFERENCES payments(id,amount_cents),
 CHECK ((status='succeeded') = (completed_at IS NOT NULL)),
 CHECK (status <> 'succeeded' OR provider_refund_id IS NOT NULL)
);

-- Движения в порядке фактического исполнения. Сумма положительна, направление задаёт основание.
CREATE TABLE ledger_entries (
 wallet_id uuid NOT NULL REFERENCES wallets(id),
 entry_no bigint NOT NULL CHECK (entry_no > 0),
 payment_id uuid UNIQUE,
 order_id uuid UNIQUE REFERENCES payment_commands(order_id),
 amount_cents bigint NOT NULL CHECK (amount_cents > 0),
 delta_cents bigint GENERATED ALWAYS AS (CASE WHEN payment_id IS NULL THEN -amount_cents ELSE amount_cents END) STORED,
 balance_after_cents bigint NOT NULL CHECK (balance_after_cents >= 0),
 posted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY (wallet_id,entry_no),
 CHECK (num_nonnulls(payment_id,order_id)=1),
 FOREIGN KEY (payment_id,wallet_id,amount_cents) REFERENCES payments(id,wallet_id,credit_cents),
 FOREIGN KEY (order_id,wallet_id,amount_cents) REFERENCES orders(id,wallet_id,amount_cents)
);

-- Журнал достоверных входящих событий. snapshot содержит разрешённые поля, включая сумму и валюту.
CREATE TABLE webhook_events (
 event_id uuid PRIMARY KEY,
 provider_payment_id uuid NOT NULL,
 merchant_payment_id uuid NOT NULL,
 payment_id uuid REFERENCES payments(id),
 provider_version bigint NOT NULL CHECK (provider_version > 0),
 snapshot jsonb NOT NULL CHECK (jsonb_typeof(snapshot)='object'),
 deliveries integer NOT NULL DEFAULT 1 CHECK (deliveries > 0),
 received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 last_received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 result text CHECK (result IN ('applied','duplicate','stale','review')),
 processed_at timestamptz,
 CHECK ((result IS NULL) = (processed_at IS NULL)),
 CHECK (payment_id IS NULL OR payment_id=merchant_payment_id)
);
CREATE INDEX events_history ON webhook_events(provider_payment_id,received_at DESC);
CREATE INDEX events_local ON webhook_events(payment_id);

-- Один оператор. Уникальный индекс защищает от двойной регистрации активного сканирования.
CREATE TABLE reconciliation_runs (
 id uuid PRIMARY KEY,
 status text NOT NULL DEFAULT 'running' CHECK (status IN ('running','processing','completed','partial','failed','interrupted')),
 started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 scan_finished_at timestamptz,
 finished_at timestamptz,
 checked_count bigint NOT NULL DEFAULT 0 CHECK (checked_count >= 0),
 matched_count bigint NOT NULL DEFAULT 0 CHECK (matched_count BETWEEN 0 AND checked_count),
 discrepancy_count bigint NOT NULL DEFAULT 0 CHECK (discrepancy_count >= 0),
 recovered_count bigint NOT NULL DEFAULT 0 CHECK (recovered_count BETWEEN 0 AND discrepancy_count),
 recovered_cents numeric(30,0) NOT NULL DEFAULT 0 CHECK (recovered_cents >= 0),
 cancelled_count bigint NOT NULL DEFAULT 0 CHECK (cancelled_count >= 0),
 refund_count bigint NOT NULL DEFAULT 0 CHECK (refund_count >= 0),
 error_count bigint NOT NULL DEFAULT 0 CHECK (error_count >= 0),
 error_message text,
 CHECK ((status IN ('running','processing')) = (finished_at IS NULL))
);
CREATE UNIQUE INDEX one_scan ON reconciliation_runs(status) WHERE status='running';
CREATE INDEX runs_history ON reconciliation_runs(started_at DESC);

-- Только расхождения и ошибки. Исходный снимок нужен для асинхронного исполнения после перезапуска.
CREATE TABLE reconciliation_items (
 id uuid PRIMARY KEY,
 run_id uuid NOT NULL REFERENCES reconciliation_runs(id),
 payment_id uuid REFERENCES payments(id),
 provider_payment_id uuid,
 kind text NOT NULL CHECK (kind IN ('missing_credit','declined','late_success','unlinked','mismatch','check_error','refund_check','state_lag')),
 local_before text,
 local_after text,
 provider_version bigint CHECK (provider_version > 0),
 snapshot jsonb CHECK (jsonb_typeof(snapshot)='object'),
 resolution text NOT NULL DEFAULT 'open' CHECK (resolution IN ('open','recovered','cancelled','refund_started','aligned','already_resolved','error','review')),
 recovered_cents bigint NOT NULL DEFAULT 0 CHECK (recovered_cents >= 0),
 error_code text,
 error_message text,
 detected_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 resolved_at timestamptz,
 CHECK ((resolution='recovered') = (recovered_cents > 0)),
 CHECK (resolution <> 'recovered' OR payment_id IS NOT NULL),
 CHECK ((resolution='open') = (resolved_at IS NULL)),
 CHECK (resolution <> 'error' OR error_code IS NOT NULL),
 UNIQUE(run_id,payment_id),
 UNIQUE(run_id,provider_payment_id)
);
CREATE INDEX items_payment ON reconciliation_items(payment_id,detected_at DESC);
CREATE UNIQUE INDEX recovered_once ON reconciliation_items(payment_id) WHERE resolution='recovered';
CREATE UNIQUE INDEX one_pending_repair ON reconciliation_items(payment_id) WHERE resolution='open';

-- Технические задания. Один объект и один обработчик. Повтор использует ту же строку.
CREATE TABLE jobs (
 id uuid PRIMARY KEY,
 kind text NOT NULL CHECK (kind IN ('webhook','pay_order','repair','refund','create_payment','cancel_payment')),
 event_id uuid REFERENCES webhook_events(event_id),
 command_id uuid REFERENCES payment_commands(id),
 item_id uuid REFERENCES reconciliation_items(id),
 refund_id uuid REFERENCES refunds(id),
 payment_id uuid REFERENCES payments(id),
 status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','processing','retry','completed','failed')),
 available_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 attempt_count integer NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
 lease_owner uuid,
 lease_until timestamptz,
 lease_version bigint NOT NULL DEFAULT 0 CHECK (lease_version >= 0),
 last_error text,
 created_at timestamptz NOT NULL DEFAULT now(),
 completed_at timestamptz,
 CHECK (num_nonnulls(event_id,command_id,item_id,refund_id,payment_id)=1),
 CHECK (CASE kind WHEN 'webhook' THEN event_id IS NOT NULL WHEN 'pay_order' THEN command_id IS NOT NULL
       WHEN 'repair' THEN item_id IS NOT NULL WHEN 'refund' THEN refund_id IS NOT NULL
       ELSE payment_id IS NOT NULL END),
 CHECK ((status='processing') = (lease_owner IS NOT NULL)),
 CHECK ((status='processing') = (lease_until IS NOT NULL)),
 CHECK ((status IN ('completed','failed')) = (completed_at IS NOT NULL))
);
CREATE UNIQUE INDEX job_event ON jobs(event_id) WHERE event_id IS NOT NULL;
CREATE UNIQUE INDEX job_command ON jobs(command_id) WHERE command_id IS NOT NULL;
CREATE UNIQUE INDEX job_item ON jobs(item_id) WHERE item_id IS NOT NULL;
CREATE UNIQUE INDEX job_refund ON jobs(refund_id) WHERE refund_id IS NOT NULL;
CREATE UNIQUE INDEX job_payment ON jobs(payment_id,kind) WHERE payment_id IS NOT NULL;
CREATE INDEX jobs_ready ON jobs(available_at,id) WHERE status IN ('pending','retry');
CREATE INDEX jobs_expired ON jobs(lease_until,id) WHERE status='processing';

-- revision: 0002
SET LOCAL search_path = store, pg_catalog;

CREATE TABLE reconciliation_checkpoints (
    provider_name text PRIMARY KEY,
    last_cursor bigint NOT NULL CHECK (last_cursor >= 0),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
ALTER TABLE reconciliation_runs ADD COLUMN mode text NOT NULL DEFAULT 'full'
    CHECK (mode IN ('incremental','stuck','full'));
DROP INDEX one_scan;
CREATE UNIQUE INDEX one_scan ON reconciliation_runs(mode) WHERE status='running';
CREATE INDEX runs_schedule ON reconciliation_runs(mode, scan_finished_at DESC)
    WHERE scan_finished_at IS NOT NULL;
CREATE INDEX payments_waiting ON payments(created_at,id) WHERE status IN ('created','pending');

ALTER TABLE reconciliation_items
    DROP CONSTRAINT reconciliation_items_resolution_check,
    ADD COLUMN repair_item_id uuid REFERENCES reconciliation_items(id),
    ADD CHECK (resolution IN ('open','recovered','cancelled','refund_started','aligned',
                              'already_resolved','already_processing','error','review')),
    ADD CHECK ((resolution='already_processing') = (repair_item_id IS NOT NULL)),
    ADD CHECK (repair_item_id <> id);
CREATE INDEX linked_repairs ON reconciliation_items(repair_item_id,provider_version DESC)
    WHERE repair_item_id IS NOT NULL;

ALTER TABLE orders DROP CONSTRAINT orders_status_check,
    ADD CHECK (status IN ('created','payment_pending','paid','rejected',
                          'technical_failure','manual_review'));
ALTER TABLE payment_commands
    DROP CONSTRAINT payment_commands_status_check,
    DROP CONSTRAINT payment_commands_check,
    ADD CHECK (status IN ('pending','processing','succeeded','rejected',
                          'technical_failure','manual_review')),
    ADD CHECK ((status IN ('pending','processing','manual_review')) = (completed_at IS NULL));
DROP INDEX commands_head;
CREATE INDEX commands_head ON payment_commands(wallet_id,sequence_no)
    WHERE status IN ('pending','processing','manual_review');
ALTER TABLE jobs
    ADD COLUMN manual_retry_count integer NOT NULL DEFAULT 0 CHECK (manual_retry_count >= 0),
    ADD COLUMN restarted_at timestamptz;

-- Never guess the outcome of an old failed command during an upgrade.
WITH blocked AS (
    UPDATE payment_commands c SET status='manual_review'
    FROM jobs j WHERE j.command_id=c.id AND j.status='failed' AND c.status='pending'
    RETURNING c.order_id
)
UPDATE orders o SET status='manual_review' FROM blocked b
WHERE o.id=b.order_id AND o.status='payment_pending';

-- Also repair optional fields in notifications queued before the upgrade.
UPDATE webhook_events SET snapshot=snapshot || '{"paid_at":null}'::jsonb
WHERE NOT snapshot ? 'paid_at';
COMMIT;
