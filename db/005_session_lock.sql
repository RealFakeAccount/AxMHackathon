-- PostgreSQL requires an UPDATE column grant to lock a row during SELECT.
-- Permission writes lock the session against logout. Its expiry remains read-only.
GRANT UPDATE (created_at) ON sessions TO gatehouse_app;
