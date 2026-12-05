"""Event-scoped pricing and organizer promo code management."""
import re

from flask import Blueprint

from .catalog import sales_time, staff_event
from .common import RESOURCE_ID, body, default_view, fail, page
from .db import db


bp = Blueprint('promos', __name__)
PROMO_PATH = '/orgs/<org_id>/events/<event_id>/promo-codes'
CODE = re.compile(r'[a-zA-Z0-9-]{4,32}')
CREATE_FIELDS = {'code', 'discount_type', 'discount_value', 'max_redemptions',
                 'ticket_type_ids', 'starts_at', 'ends_at', 'active'}
EDIT_FIELDS = {'max_redemptions', 'ends_at', 'active'}

# A refund still consumes the code. Logical expiry releases it even between sweeps.
LIVE = """(o.status IN ('paid','refunded','partially_refunded') OR
           (o.status='pending' AND o.expires_at>statement_timestamp()))"""
SELECT_PROMO = f"""SELECT p.*, (SELECT count(*) FROM orders o
                   WHERE o.promo_id=p.id AND {LIVE}) AS redemptions FROM promo_codes p"""


def checkout_code(value):
    if not isinstance(value, str) or not CODE.fullmatch(value):
        fail(400, 'invalid_promo_code')
    return value.upper()


def for_order(conn, event_id, user_id, code, type_ids):
    """Caller holds this event's exclusive lock through insertion of orders.promo_id."""
    if code is None:
        return None
    promo = conn.execute(f"""
        SELECT p.*, EXISTS (SELECT 1 FROM orders o WHERE o.promo_id=p.id AND o.user_id=%s AND {LIVE}) AS already_used,
               CASE WHEN p.max_redemptions IS NOT NULL THEN
                   (SELECT count(*) FROM orders o WHERE o.promo_id=p.id AND {LIVE}) END AS used
        FROM promo_codes p
        WHERE p.event_id=%s AND p.code=%s AND p.active
          AND (p.starts_at IS NULL OR p.starts_at<=statement_timestamp())
          AND (p.ends_at IS NULL OR p.ends_at>=statement_timestamp())
    """, (user_id, event_id, checkout_code(code))).fetchone()
    if not promo:
        fail(400, 'invalid_promo_code')
    promo['ticket_type_ids'] = frozenset(promo['ticket_type_ids'])
    if promo['ticket_type_ids'] and promo['ticket_type_ids'].isdisjoint(type_ids):
        fail(400, 'invalid_promo_code')
    if promo['already_used']:
        fail(409, 'promo_code_already_used')
    if promo['max_redemptions'] is not None and promo['used'] >= promo['max_redemptions']:
        fail(409, 'promo_code_exhausted')
    promo['discount_value'] = int(promo['discount_value'])
    return promo


def price_item(ticket_type, quantity, tax_rate_bps, promo=None):
    price = ticket_type['price_cents']
    fee = ticket_type['fee_cents']
    discount = 0
    if promo and (not promo['ticket_type_ids'] or ticket_type['id'] in promo['ticket_type_ids']):
        value = promo['discount_value']
        discount = (price * value // 100) if promo['discount_type'] == 'percent' else min(price, value)
    paid = price - discount
    tax = ((paid + fee) * tax_rate_bps + 5000) // 10000
    return {'ticket_type_id': ticket_type['id'], 'quantity': quantity, 'price_cents': price,
            'price_paid_cents': paid, 'fee_cents': fee, 'tax_cents': tax}


def _max_redemptions(value):
    if value is not None and (type(value) is not int or value < 1):
        fail(400)
    return value


def _active(value):
    if type(value) is not bool:
        fail(400)
    return value


def _end_time(value, start):
    end = sales_time(value)
    if end is not None and start is not None and end <= start:
        fail(400)
    return end


def _view(promo):
    view = default_view(promo)
    view['discount_value'] = int(promo['discount_value'])
    if promo['max_redemptions'] is not None:
        view['max_redemptions'] = int(promo['max_redemptions'])
    return view


@bp.post(PROMO_PATH)
def create(org_id, event_id):
    conn = db()
    staff_event(conn, org_id, event_id)
    data = body(CREATE_FIELDS, {'code', 'discount_type', 'discount_value'})
    if not isinstance(data['code'], str) or not CODE.fullmatch(data['code']):
        fail(400)
    kind, value = data['discount_type'], data['discount_value']
    if kind not in ('percent', 'amount') or type(value) is not int or value < 1 or (kind == 'percent' and value > 100):
        fail(400)
    maximum = _max_redemptions(data.get('max_redemptions'))
    active = _active(data.get('active', True))
    start = sales_time(data.get('starts_at'))
    end = _end_time(data.get('ends_at'), start)
    ids = data.get('ticket_type_ids', [])
    if not isinstance(ids, list) or any(not isinstance(i, str) or not RESOURCE_ID.fullmatch(i) for i in ids):
        fail(400)
    ids = list(dict.fromkeys(ids))
    staff_event(conn, org_id, event_id, lock=True)
    if ids and conn.execute('SELECT count(*) AS n FROM ticket_types WHERE event_id=%s AND id=ANY(%s)',
                            (event_id, ids)).fetchone()['n'] != len(ids):
        fail(400)
    promo = conn.execute("""
        INSERT INTO promo_codes(event_id,code,discount_type,discount_value,max_redemptions,ticket_type_ids,
                               starts_at,ends_at,active)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(event_id,code) DO NOTHING
        RETURNING *, 0 AS redemptions
    """, (event_id, data['code'].upper(), kind, value, maximum, ids, start, end, active)).fetchone()
    if not promo:
        fail(409, 'promo_code_taken')
    return {'promo_code': _view(promo)}, 201


@bp.get(PROMO_PATH)
def listing(org_id, event_id):
    conn = db()
    conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
    staff_event(conn, org_id, event_id)
    return page(conn, SELECT_PROMO + ' WHERE p.event_id=%s', (event_id,), serialize=_view)


@bp.patch(PROMO_PATH + '/<promo_id>')
def patch(org_id, event_id, promo_id):
    conn = db()
    staff_event(conn, org_id, event_id)
    if not conn.execute('SELECT 1 FROM promo_codes WHERE id=%s AND event_id=%s', (promo_id, event_id)).fetchone():
        fail(404)
    data = body(EDIT_FIELDS)
    staff_event(conn, org_id, event_id, lock=True)
    promo = conn.execute(SELECT_PROMO + ' WHERE p.id=%s AND p.event_id=%s', (promo_id, event_id)).fetchone()
    maximum = _max_redemptions(data['max_redemptions']) if 'max_redemptions' in data else promo['max_redemptions']
    active = _active(data.get('active', promo['active']))
    end = _end_time(data.get('ends_at', promo['ends_at']), promo['starts_at'])
    if maximum is not None and maximum < promo['redemptions']:
        fail(409, 'max_redemptions_below_used')
    row = conn.execute('''UPDATE promo_codes SET max_redemptions=%s,ends_at=%s,active=%s
                          WHERE id=%s RETURNING *''', (maximum, end, active, promo_id)).fetchone()
    return {'promo_code': _view({**row, 'redemptions': promo['redemptions']})}
