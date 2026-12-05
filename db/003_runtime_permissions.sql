GRANT SELECT ON schema_migrations, app_settings TO gatehouse_app;

GRANT SELECT, INSERT ON users, orgs, events, ticket_types, orders, order_lines, tickets,
    refunds, ledger, idempotency, webhook_jobs, webhook_attempts TO gatehouse_app;
GRANT SELECT, INSERT, DELETE ON sessions, login_failures, memberships, waitlist, webhooks
    TO gatehouse_app;

-- PostgreSQL requires UPDATE on a column to take a row lock on these records.
GRANT UPDATE (created_at) ON orgs, webhooks TO gatehouse_app;

GRANT UPDATE (role) ON memberships TO gatehouse_app;
GRANT UPDATE (title, description, timezone, starts_at_local, ends_at_local,
              starts_at, ends_at, status, cover_type, cover_data) ON events TO gatehouse_app;
GRANT UPDATE (name, price_cents, quantity, max_per_order, sales_start, sales_end, allocated)
    ON ticket_types TO gatehouse_app;
GRANT UPDATE (status, card_last4) ON orders TO gatehouse_app;
GRANT UPDATE (status, checked_in_at) ON tickets TO gatehouse_app;
GRANT UPDATE (attempts, next_attempt_at, done) ON webhook_jobs TO gatehouse_app;
GRANT UPDATE (status_code) ON webhook_attempts TO gatehouse_app;

REVOKE EXECUTE ON FUNCTION prevent_ledger_rewrite() FROM PUBLIC;
