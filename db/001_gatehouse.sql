CREATE TABLE app_settings (key text PRIMARY KEY, value text NOT NULL);
INSERT INTO app_settings VALUES ('cursor_secret', gen_random_uuid()::text || gen_random_uuid()::text);

CREATE TABLE users (
    id text PRIMARY KEY DEFAULT gen_random_uuid()::text,
    email text NOT NULL UNIQUE, name text NOT NULL, password_hash text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE UNIQUE INDEX users_email_ci ON users(lower(email));
CREATE TABLE sessions (
    token_hash text PRIMARY KEY, user_id text NOT NULL REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(), expires_at timestamptz NOT NULL
);
CREATE TABLE login_failures (email text NOT NULL, created_at timestamptz NOT NULL DEFAULT clock_timestamp());
CREATE INDEX login_failures_email_time ON login_failures(email, created_at);
CREATE TABLE orgs (
    id text PRIMARY KEY DEFAULT gen_random_uuid()::text, name text NOT NULL, slug text NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE memberships (
    org_id text NOT NULL REFERENCES orgs(id), user_id text NOT NULL REFERENCES users(id),
    role text NOT NULL CHECK (role IN ('owner','staff')), created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (org_id, user_id)
);
CREATE INDEX memberships_user_org ON memberships(user_id, org_id);
CREATE TABLE events (
    id text PRIMARY KEY DEFAULT gen_random_uuid()::text, org_id text NOT NULL REFERENCES orgs(id),
    title text NOT NULL, description text NOT NULL DEFAULT '', timezone text NOT NULL,
    starts_at_local timestamp NOT NULL, ends_at_local timestamp NOT NULL,
    starts_at timestamptz NOT NULL, ends_at timestamptz NOT NULL CHECK (ends_at > starts_at),
    status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','published','cancelled')),
    cover_type text, cover_data bytea, created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX events_org_age ON events(org_id,created_at,id);
CREATE INDEX events_published ON events(created_at,id) WHERE status='published';
CREATE TABLE ticket_types (
    id text PRIMARY KEY DEFAULT gen_random_uuid()::text, event_id text NOT NULL REFERENCES events(id),
    name text NOT NULL, price_cents integer NOT NULL CHECK (price_cents BETWEEN 0 AND 100000000),
    quantity integer NOT NULL CHECK (quantity BETWEEN 1 AND 1000000),
    max_per_order integer NOT NULL DEFAULT 10 CHECK (max_per_order BETWEEN 1 AND 1000),
    allocated integer NOT NULL DEFAULT 0 CHECK (allocated BETWEEN 0 AND quantity),
    sales_start timestamptz, sales_end timestamptz, created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX types_event_age ON ticket_types(event_id,created_at,id);
CREATE TABLE orders (
    id text PRIMARY KEY DEFAULT gen_random_uuid()::text, user_id text NOT NULL REFERENCES users(id),
    event_id text NOT NULL REFERENCES events(id), total_cents bigint NOT NULL CHECK (total_cents>=0),
    status text NOT NULL CHECK (status IN ('pending','paid','expired','cancelled','partially_refunded','refunded')),
    expires_at timestamptz, card_last4 text CHECK (card_last4 ~ '^[0-9]{4}$'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX orders_user_age ON orders(user_id,created_at,id);
CREATE INDEX orders_event_age ON orders(event_id,created_at,id);
CREATE INDEX orders_age ON orders(created_at,id);
CREATE INDEX orders_due ON orders(expires_at,event_id) WHERE status='pending';
CREATE TABLE order_lines (
    order_id text NOT NULL REFERENCES orders(id), ticket_type_id text NOT NULL REFERENCES ticket_types(id),
    quantity integer NOT NULL CHECK (quantity>0), price_cents integer NOT NULL CHECK (price_cents>=0),
    PRIMARY KEY (order_id,ticket_type_id)
);
CREATE TABLE tickets (
    id text PRIMARY KEY DEFAULT gen_random_uuid()::text, order_id text REFERENCES orders(id),
    event_id text NOT NULL REFERENCES events(id), ticket_type_id text NOT NULL REFERENCES ticket_types(id),
    holder_email text NOT NULL, holder_name text NOT NULL, price_cents integer NOT NULL CHECK(price_cents>=0),
    code text NOT NULL UNIQUE DEFAULT replace(gen_random_uuid()::text || gen_random_uuid()::text,'-',''),
    status text NOT NULL DEFAULT 'valid' CHECK (status IN ('valid','checked_in','void')), checked_in_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX tickets_event_age ON tickets(event_id,created_at,id);
CREATE INDEX tickets_order_age ON tickets(order_id,created_at,id);
CREATE INDEX tickets_holder_age ON tickets(lower(holder_email),created_at,id);
CREATE TABLE waitlist (
    id text PRIMARY KEY DEFAULT gen_random_uuid()::text, event_id text NOT NULL REFERENCES events(id),
    ticket_type_id text NOT NULL REFERENCES ticket_types(id), user_id text NOT NULL REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(), UNIQUE(ticket_type_id,user_id)
);
CREATE INDEX waitlist_fifo ON waitlist(ticket_type_id,created_at,id);
CREATE TABLE ledger (
    id text PRIMARY KEY DEFAULT gen_random_uuid()::text, org_id text NOT NULL REFERENCES orgs(id),
    order_id text NOT NULL REFERENCES orders(id), type text NOT NULL CHECK(type IN ('payment','refund')),
    amount_cents bigint NOT NULL CHECK(amount_cents>=0), created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX ledger_org_age ON ledger(org_id,created_at,id);
CREATE UNIQUE INDEX one_payment_per_order ON ledger(order_id) WHERE type='payment';
CREATE TABLE refunds (
    id text PRIMARY KEY DEFAULT gen_random_uuid()::text, order_id text NOT NULL REFERENCES orders(id),
    amount_cents bigint NOT NULL CHECK(amount_cents>=0), ticket_ids text[] NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE idempotency (
    user_id text NOT NULL REFERENCES users(id), operation text NOT NULL, key text NOT NULL,
    fingerprint text NOT NULL, response jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(user_id,operation,key)
);
CREATE TABLE webhooks (
    id text PRIMARY KEY DEFAULT gen_random_uuid()::text, org_id text NOT NULL REFERENCES orgs(id),
    url text NOT NULL, events text[] NOT NULL, secret text NOT NULL, created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX webhooks_org_age ON webhooks(org_id,created_at,id);
CREATE TABLE webhook_jobs (
    id text PRIMARY KEY DEFAULT gen_random_uuid()::text, webhook_id text NOT NULL REFERENCES webhooks(id) ON DELETE CASCADE,
    event_id text NOT NULL, payload bytea NOT NULL, attempts integer NOT NULL DEFAULT 0,
    next_attempt_at timestamptz NOT NULL DEFAULT clock_timestamp(), done boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(), UNIQUE(webhook_id,event_id)
);
CREATE INDEX webhook_due ON webhook_jobs(next_attempt_at,id) WHERE NOT done;
CREATE TABLE webhook_attempts (
    id text PRIMARY KEY DEFAULT gen_random_uuid()::text, webhook_id text NOT NULL REFERENCES webhooks(id) ON DELETE CASCADE,
    event_id text NOT NULL, attempt integer NOT NULL, status_code integer, created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE(webhook_id,event_id,attempt)
);
CREATE INDEX webhook_attempt_age ON webhook_attempts(webhook_id,created_at,id);
