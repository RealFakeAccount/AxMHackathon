"""Public HTTP contract for order, inventory, refund and waitlist operations."""
import hashlib
import json
import re
from itertools import chain

from flask import Blueprint, Response, request
from psycopg import Rollback
from psycopg.types.json import Jsonb

from . import inventory, promos, seats
from .common import MAX_PER_ORDER, auth, body, fail, no_body, owner, page
from .db import connection, db
from .team_access import access, access_for_write, scoped_event

bp = Blueprint('commerce', __name__)
MIN_BASKETS_FOR_PARALLEL_CHECKOUT = 8
# Bound ticket rows prepared before stock is secured. Larger valid baskets reserve first.
MAX_TICKETS_TO_STAGE = 100


def public_event(conn, event_id, *, lock=None):
    query = "SELECT id, org_id, status, starts_at, tax_rate_bps FROM events WHERE id=%s AND status='published'"
    clause = {None: '', 'shared': ' FOR SHARE', 'exclusive': ' FOR UPDATE'}[lock]
    event = conn.execute(query + clause, (event_id,)).fetchone()
    if not event:
        fail(404, 'not_found')
    return event


def require_refund_access(scope, team_id):
    if not scope.covers(team_id):
        fail(404)
    if scope.role != 'owner' and not scope.leads(team_id):
        fail(403)


def order_event(conn, user, order_id, *, buyer_only=False, org_id=None):
    event = conn.execute("""SELECT e.id, e.org_id, e.team_id, e.tax_rate_bps, o.user_id FROM orders o
                            JOIN events e ON e.id=o.event_id WHERE o.id=%s""", (order_id,)).fetchone()
    if not event or (org_id is not None and event['org_id'] != org_id):
        fail(404, 'not_found')
    if org_id is not None:
        require_refund_access(access(conn, org_id, user['id']), event['team_id'])
    elif user['id'] != event['user_id']:
        if not access(conn, event['org_id'], user['id']).covers(event['team_id']):
            fail(404)
        if buyer_only:
            fail(403, 'forbidden')
    return event


def locked_order(conn, event, order_id):
    conn.execute('SELECT id FROM events WHERE id=%s FOR UPDATE', (event['id'],))
    return inventory.read_order(conn, order_id)


def idempotency_key():
    key = request.headers.get('Idempotency-Key', '')
    if not re.fullmatch(r'[ -~]{1,255}', key):
        fail(400, message='Provide a printable Idempotency-Key of 1 to 255 characters.')
    return key


def prior_result(conn, user_id, operation, key, canonical):
    encoded = json.dumps(canonical, sort_keys=True, separators=(',', ':')).encode()
    fingerprint = hashlib.sha256(encoded).hexdigest()
    lock_name = json.dumps([user_id, operation, key], separators=(',', ':'))
    conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', (lock_name,))
    record = conn.execute('''SELECT fingerprint,response FROM idempotency
                             WHERE user_id=%s AND operation=%s AND key=%s''', (user_id, operation, key)).fetchone()
    return fingerprint, record


def remember(conn, user_id, operation, key, fingerprint, response):
    conn.execute('''INSERT INTO idempotency(user_id,operation,key,fingerprint,response)
                    VALUES (%s,%s,%s,%s,%s)''', (user_id, operation, key, fingerprint, Jsonb(response)))


def finish_order_receipt(conn, order):
    # Buffer the SQL result while rollback is possible. Conversion and serialization
    # use the client-side result after the event and idempotency locks are released.
    rows = inventory.issued_ticket_rows(conn, order['id']) if order['status'] == 'paid' else ()
    return commit_order_receipt(conn, order, rows)


def commit_order_receipt(conn, order, rows):
    conn.commit()
    return {'order': order, 'tickets': [inventory.ticket_json(row) for row in rows]}


def replay_order(conn, receipt):
    legacy = 'order_receipt_v1' in receipt
    order_id = receipt.get('order_receipt_v1') if legacy else receipt.get('order_receipt_v2')
    if order_id is None:
        # Older rows retain the original body, including its exact ticket sequence.
        conn.commit()
        return receipt
    order = inventory.read_order(conn, order_id)
    # Only status and card_last4 can change on an order after creation.
    order['status'] = 'pending' if order['total_cents'] else 'paid'
    order['card_last4'] = None
    result = finish_order_receipt(conn, inventory.order_json(order))
    if legacy:
        # Pre-addendum compact receipts predate fees, transfers and seats.
        # Replay precisely the fields present when the buyer checked out.
        order_keys = ('id', 'user_id', 'event_id', 'items', 'total_cents', 'status',
                      'expires_at', 'card_last4', 'created_at')
        item_keys = ('ticket_type_id', 'quantity', 'price_cents')
        ticket_keys = ('id', 'order_id', 'event_id', 'ticket_type_id', 'holder_email',
                       'holder_name', 'price_cents', 'code', 'status', 'created_at', 'checked_in_at')
        result['order'] = {key: result['order'][key] for key in order_keys}
        result['order']['items'] = [{key: item[key] for key in item_keys} for item in result['order']['items']]
        result['tickets'] = [{key: ticket[key] for key in ticket_keys} for ticket in result['tickets']]
    return result


def normalize_items(lines):
    if not isinstance(lines, list) or not lines:
        fail(400, message='items must be a nonempty list.')
    units = {}
    selected = {}
    for line in lines:
        if not isinstance(line, dict) or set(line) not in ({'ticket_type_id', 'quantity'}, {'ticket_type_id', 'seats'}):
            fail(400)
        type_id = line['ticket_type_id']
        if not isinstance(type_id, str) or not type_id or '\x00' in type_id:
            fail(400)
        if 'seats' in line:
            if type_id in units and type_id not in selected:
                fail(400)
            labels = seats.canonical_labels(line['seats'])
            seen = selected.setdefault(type_id, set())
            if not seen.isdisjoint(labels):
                fail(400)
            seen.update(labels)
            quantity = len(labels)
        else:
            quantity = line['quantity']
            if type_id in selected or type(quantity) is not int or quantity < 1:
                fail(400)
        # All larger totals are invalid for every type. Keep the error marker small
        # for fingerprinting while preserving the later type and limit checks.
        units[type_id] = min(units.get(type_id, 0) + quantity, MAX_PER_ORDER + 1)
    return dict(sorted(units.items())), {key: sorted(labels) for key, labels in selected.items()}


def now(conn):
    return conn.execute('SELECT clock_timestamp() AS instant').fetchone()['instant']


def order_types(conn, event_id, units):
    return conn.execute('''SELECT *, statement_timestamp() AS sale_time FROM ticket_types
                           WHERE event_id=%s AND id=ANY(%s) ORDER BY id''', (event_id, list(units))).fetchall()


def plentiful_free_stock(types, units):
    return len(types) == len(units) and all(
        not t['seated'] and t['price_cents'] == 0 and t['fee_cents'] == 0
        and t['quantity'] - t['allocated'] >= MIN_BASKETS_FOR_PARALLEL_CHECKOUT * units[t['id']]
        for t in types
    )


def checkout_inventory(conn, event_id, units, *, allow_staging):
    if allow_staging and plentiful_free_stock(order_types(conn, event_id, units), units):
        with conn.transaction() as attempt:
            event = public_event(conn, event_id, lock='shared')
            # A catalog edit or a new hold may have committed while this checkout waited.
            types = order_types(conn, event_id, units)
            if plentiful_free_stock(types, units) and not conn.execute("""
                SELECT 1 FROM orders WHERE event_id=%s AND status='pending' LIMIT 1
            """, (event_id,)).fetchone():
                return event, types, True
            # Roll back this savepoint to release the shared lock before taking an exclusive one.
            raise Rollback(attempt)
    event = public_event(conn, event_id, lock='exclusive')
    inventory.expire_event(conn, event)
    return event, order_types(conn, event_id, units), False


def require_sale_open(event, types, instant):
    if instant >= event['starts_at'] or any(
        (t['sales_start'] and instant < t['sales_start']) or (t['sales_end'] and instant >= t['sales_end'])
        for t in types
    ):
        fail(409, 'sales_closed')


def allocate_staged_order(conn, event, types, units):
    # Overlapping baskets lock types in a common order. Ticket foreign keys
    # already hold KEY SHARE, which is compatible with NO KEY UPDATE.
    conn.execute('''SELECT id FROM ticket_types WHERE event_id=%s AND id=ANY(%s)
                    ORDER BY id FOR NO KEY UPDATE''', (event['id'], list(units))).fetchall()
    require_sale_open(event, types, now(conn))
    changed = conn.execute('''
        UPDATE ticket_types t SET allocated=t.allocated+r.quantity
        FROM unnest(%s::text[], %s::int[]) AS r(id, quantity)
        WHERE t.event_id=%s AND t.id=r.id AND t.quantity-t.allocated>=r.quantity
    ''', (list(units), list(units.values()), event['id'])).rowcount
    if changed != len(units):
        fail(409, 'sold_out')


@bp.post('/events/<event_id>/orders')
def create_order(event_id):
    conn = db()
    auth(conn)
    public_event(conn, event_id)
    data = body({'items', 'promo_code'}, {'items'})
    key = idempotency_key()
    units, seat_keys = normalize_items(data['items'])
    code = promos.checkout_code(data['promo_code']) if 'promo_code' in data else None
    # Preserve fingerprints for existing quantity-only orders across upgrades.
    canonical = [event_id, units]
    if seat_keys or code is not None:
        canonical.append({'seats': seat_keys, 'promo_code': code})
    user = auth(conn, lock_session=True)
    fingerprint, previous = prior_result(conn, user['id'], 'order', key, canonical)
    if previous and previous['fingerprint'] == fingerprint:
        # The key may have waited on another request. Recheck event visibility
        # before serving the committed receipt; receipt reads need no inventory lock.
        public_event(conn, event_id)
        return replay_order(conn, previous['response']), 201
    allow_staging = previous is None and not seat_keys and code is None and sum(units.values()) <= MAX_TICKETS_TO_STAGE
    event, types, stage_free = checkout_inventory(conn, event_id, units, allow_staging=allow_staging)
    if len(types) != len(units):
        fail(400, message='One or more ticket types do not belong to this event.')
    labels, unavailable = seats.resolve(conn, types, seat_keys)
    # The organizer confirmed that a buyer may hold multiple orders up to the available stock.
    if any(units[t['id']] > t['max_per_order'] for t in types):
        fail(400, 'max_per_order_exceeded')
    if previous:
        fail(409, 'idempotency_conflict')
    promo = promos.for_order(conn, event_id, user['id'], code, list(units)) if code is not None else None
    require_sale_open(event, types, types[0]['sale_time'])
    if unavailable:
        fail(409, 'seat_unavailable')
    if any(units[t['id']] > t['quantity'] - t['allocated'] for t in types):
        fail(409, 'sold_out')
    items = [promos.price_item(t, units[t['id']], event['tax_rate_bps'], promo) for t in types]
    for item in items:
        if item['ticket_type_id'] in labels:
            item['seats'] = labels[item['ticket_type_id']]
    if stage_free:
        order = inventory.stage_free_order(conn, event, user['id'], items)
    elif promo:
        order = inventory.new_order(conn, event, user['id'], items, promo_id=promo['id'])
    else:
        order = inventory.new_order(conn, event, user['id'], items)
    remember(conn, user['id'], 'order', key, fingerprint, {'order_receipt_v2': order['id']})
    if stage_free:
        rows = inventory.issued_ticket_rows(conn, order['id'])
        allocate_staged_order(conn, event, types, units)
        inventory.emit(conn, event['org_id'], event['id'], 'order.paid', {'order': order})
        return commit_order_receipt(conn, order, rows), 201
    return finish_order_receipt(conn, order), 201


@bp.post('/orders/<order_id>/pay')
def pay(order_id):
    conn = db()
    user = auth(conn)
    event = order_event(conn, user, order_id, buyer_only=True)
    card = body({'card_number'}, {'card_number'})['card_number']
    if card not in ('4242424242424242', '4000000000000002'):
        fail(400, 'invalid_card')
    auth(conn, lock_session=True)
    # Payment consumes a hold already counted in inventory. Different orders may
    # settle together; the shared event lock still excludes refunds, expiry and cancellation.
    # Take the order lock before testing its deadline, including time spent waiting
    # for another payment. All mutating paths acquire the event lock first.
    with conn.pipeline():
        conn.execute('SELECT id FROM events WHERE id=%s FOR SHARE', (event['id'],))
        conn.execute('SELECT id FROM orders WHERE id=%s FOR UPDATE', (order_id,))
    if card == '4000000000000002':
        pending = conn.execute("""SELECT id FROM orders WHERE id=%s AND status='pending'
                                  AND expires_at>clock_timestamp()""", (order_id,)).fetchone()
        if not pending:
            fail(409, 'invalid_order_state')
        fail(402, 'payment_declined')
    updated = conn.execute("""UPDATE orders SET status='paid',card_last4=%s WHERE id=%s
                              AND status='pending' AND expires_at>clock_timestamp() RETURNING id""",
                           (card[-4:], order_id)).fetchone()
    if not updated:
        fail(409, 'invalid_order_state')
    order = inventory.read_order(conn, order_id)
    inventory.issue_tickets(conn, event, order)
    return finish_order_receipt(conn, inventory.order_json(order))


@bp.post('/orders/<order_id>/cancel')
def cancel_order(order_id):
    conn = db()
    user = auth(conn)
    event = order_event(conn, user, order_id, buyer_only=True)
    no_body()
    auth(conn, lock_session=True)
    order = locked_order(conn, event, order_id)
    updated = conn.execute("""UPDATE orders SET status='cancelled' WHERE id=%s AND status='pending'
                              AND expires_at>clock_timestamp() RETURNING id""", (order_id,)).fetchone()
    if not updated:
        fail(409, 'invalid_order_state')
    order['status'] = 'cancelled'
    seats.release_order(conn, order_id)
    inventory.release_units(conn, event, {i['ticket_type_id']: i['quantity'] for i in order['items']})
    return {'order': inventory.order_json(order)}


@bp.get('/orders/<order_id>')
def get_order(order_id):
    conn = db()
    conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
    user = auth(conn)
    event = order_event(conn, user, order_id)
    order = inventory.read_order(conn, order_id)
    tickets = conn.execute('''SELECT *, lower(holder_email)=lower(%s) AS held FROM tickets
                              WHERE order_id=%s ORDER BY created_at,id''', (user['email'], order_id))
    # Other readers have passed the event-scoped staff check. Buyers receive
    # every ticket and the live code for those they still hold.
    staff_view = event['user_id'] != user['id']
    return {'order': inventory.order_json(order),
            'tickets': [inventory.ticket_json(t, show_code=staff_view or t['held']) for t in tickets]}


def _buyer_order_page():
    with connection() as conn:
        conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        user = auth(conn)
        listing = page(conn, 'SELECT id,created_at FROM orders WHERE user_id=%s', (user['id'],),
                       serialize=lambda row: row['id'])
        yield '{"items":['
        for index, order_id in enumerate(listing['items']):
            if index:
                yield ','
            order = inventory.order_json(inventory.read_order(conn, order_id))
            # Append the ticket array to this order's JSON object. Each order's
            # line items are serialized before fetching its first ticket batch.
            yield json.dumps(order, separators=(',', ':'))[:-1] + ',"tickets":['
            with conn.cursor(name='buyer_order_tickets') as cur:
                cur.execute('''SELECT *, lower(holder_email)=lower(%s) AS held FROM tickets
                               WHERE order_id=%s ORDER BY created_at,id''', (user['email'], order_id))
                separator = ''
                while rows := cur.fetchmany(64):
                    tickets = (json.dumps(inventory.ticket_json(row, show_code=row['held']),
                                          separators=(',', ':')) for row in rows)
                    yield separator + ','.join(tickets)
                    separator = ','
            yield ']}'
        yield '],"next_cursor":' + json.dumps(listing['next_cursor']) + '}'


@bp.get('/me/orders')
def my_orders():
    stream = _buyer_order_page()
    # Authenticate and validate pagination before sending headers. Closing the
    # response also closes the cursor and returns this snapshot's connection.
    header = next(stream)
    response = Response(chain((header,), stream), mimetype='application/json')
    response.call_on_close(stream.close)
    return response


@bp.get('/me/tickets')
def my_tickets():
    conn = db()
    user = auth(conn)
    return page(conn, 'SELECT * FROM tickets WHERE lower(holder_email)=lower(%s)', (user['email'],),
                serialize=inventory.ticket_json)


@bp.get('/orgs/<org_id>/orders')
def org_orders(org_id):
    conn = db()
    conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
    user = auth(conn)
    scope = access(conn, org_id, user['id'])
    query = inventory.ORDER_SELECT + ' JOIN events e ON e.id=o.event_id WHERE e.org_id=%s'
    params = [org_id]
    if scope.covered is not None:
        query += ' AND (e.team_id IS NULL OR e.team_id=ANY(%s))'
        params.append(list(scope.covered))
    return page(conn, query, params, serialize=inventory.order_json)


@bp.post('/orgs/<org_id>/orders/<order_id>/refunds')
def refund(org_id, order_id):
    conn = db()
    user = auth(conn)
    event = order_event(conn, user, order_id, org_id=org_id)
    ids = body({'ticket_ids'}, {'ticket_ids'})['ticket_ids']
    key = idempotency_key()
    if not isinstance(ids, list) or not ids or any(not isinstance(i, str) or not i or '\x00' in i for i in ids):
        fail(400)
    if len(set(ids)) != len(ids):
        fail(400, message='A ticket can only be listed once per refund.')
    ids = sorted(ids)
    scope = access_for_write(conn, org_id)
    event = scoped_event(conn, scope, org_id, event['id'], lock=True)
    require_refund_access(scope, event['team_id'])
    order = inventory.read_order(conn, order_id)
    tickets = conn.execute('SELECT * FROM tickets WHERE order_id=%s AND id=ANY(%s)', (order_id, ids)).fetchall()
    if len(tickets) != len(ids):
        fail(400, message='One or more tickets do not belong to this order.')
    fingerprint, previous = prior_result(conn, scope.user_id, 'refund', key, [order_id, ids])
    if previous:
        if previous['fingerprint'] != fingerprint:
            fail(409, 'idempotency_conflict')
        return previous['response'], 201
    if order['status'] not in ('paid', 'partially_refunded'):
        fail(409, 'invalid_order_state')
    if any(t['status'] == 'void' for t in tickets):
        fail(409, 'already_refunded')
    if any(t['status'] == 'checked_in' for t in tickets):
        fail(409, 'ticket_checked_in')
    result = inventory.refund_tickets(conn, event, order, tickets)
    remember(conn, scope.user_id, 'refund', key, fingerprint, result)
    return result, 201


@bp.get('/orgs/<org_id>/ledger')
def ledger(org_id):
    conn = db()
    conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
    user = auth(conn)
    scope = access(conn, org_id, user['id'])
    source = ' FROM ledger l'
    params = [org_id]
    if scope.role == 'owner':
        source += ' WHERE l.org_id=%s'
    else:
        if not scope.led:
            fail(403)
        source += ''' JOIN orders o ON o.id=l.order_id JOIN events e ON e.id=o.event_id
                      WHERE l.org_id=%s AND e.team_id=ANY(%s)'''
        params.append(list(scope.led))
    result = page(conn, 'SELECT l.id,l.org_id,l.order_id,l.type,l.amount_cents,l.created_at' + source, params)
    sums = conn.execute('''SELECT coalesce(sum(l.amount_cents) FILTER (WHERE l.type='payment'),0)::bigint AS gross_cents,
                                  coalesce(sum(l.amount_cents) FILTER (WHERE l.type='refund'),0)::bigint AS refunded_cents,
                                  coalesce(sum(CASE WHEN l.type='payment' THEN l.fees_cents ELSE -l.fees_cents END),0)::bigint AS fees_cents,
                                  coalesce(sum(CASE WHEN l.type='payment' THEN l.tax_cents ELSE -l.tax_cents END),0)::bigint AS tax_cents
                          ''' + source, params).fetchone()
    sums['net_cents'] = sums['gross_cents'] - sums['refunded_cents']
    result['summary'] = sums
    return result


@bp.post('/orgs/<org_id>/events/<event_id>/cancel')
def cancel_event(org_id, event_id):
    from .catalog import event_view

    conn = db()
    user = auth(conn)
    scope = access(conn, org_id, user['id'])
    scoped_event(conn, scope, org_id, event_id)
    owner(scope.role)
    no_body()
    scope = access_for_write(conn, org_id)
    event = scoped_event(conn, scope, org_id, event_id, lock=True)
    owner(scope.role)
    if event['status'] == 'cancelled':
        fail(409, 'event_cancelled')
    return {'event': event_view(inventory.cancel_event(conn, event))}


def waitlist_position(conn, type_id, user_id):
    row = conn.execute('''SELECT position FROM (SELECT user_id,row_number() OVER (ORDER BY created_at,id) AS position
                           FROM waitlist WHERE ticket_type_id=%s) ranked WHERE user_id=%s''', (type_id,user_id)).fetchone()
    return row['position'] if row else None


@bp.route('/events/<event_id>/ticket-types/<type_id>/waitlist', methods=['POST', 'DELETE'])
@bp.get('/events/<event_id>/ticket-types/<type_id>/waitlist/me')
def waitlist(event_id, type_id):
    conn = db()
    user = auth(conn)
    exists = conn.execute("""SELECT 1 FROM ticket_types t JOIN events e ON t.event_id=e.id
                             WHERE e.id=%s AND t.id=%s AND e.status='published'""", (event_id, type_id)).fetchone()
    if not exists:
        fail(404, 'not_found')
    no_body()
    if request.method in ('POST', 'DELETE'):
        auth(conn, lock_session=True)
    event = public_event(conn, event_id, lock='exclusive')
    # Even a position read refreshes due holds. Expiry and FIFO promotion use
    # event deadlines, exactly as in the worker, independently of this session.
    inventory.expire_event(conn, event)
    tt = conn.execute('SELECT * FROM ticket_types WHERE id=%s AND event_id=%s', (type_id, event_id)).fetchone()
    if request.method in ('GET', 'HEAD', 'DELETE'):
        position = waitlist_position(conn, type_id, user['id'])
        if position is None:
            fail(404, 'not_found')
        if request.method == 'DELETE':
            conn.execute('DELETE FROM waitlist WHERE ticket_type_id=%s AND user_id=%s', (type_id, user['id']))
            return '', 204
        return {'position': position}
    if now(conn) >= event['starts_at']:
        fail(409, 'sales_closed')
    if tt['quantity'] != tt['allocated']:
        fail(409, 'not_sold_out')
    if waitlist_position(conn, type_id, user['id']) is not None:
        fail(409, 'already_on_waitlist')
    conn.execute('INSERT INTO waitlist(event_id,ticket_type_id,user_id) VALUES (%s,%s,%s)', (event_id,type_id,user['id']))
    return {'position': waitlist_position(conn, type_id, user['id'])}, 201
