-- Независимый мок • проект 0.1 • запуск в пустой provider_db.
BEGIN;
CREATE SCHEMA provider;
SET LOCAL search_path = provider, pg_catalog;

-- Идентификатор магазина обеспечивает идемпотентность создания. Отмена имеет собственный ключ.
CREATE TABLE payments (
 id uuid PRIMARY KEY,
 merchant_payment_id uuid NOT NULL UNIQUE,
 cancel_request_id uuid UNIQUE,
 amount_cents bigint NOT NULL CHECK (amount_cents >= 100),
 currency text NOT NULL DEFAULT 'USD' CHECK (currency='USD'),
 status text NOT NULL DEFAULT 'created' CHECK (status IN ('created','pending','succeeded','declined','cancelled')),
 version bigint NOT NULL DEFAULT 1 CHECK (version > 0),
 created_at timestamptz NOT NULL DEFAULT now(),
 updated_at timestamptz NOT NULL DEFAULT now(),
 paid_at timestamptz,
 CHECK ((status='succeeded') = (paid_at IS NOT NULL)),
 UNIQUE (id,amount_cents)
);
CREATE INDEX payments_scan ON payments(created_at,id);

-- В рамках демо возможен только полный возврат. Успешный платёж сохраняет статус succeeded.
CREATE TABLE refunds (
 id uuid PRIMARY KEY,
 merchant_refund_id uuid NOT NULL UNIQUE,
 payment_id uuid NOT NULL UNIQUE,
 amount_cents bigint NOT NULL,
 status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','succeeded','failed')),
 created_at timestamptz NOT NULL DEFAULT now(),
 completed_at timestamptz,
 error_code text,
 FOREIGN KEY (payment_id,amount_cents) REFERENCES payments(id,amount_cents),
 CHECK ((status='pending') = (completed_at IS NULL)),
 CHECK ((status='failed') = (error_code IS NOT NULL))
);

-- Неизменяемый снимок состояния. Каждый новый статус и его событие фиксируются одной транзакцией.
CREATE TABLE events (
 id uuid PRIMARY KEY,
 payment_id uuid NOT NULL REFERENCES payments(id),
 payment_version bigint NOT NULL CHECK (payment_version > 0),
 snapshot jsonb NOT NULL CHECK (jsonb_typeof(snapshot)='object'),
 occurred_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 UNIQUE(payment_id,payment_version)
);

-- Повтор и дубликат создают отдельные доставки одного event_id. Режимы manual и dropped не забираются воркером.
CREATE TABLE deliveries (
 id uuid PRIMARY KEY,
 event_id uuid NOT NULL REFERENCES events(id),
 status text NOT NULL DEFAULT 'ready' CHECK (status IN ('ready','sending','sent','dropped','manual','failed')),
 available_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 lease_until timestamptz,
 lease_version bigint NOT NULL DEFAULT 0 CHECK (lease_version >= 0),
 attempt_count integer NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
 last_http_status smallint CHECK (last_http_status BETWEEN 100 AND 599),
 last_error text,
 created_at timestamptz NOT NULL DEFAULT now(),
 sent_at timestamptz,
 CHECK ((status='sending') = (lease_until IS NOT NULL)),
 CHECK ((status='sent') = (sent_at IS NOT NULL))
);
CREATE INDEX deliveries_history ON deliveries(event_id,created_at);
CREATE INDEX deliveries_ready ON deliveries(available_at,id) WHERE status='ready';
CREATE INDEX deliveries_expired ON deliveries(lease_until,id) WHERE status='sending';

-- revision: 0002
SET LOCAL search_path = provider, pg_catalog;

-- A sequence can be committed out of order. Updating one row serializes event
-- publication through COMMIT, and rolls back the cursor with a failed insert.
ALTER TABLE events ADD COLUMN change_no bigint;
WITH numbered AS (
    SELECT id, row_number() OVER (ORDER BY occurred_at, payment_id, payment_version) AS n
    FROM events
)
UPDATE events e SET change_no=n.n FROM numbered n WHERE e.id=n.id;

CREATE TABLE change_cursor (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    last_cursor bigint NOT NULL CHECK (last_cursor >= 0)
);
INSERT INTO change_cursor(last_cursor) SELECT count(*) FROM events;

CREATE FUNCTION provider.next_change_no() RETURNS bigint LANGUAGE sql VOLATILE
AS $$
    UPDATE provider.change_cursor SET last_cursor=last_cursor+1 RETURNING last_cursor
$$;
ALTER TABLE events
    ALTER COLUMN change_no SET DEFAULT provider.next_change_no(),
    ALTER COLUMN change_no SET NOT NULL,
    ADD UNIQUE(change_no);
COMMIT;
