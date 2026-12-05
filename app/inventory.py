"""Inventory transitions protected by event and ticket-type row locks."""
import os
from collections import Counter

from .common import utc
from .db import connection
from .webhooks import cancellation_recipients, emit, enqueue_notifications


ORDER_SELECT = """
    SELECT o.id, o.user_id, o.event_id, o.total_cents, o.expires_at, o.card_last4, o.created_at,
           CASE WHEN o.status='pending' AND o.expires_at <= statement_timestamp()
                THEN 'expired' ELSE o.status END AS status,
           COALESCE((SELECT jsonb_agg(jsonb_build_object(
                           'ticket_type_id', l.ticket_type_id, 'quantity', l.quantity,
                           'price_cents', l.price_cents) ORDER BY l.ticket_type_id)
                     FROM order_lines l WHERE l.order_id = o.id), '[]'::jsonb) AS items
    FROM orders o
"""


def order_json(row):
    return {
        'id': row['id'], 'user_id': row['user_id'], 'event_id': row['event_id'],
        'items': row['items'], 'total_cents': row['total_cents'], 'status': row['status'],
        'expires_at': utc(row['expires_at']) if row['expires_at'] else None,
        'card_last4': row['card_last4'], 'created_at': utc(row['created_at']),
    }


def ticket_json(row):
    return {
        'id': row['id'], 'order_id': row['order_id'], 'event_id': row['event_id'],
        'ticket_type_id': row['ticket_type_id'], 'holder_email': row['holder_email'],
        'holder_name': row['holder_name'], 'price_cents': row['price_cents'],
        'code': row['code'], 'status': row['status'], 'created_at': utc(row['created_at']),
        'checked_in_at': utc(row['checked_in_at']) if row['checked_in_at'] else None,
    }


def read_order(conn, order_id):
    return conn.execute(ORDER_SELECT + ' WHERE o.id = %s', (order_id,)).fetchone()


def issued_ticket_rows(conn, order_id):
    """Buffer the original ticket fields before commit, one row per issued unit across all types."""
    return conn.execute('''
        SELECT id, order_id, event_id, ticket_type_id, holder_email, holder_name, price_cents,
               code, created_at, 'valid' AS status, NULL::timestamptz AS checked_in_at
        FROM tickets WHERE order_id = %s ORDER BY created_at, id
    ''', (order_id,))


def insert_tickets(conn, event, order):
    conn.execute('''
        INSERT INTO tickets (order_id, event_id, ticket_type_id, holder_email, holder_name, price_cents)
        SELECT l.order_id, %s, l.ticket_type_id, u.email, u.name, l.price_cents
        FROM order_lines l CROSS JOIN users u CROSS JOIN LATERAL generate_series(1, l.quantity)
        WHERE l.order_id = %s AND u.id = %s
    ''', (event['id'], order['id'], order['user_id']))


def issue_tickets(conn, event, order):
    # These writes share one transaction. None needs a result from the preceding write.
    with conn.pipeline():
        insert_tickets(conn, event, order)
        if order['total_cents']:
            conn.execute("INSERT INTO ledger (org_id, order_id, type, amount_cents) VALUES (%s,%s,'payment',%s)",
                         (event['org_id'], order['id'], order['total_cents']))
        emit(conn, event['org_id'], event['id'], 'order.paid', {'order': order_json(order)})


def _insert_order(conn, event, user_id, items, *, allocate):
    amounts = [item['quantity'] for item in items]
    prices = [item['price_cents'] for item in items]
    type_ids = [item['ticket_type_id'] for item in items]
    total = sum(q * price for q, price in zip(amounts, prices))
    row = conn.execute('''
        WITH requested(type_id, quantity, price) AS (
            SELECT * FROM unnest(%s::text[], %s::int[], %s::int[])
        ), created AS (
            INSERT INTO orders(user_id,event_id,total_cents,status,expires_at)
            VALUES (%s,%s,%s,%s,CASE WHEN %s THEN clock_timestamp() + %s * interval '1 second' END)
            RETURNING *
        ), lines AS (
            INSERT INTO order_lines(order_id,ticket_type_id,quantity,price_cents)
            SELECT created.id, requested.* FROM created CROSS JOIN requested
        ), reserved AS (
            UPDATE ticket_types t SET allocated = t.allocated + r.quantity
            FROM requested r WHERE t.id = r.type_id AND %s
        )
        SELECT * FROM created
    ''', (type_ids, amounts, prices, user_id, event['id'], total, 'pending' if total else 'paid',
          bool(total), int(os.environ.get('ORDER_HOLD_SECONDS', '600')), allocate)).fetchone()
    row['items'] = items
    return row


def new_order(conn, event, user_id, items):
    """Reserve stock and fulfill free orders under the exclusive event lock."""
    row = _insert_order(conn, event, user_id, items, allocate=True)
    if not row['total_cents']:
        issue_tickets(conn, event, row)
    return order_json(row)


def stage_free_order(conn, event, user_id, items):
    """Prepare a free order; stock allocation and webhook enqueue must succeed before commit."""
    row = _insert_order(conn, event, user_id, items, allocate=False)
    if row['total_cents']:
        raise ValueError('Only free orders can stage tickets before stock allocation')
    insert_tickets(conn, event, row)
    return order_json(row)


def release_units(conn, event, released):
    for type_id, units in sorted(released.items()):
        tt = conn.execute('''UPDATE ticket_types SET allocated = allocated - %s
                             WHERE id = %s RETURNING price_cents''', (units, type_id)).fetchone()
        queued = conn.execute('''SELECT id, user_id FROM waitlist WHERE ticket_type_id = %s
                                 ORDER BY created_at, id LIMIT %s''', (type_id, units)).fetchall()
        for entry in queued:
            conn.execute('DELETE FROM waitlist WHERE id = %s', (entry['id'],))
            order = new_order(conn, event, entry['user_id'], [
                {'ticket_type_id': type_id, 'quantity': 1, 'price_cents': tt['price_cents']},
            ])
            emit(conn, event['org_id'], event['id'], 'waitlist.promoted', {'order': order})


def expire_event(conn, event):
    if isinstance(event, str):
        event = conn.execute('SELECT id,org_id FROM events WHERE id=%s', (event,)).fetchone()
    rows = conn.execute('''
        WITH expired AS (
            UPDATE orders SET status = 'expired'
            WHERE event_id = %s AND status = 'pending' AND expires_at <= statement_timestamp()
            RETURNING id
        )
        SELECT l.ticket_type_id, sum(l.quantity)::bigint AS units FROM expired
        JOIN order_lines l ON l.order_id = expired.id GROUP BY l.ticket_type_id
    ''', (event['id'],)).fetchall()
    release_units(conn, event, {r['ticket_type_id']: r['units'] for r in rows})


def sweep():
    with connection() as conn:
        event = conn.execute('''SELECT e.id,e.org_id FROM events e
                                JOIN LATERAL (SELECT 1 FROM orders o WHERE o.event_id=e.id
                                AND o.status='pending' AND o.expires_at <= now() LIMIT 1) due ON true
                                LIMIT 1 FOR UPDATE OF e SKIP LOCKED''').fetchone()
        if event:
            expire_event(conn, event)
        return bool(event)


def refund_tickets(conn, event, order, tickets):
    ids = sorted(t['id'] for t in tickets)
    amount = sum(t['price_cents'] for t in tickets)
    conn.execute("UPDATE tickets SET status='void' WHERE id = ANY(%s)", (ids,))
    active = conn.execute("SELECT 1 FROM tickets WHERE order_id=%s AND status <> 'void' LIMIT 1",
                          (order['id'],)).fetchone()
    order['status'] = 'partially_refunded' if active else 'refunded'
    conn.execute('UPDATE orders SET status=%s WHERE id=%s', (order['status'], order['id']))
    refund = conn.execute('''INSERT INTO refunds(order_id,amount_cents,ticket_ids)
                             VALUES (%s,%s,%s) RETURNING id,order_id,amount_cents,ticket_ids,created_at''',
                          (order['id'], amount, ids)).fetchone()
    refund['created_at'] = utc(refund['created_at'])
    conn.execute("INSERT INTO ledger(org_id,order_id,type,amount_cents) VALUES (%s,%s,'refund',%s)",
                 (event['org_id'], order['id'], amount))
    result = {'order': order_json(order), 'refund': refund}
    emit(conn, event['org_id'], event['id'], 'order.refunded', result)
    release_units(conn, event, Counter(t['ticket_type_id'] for t in tickets))
    return result


def _refund_messages(conn, refunds):
    # Fetch rows before executemany starts consuming messages on this connection.
    order_ids = [refund['order_id'] for refund in refunds]
    orders = {row['id']: row for row in conn.execute(ORDER_SELECT + ' WHERE o.id=ANY(%s)', (order_ids,))}
    return ({'order': order_json(orders[refund['order_id']]), 'refund': refund} for refund in refunds)


def cancel_event(conn, event):
    from .catalog import event_view

    conn.execute("UPDATE events SET status='cancelled' WHERE id=%s", (event['id'],))
    event = {**event, 'status': 'cancelled'}
    conn.execute('DELETE FROM waitlist WHERE event_id=%s', (event['id'],))
    conn.execute("""UPDATE orders SET status=CASE WHEN expires_at <= statement_timestamp()
                        THEN 'expired' ELSE 'cancelled' END WHERE event_id=%s AND status='pending'""", (event['id'],))
    recipients = cancellation_recipients(conn, event['org_id'], event['id'])
    refund_hooks = recipients['order.refunded']
    refunds = conn.execute("""
        WITH voided AS (
            UPDATE tickets SET status='void' WHERE event_id=%s AND status <> 'void'
            RETURNING id,order_id,price_cents
        ), totals AS (
            SELECT order_id, sum(price_cents)::bigint AS amount_cents, array_agg(id ORDER BY id) AS ticket_ids
            FROM voided WHERE order_id IS NOT NULL GROUP BY order_id
        ), closed AS (
            UPDATE orders o SET status='refunded' FROM totals t WHERE o.id=t.order_id
        ), refunded AS (
            INSERT INTO refunds(order_id,amount_cents,ticket_ids)
            SELECT order_id,amount_cents,ticket_ids FROM totals WHERE amount_cents>0 RETURNING *
        ), posted AS (
            INSERT INTO ledger(org_id,order_id,type,amount_cents)
            SELECT %s,order_id,'refund',amount_cents FROM refunded
        ) SELECT * FROM refunded WHERE %s ORDER BY created_at,id
    """, (event['id'], event['org_id'], bool(refund_hooks))).fetchall()
    if refunds:
        enqueue_notifications(conn, refund_hooks, 'order.refunded', _refund_messages(conn, refunds))
    conn.execute('UPDATE ticket_types SET allocated=0 WHERE event_id=%s', (event['id'],))
    if recipients['event.cancelled']:
        enqueue_notifications(conn, recipients['event.cancelled'], 'event.cancelled', [{'event': event_view(event)}])
    return event
