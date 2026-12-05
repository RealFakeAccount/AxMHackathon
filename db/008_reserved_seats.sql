ALTER TABLE ticket_types ADD COLUMN seated boolean NOT NULL DEFAULT false;
ALTER TABLE order_lines ADD COLUMN seats text[],
    ADD CONSTRAINT line_seat_count CHECK (seats IS NULL OR cardinality(seats) = quantity);
ALTER TABLE tickets ADD COLUMN seat text;

-- A seat has one current order. Old order lines and tickets retain their original labels.
CREATE TABLE reserved_seats (
    ticket_type_id text NOT NULL REFERENCES ticket_types(id),
    label text COLLATE "C" NOT NULL CHECK (label ~ '^[A-Za-z0-9-]{1,10}$'),
    seat_key text COLLATE "C" GENERATED ALWAYS AS (upper(label)) STORED,
    position integer NOT NULL CHECK (position BETWEEN 1 AND 5000),
    order_id text REFERENCES orders(id),
    PRIMARY KEY (ticket_type_id, seat_key),
    UNIQUE (ticket_type_id, position)
);
CREATE INDEX reserved_seats_order_idx ON reserved_seats (order_id) WHERE order_id IS NOT NULL;
CREATE UNIQUE INDEX tickets_current_seat_idx ON tickets (ticket_type_id, seat)
    WHERE seat IS NOT NULL AND status <> 'void';

GRANT SELECT, INSERT, UPDATE (order_id) ON reserved_seats TO gatehouse_app;
GRANT UPDATE (seats) ON order_lines TO gatehouse_app;
