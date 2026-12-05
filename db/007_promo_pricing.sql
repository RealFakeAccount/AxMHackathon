ALTER TABLE events ADD COLUMN tax_rate_bps integer NOT NULL DEFAULT 0 CHECK (tax_rate_bps BETWEEN 0 AND 2500);
ALTER TABLE ticket_types ADD COLUMN fee_cents integer NOT NULL DEFAULT 0 CHECK (fee_cents BETWEEN 0 AND 100000000);

CREATE TABLE promo_codes (
    id text PRIMARY KEY DEFAULT gen_random_uuid()::text,
    event_id text NOT NULL REFERENCES events(id),
    code text NOT NULL CHECK (code ~ '^[A-Z0-9-]{4,32}$'),
    discount_type text NOT NULL CHECK (discount_type IN ('percent','amount')),
    discount_value numeric NOT NULL CHECK (discount_value >= 1 AND discount_value = trunc(discount_value)
        AND (discount_type <> 'percent' OR discount_value <= 100)),
    max_redemptions numeric CHECK (max_redemptions >= 1 AND max_redemptions = trunc(max_redemptions)),
    ticket_type_ids text[] NOT NULL DEFAULT '{}',
    starts_at timestamptz, ends_at timestamptz CHECK (ends_at > starts_at),
    active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE(event_id,code)
);
CREATE INDEX promo_event_age ON promo_codes(event_id,created_at,id);

-- Old orders and direct fixture inserts have no fees, tax or discount.
ALTER TABLE orders
    ADD COLUMN promo_id text REFERENCES promo_codes(id),
    ADD COLUMN discount_cents bigint NOT NULL DEFAULT 0 CHECK (discount_cents >= 0),
    ADD COLUMN fees_cents bigint NOT NULL DEFAULT 0 CHECK (fees_cents >= 0),
    ADD COLUMN tax_cents bigint NOT NULL DEFAULT 0 CHECK (tax_cents >= 0);
ALTER TABLE orders ADD COLUMN subtotal_cents bigint GENERATED ALWAYS AS
    (total_cents + discount_cents - fees_cents - tax_cents) STORED;
CREATE INDEX orders_promo_redemptions ON orders(promo_id,user_id) INCLUDE(status,expires_at)
    WHERE promo_id IS NOT NULL;

ALTER TABLE order_lines
    ADD COLUMN discount_cents integer NOT NULL DEFAULT 0 CHECK (discount_cents BETWEEN 0 AND price_cents),
    ADD COLUMN fee_cents integer NOT NULL DEFAULT 0 CHECK (fee_cents >= 0),
    ADD COLUMN tax_cents integer NOT NULL DEFAULT 0 CHECK (tax_cents >= 0);
ALTER TABLE order_lines ADD COLUMN price_paid_cents integer GENERATED ALWAYS AS (price_cents - discount_cents) STORED;

ALTER TABLE tickets
    ADD COLUMN discount_cents integer NOT NULL DEFAULT 0 CHECK (discount_cents BETWEEN 0 AND price_cents),
    ADD COLUMN fee_cents integer NOT NULL DEFAULT 0 CHECK (fee_cents >= 0),
    ADD COLUMN tax_cents integer NOT NULL DEFAULT 0 CHECK (tax_cents >= 0),
    ADD COLUMN refunded_cents integer NOT NULL DEFAULT 0 CHECK (refunded_cents >= 0);
ALTER TABLE tickets ADD COLUMN price_paid_cents integer GENERATED ALWAYS AS (price_cents - discount_cents) STORED;
UPDATE tickets SET refunded_cents=price_cents WHERE status='void' AND price_cents>0;

-- Historic entries predate fees and tax. Preserve their immutable amounts.
ALTER TABLE ledger
    ADD COLUMN fees_cents bigint NOT NULL DEFAULT 0 CHECK (fees_cents >= 0),
    ADD COLUMN tax_cents bigint NOT NULL DEFAULT 0 CHECK (tax_cents >= 0);
GRANT SELECT, INSERT ON promo_codes TO gatehouse_app;
GRANT UPDATE (max_redemptions,ends_at,active) ON promo_codes TO gatehouse_app;
GRANT UPDATE (tax_rate_bps) ON events TO gatehouse_app;
GRANT UPDATE (fee_cents) ON ticket_types TO gatehouse_app;
GRANT UPDATE (refunded_cents) ON tickets TO gatehouse_app;
