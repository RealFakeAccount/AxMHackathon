ALTER TABLE tickets
    ADD COLUMN transfer_count integer NOT NULL DEFAULT 0 CHECK (transfer_count BETWEEN 0 AND 3),
    ADD COLUMN issued_holder_email text,
    ADD COLUMN issued_holder_name text,
    ADD COLUMN issued_code text;

-- Compact checkout receipts must reproduce the original ticket even after a
-- transfer. Store its issuance fields once, only for orders that need them.
-- The runtime role cannot update these fields directly.
CREATE FUNCTION snapshot_ticket_issuance() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.issued_holder_email := OLD.holder_email;
    NEW.issued_holder_name := OLD.holder_name;
    NEW.issued_code := OLD.code;
    RETURN NEW;
END;
$$;
CREATE TRIGGER ticket_first_transfer BEFORE UPDATE OF transfer_count ON tickets
    FOR EACH ROW WHEN (OLD.order_id IS NOT NULL AND OLD.transfer_count = 0 AND NEW.transfer_count = 1)
    EXECUTE FUNCTION snapshot_ticket_issuance();

REVOKE EXECUTE ON FUNCTION snapshot_ticket_issuance() FROM PUBLIC;
GRANT UPDATE (holder_email, holder_name, code, transfer_count) ON tickets TO gatehouse_app;
