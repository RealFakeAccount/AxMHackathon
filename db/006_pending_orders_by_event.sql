CREATE INDEX orders_pending_event ON orders(event_id) WHERE status='pending';
