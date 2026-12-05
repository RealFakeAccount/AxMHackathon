"""Manage named seats under the same event lock as inventory and waitlist promotions."""
import re

from .common import fail


LABEL = re.compile(r"[A-Za-z0-9-]{1,10}")


def canonical_labels(value):
    if not isinstance(value, list) or not 1 <= len(value) <= 5000:
        fail(400)
    if any(not isinstance(label, str) or not LABEL.fullmatch(label) for label in value):
        fail(400)
    keys = {label.upper() for label in value}
    if len(keys) != len(value):
        fail(400)
    return sorted(keys)


def create(conn, type_id, labels):
    conn.execute("""INSERT INTO reserved_seats(ticket_type_id, label, position)
                    SELECT %s, label, position FROM unnest(%s::text[]) WITH ORDINALITY AS s(label, position)""",
                 (type_id, labels))


def resolve(conn, types, requested):
    """Return configured spelling and whether an otherwise valid selection is occupied."""
    if any(t["seated"] != (t["id"] in requested) for t in types):
        fail(400)
    if not requested:
        return {}, False
    ids, keys = _columns(requested)
    rows = conn.execute("""SELECT s.ticket_type_id,s.seat_key,s.label,s.order_id
                           FROM unnest(%s::text[], %s::text[]) AS r(type_id, key)
                           JOIN reserved_seats s ON (s.ticket_type_id,s.seat_key)=(r.type_id,r.key)""",
                        (ids, keys)).fetchall()
    if len(rows) != len(keys):
        fail(400)
    labels = {(r["ticket_type_id"], r["seat_key"]): r["label"] for r in rows}
    return ({type_id: [labels[type_id, key] for key in seat_keys] for type_id, seat_keys in requested.items()},
            any(r["order_id"] is not None for r in rows))


def _columns(by_type):
    ids = []
    labels = []
    for type_id, type_labels in by_type.items():
        ids.extend([type_id] * len(type_labels))
        labels.extend(type_labels)
    return ids, labels


def reserve(conn, order_id, items):
    by_type = {item["ticket_type_id"]: item["seats"] for item in items if "seats" in item}
    ids, labels = _columns(by_type)
    updated = conn.execute("""UPDATE reserved_seats s SET order_id=%s
                              FROM unnest(%s::text[], %s::text[]) AS r(type_id,key)
                              WHERE (s.ticket_type_id,s.seat_key)=(r.type_id,r.key)
                              AND s.order_id IS NULL""", (order_id, ids, [s.upper() for s in labels]))
    if updated.rowcount != len(labels):
        fail(409, "seat_unavailable")
    conn.execute("""UPDATE order_lines l SET seats=r.labels
                    FROM (SELECT type_id, array_agg(label ORDER BY pos) AS labels
                          FROM unnest(%s::text[], %s::text[]) WITH ORDINALITY AS s(type_id,label,pos)
                          GROUP BY type_id) r
                    WHERE l.order_id=%s AND l.ticket_type_id=r.type_id""", (ids, labels, order_id))


def available_labels(conn, type_id, count):
    rows = conn.execute("""SELECT label FROM reserved_seats WHERE ticket_type_id=%s AND order_id IS NULL
                           ORDER BY position LIMIT %s""", (type_id, count))
    return [r["label"] for r in rows]


def release_order(conn, order_id):
    conn.execute("UPDATE reserved_seats SET order_id=NULL WHERE order_id=%s", (order_id,))


def release_tickets(conn, order_id, tickets):
    selected = [ticket for ticket in tickets if ticket["seat"] is not None]
    if selected:
        conn.execute("""UPDATE reserved_seats s SET order_id=NULL
                        FROM unnest(%s::text[], %s::text[]) AS r(type_id,key)
                        WHERE (s.ticket_type_id,s.seat_key)=(r.type_id,r.key) AND s.order_id=%s""",
                     ([t["ticket_type_id"] for t in selected], [t["seat"].upper() for t in selected], order_id))


def release_event(conn, event_id):
    conn.execute("""UPDATE reserved_seats s SET order_id=NULL FROM ticket_types t
                    WHERE t.event_id=%s AND s.ticket_type_id=t.id AND s.order_id IS NOT NULL""", (event_id,))
