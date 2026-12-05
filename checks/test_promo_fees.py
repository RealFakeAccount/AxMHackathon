"""Exercise Addendum B pricing, promo redemption lifecycle and organizer scope via HTTP."""
import os
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier
from uuid import uuid4

from checks.client import Client


class PromoPricingCases(unittest.TestCase):
    def setUp(self):
        self.api = Client()
        self.owner = self.api.user()['token']
        self.buyer = self.api.user()['token']
        self.org = self.api.org(self.owner)['id']
        self.event = self.api.event(self.org, self.owner, tax_rate_bps=2500)['id']
        self.manage = f'/api/orgs/{self.org}/events/{self.event}'
        self.codes = self.manage + '/promo-codes'
        self.sales = f'/api/events/{self.event}/orders'

    def kind(self, price, fee=0, **options):
        return self.api.ticket_type(self.org, self.event, self.owner, price_cents=price,
                                    fee_cents=fee, quantity=30, **options)['id']

    def promo(self, code='Deal-25', **fields):
        return self.api.expect(201, 'POST', self.codes,
                               {'code': code, 'discount_type': 'percent', 'discount_value': 25, **fields},
                               self.owner)['promo_code']

    def order(self, lines, code=None, *, token=None, key=None):
        payload = {'items': [{'ticket_type_id': kind, 'quantity': qty} for kind, qty in lines]}
        if code is not None:
            payload['promo_code'] = code
        return self.api.call('POST', self.sales, payload, token or self.buyer, {'Idempotency-Key': key or uuid4().hex})

    def count(self, code='DEAL-25'):
        page = self.api.expect(200, 'GET', self.codes, token=self.owner)
        return next(p['redemptions'] for p in page['items'] if p['code'] == code)

    def ledger(self):
        return self.api.expect(200, 'GET', f'/api/orgs/{self.org}/ledger', token=self.owner)['summary']

    def test_pricing_snapshot_rounding_fee_refunds_and_cancellation(self):
        standard, free_with_fee = self.kind(11, 1), self.kind(0, 2)
        promo = self.promo(ticket_type_ids=[standard])
        self.assertEqual(promo['code'], 'DEAL-25')
        self.api.publish(self.org, self.event, self.owner)
        lines = [(standard, 2), (free_with_fee, 1)]
        key = uuid4().hex
        status, receipt = self.order(lines, 'dEaL-25', key=key)
        self.assertEqual(status, 201, receipt)
        order = receipt['order']
        fields = ('subtotal_cents', 'discount_cents', 'fees_cents', 'tax_cents', 'total_cents')
        # 11 minus floor(11/4) is 9. Both 10 x 25% and 2 x 25% land exactly on half cents.
        self.assertEqual(tuple(order[k] for k in fields), (22, 4, 4, 7, 29))
        self.assertEqual(order['status'], 'pending')
        self.assertEqual(self.order(lines, 'DEAL-25', key=key), (201, receipt))
        for other in (None, 'DIFFERENT'):
            self.assertEqual(self.order(lines, other, key=key)[1]['error']['code'], 'idempotency_conflict')
        self.api.expect(200, 'PATCH', f'{self.manage}/ticket-types/{standard}', {'fee_cents': 30, 'price_cents': 40}, self.owner)
        self.api.expect(200, 'PATCH', self.manage, {'tax_rate_bps': 0}, self.owner)
        self.api.expect(200, 'PATCH', self.codes + '/' + promo['id'], {'active': False}, self.owner)
        path = '/api/orders/' + order['id']
        paid = self.api.expect(200, 'POST', path + '/pay', {'card_number': '4242424242424242'}, self.buyer)
        self.assertEqual(tuple(paid['order'][k] for k in fields), (22, 4, 4, 7, 29))
        amounts = [(t['price_paid_cents'], t['fee_cents'], t['tax_cents']) for t in paid['tickets']]
        self.assertCountEqual(amounts, [(9, 1, 3), (9, 1, 3), (0, 2, 1)])
        self.assertEqual(self.ledger(), {'gross_cents': 29, 'refunded_cents': 0, 'net_cents': 29,
                                         'fees_cents': 4, 'tax_cents': 7})
        standard_ticket = next(t for t in paid['tickets'] if t['ticket_type_id'] == standard)
        refund = self.api.expect(201, 'POST', f"/api/orgs/{self.org}/orders/{order['id']}/refunds",
                                 {'ticket_ids': [standard_ticket['id']]}, self.owner, {'Idempotency-Key': uuid4().hex})
        self.assertEqual(refund['refund']['amount_cents'], 12)
        self.assertEqual(self.ledger(), {'gross_cents': 29, 'refunded_cents': 12, 'net_cents': 17,
                                        'fees_cents': 4, 'tax_cents': 4})
        self.assertEqual(self.count(), 1)
        self.api.expect(200, 'POST', self.manage + '/cancel', token=self.owner)
        cancelled = self.api.expect(200, 'GET', path, token=self.buyer)
        self.assertCountEqual([t['refunded_cents'] for t in cancelled['tickets']], [13, 13, 3])
        self.assertEqual(self.ledger(), {'gross_cents': 29, 'refunded_cents': 29, 'net_cents': 0,
                                        'fees_cents': 0, 'tax_cents': 0})
        self.assertEqual(self.count(), 1)

    def test_promo_capacity_and_user_limit_under_concurrency(self):
        kind = self.kind(5)
        promo = self.promo(max_redemptions=2, discount_type='amount', discount_value=1)
        self.api.publish(self.org, self.event, self.owner)
        lines = [(kind, 2)]
        buyers = [self.api.user()['token'] for _ in range(4)]
        start = Barrier(len(buyers))

        def buy(token):
            start.wait(timeout=10)
            return token, self.order(lines, 'deal-25', token=token)

        with ThreadPoolExecutor(max_workers=len(buyers)) as pool:
            outcomes = list(pool.map(buy, buyers))
        winners = [(token, body['order']) for token, (s, body) in outcomes if s == 201]
        self.assertEqual(len(winners), 2, outcomes)
        self.assertEqual([body['error']['code'] for _, (s, body) in outcomes if s != 201], ['promo_code_exhausted'] * 2)
        self.assertEqual(self.count(), 2)
        for malformed in ({'active': 1}, {'ends_at': 'tomorrow'}):
            invalid = self.api.expect(400, 'PATCH', self.codes + '/' + promo['id'],
                                      {'max_redemptions': 1, **malformed}, self.owner)
            self.assertEqual(invalid['error']['code'], 'validation_error')
        result = self.api.expect(409, 'PATCH', self.codes + '/' + promo['id'], {'max_redemptions': 1}, self.owner)
        self.assertEqual(result['error']['code'], 'max_redemptions_below_used')
        token, hold = winners[0]
        self.api.expect(200, 'POST', '/api/orders/' + hold['id'] + '/cancel', token=token)
        self.assertEqual(self.count(), 1)
        # Leave room for both simultaneous requests; only user uniqueness can reject one.
        self.api.expect(200, 'PATCH', self.codes + '/' + promo['id'], {'max_redemptions': None}, self.owner)
        start = Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            raced = list(pool.map(buy, [token, token]))
        self.assertCountEqual([s for _, (s, _) in raced], [201, 409])
        error = next(body['error']['code'] for _, (s, body) in raced if s == 409)
        self.assertEqual(error, 'promo_code_already_used')
        self.assertEqual(self.count(), 2)

    def test_uniform_checkout_errors_input_validation_and_free_discount(self):
        kind, other = self.kind(15), self.kind(40)
        other_event = self.api.event(self.org, self.owner)['id']
        hidden_type = self.api.ticket_type(self.org, other_event, self.owner)['id']
        data = {'code': 'DEAL-25', 'discount_type': 'percent', 'discount_value': 25}
        for fields in ({'ticket_type_ids': [hidden_type]}, {'code': 'ÖOPS'}, {'discount_value': True},
                       {'discount_value': 101}, {'max_redemptions': 0}, {'active': 1},
                       {'starts_at': '2030-01-01T00:00Z', 'ends_at': '2030-01-01T00:00Z'}):
            self.api.expect(400, 'POST', self.codes, {**data, **fields}, self.owner)
        self.promo(ticket_type_ids=[kind], discount_type='amount', discount_value=10**35)
        self.assertEqual(self.api.expect(409, 'POST', self.codes, data, self.owner)['error']['code'], 'promo_code_taken')
        self.promo('PAST', ends_at='2000-01-01T00:00Z')
        self.promo('OFFLINE', active=False)
        self.promo('FUTURE', starts_at='2099-01-01T00:00Z')
        self.api.publish(self.org, self.event, self.owner)
        errors = [self.order([(other, 1)], code) for code in ('DEAL-25', 'FUTURE', 'PAST', 'MISSING', 'OFFLINE')]
        self.assertTrue(all(result == errors[0] for result in errors))
        self.assertEqual((errors[0][0], errors[0][1]['error']['code']), (400, 'invalid_promo_code'))
        status, free = self.order([(kind, 1)], 'DEAL-25')
        self.assertEqual(status, 201, free)
        self.assertEqual(free['order']['status'], 'paid')
        self.assertEqual(free['tickets'][0]['price_paid_cents'], 0)
        self.assertEqual(self.count(), 1)
        self.api.expect(201, 'POST', f"/api/orgs/{self.org}/orders/{free['order']['id']}/refunds",
                        {'ticket_ids': [free['tickets'][0]['id']]}, self.owner, {'Idempotency-Key': uuid4().hex})
        self.assertEqual(self.order([(kind, 1)], 'DEAL-25')[1]['error']['code'], 'promo_code_already_used')
        self.assertEqual(self.count(), 1)

    def test_scoped_management_and_nonrefundable_fee_on_fee_only_order(self):
        staff = self.api.user()
        root = '/api/orgs/' + self.org
        team = self.api.expect(201, 'POST', root + '/teams', {'name': 'Hall'}, self.owner)['team']['id']
        other = self.api.expect(201, 'POST', root + '/teams', {'name': 'Other'}, self.owner)['team']['id']
        self.api.expect(201, 'POST', root + '/members', {'email': staff['user']['email'], 'role': 'staff'}, self.owner)
        self.api.expect(201, 'POST', root + f'/teams/{team}/members',
                        {'user_id': staff['user']['id'], 'role': 'lead'}, self.owner)
        self.api.expect(200, 'PATCH', self.manage, {'team_id': other}, self.owner)
        promo = self.promo()
        patch_path = self.codes + '/' + promo['id']
        for method, path, data in [('GET', self.codes, None), ('POST', self.codes, {}), ('PATCH', patch_path, {})]:
            self.api.expect(404, method, path, data, staff['token'])
        self.api.expect(200, 'PATCH', self.manage, {'team_id': team}, self.owner)
        self.api.expect(200, 'PATCH', patch_path, {'active': True}, staff['token'])
        self.api.expect(400, 'PATCH', patch_path, {'discount_type': 'amount'}, staff['token'])
        kind = self.kind(0, 1)
        self.api.publish(self.org, self.event, self.owner)
        status, receipt = self.order([(kind, 1)])
        self.assertEqual(status, 201)
        order = receipt['order']
        self.assertEqual((order['total_cents'], order['status']), (1, 'pending'))
        paid = self.api.expect(200, 'POST', '/api/orders/' + order['id'] + '/pay',
                               {'card_number': '4242424242424242'}, self.buyer)
        refund = self.api.expect(201, 'POST', root + f"/orders/{order['id']}/refunds",
                                 {'ticket_ids': [paid['tickets'][0]['id']]}, staff['token'],
                                 {'Idempotency-Key': uuid4().hex})
        self.assertEqual(refund['refund']['amount_cents'], 0)
        self.assertEqual(self.api.expect(200, 'GET', root + '/ledger', token=staff['token'])['summary'],
                         {'gross_cents': 1, 'refunded_cents': 0, 'net_cents': 1, 'fees_cents': 1, 'tax_cents': 0})

    def test_waitlist_promotion_prices_current_catalog_without_redeeming(self):
        kind = self.api.ticket_type(self.org, self.event, self.owner, price_cents=10, fee_cents=1)['id']
        self.promo(discount_type='percent', discount_value=100, max_redemptions=1)
        self.api.publish(self.org, self.event, self.owner)
        status, original = self.order([(kind, 1)], 'DEAL-25')
        self.assertEqual(status, 201)
        self.assertEqual(original['order']['total_cents'], 1)
        waiting = self.api.user()['token']
        self.api.expect(201, 'POST', f'/api/events/{self.event}/ticket-types/{kind}/waitlist', token=waiting)
        self.api.expect(200, 'PATCH', f'{self.manage}/ticket-types/{kind}', {'price_cents': 20, 'fee_cents': 2}, self.owner)
        self.api.expect(200, 'POST', '/api/orders/' + original['order']['id'] + '/cancel', token=self.buyer)
        order = self.api.expect(200, 'GET', '/api/me/orders', token=waiting)['items'][0]
        self.assertEqual((order['discount_cents'], order['fees_cents'], order['tax_cents'], order['total_cents']),
                         (0, 2, 6, 28))
        self.assertEqual(self.count(), 0)

    if os.environ.get('GATEHOUSE_SHORT_HOLD_TEST') == '1':
        def test_expired_promo_hold_releases_capacity_and_buyer(self):
            kind = self.kind(10)
            self.promo(max_redemptions=1)
            self.api.publish(self.org, self.event, self.owner)
            status, hold = self.order([(kind, 1)], 'DEAL-25')
            self.assertEqual(status, 201)
            deadline = datetime.fromisoformat(hold['order']['expires_at'].replace('Z', '+00:00'))
            seconds = (deadline - datetime.now(timezone.utc)).total_seconds()
            self.assertLessEqual(seconds, 10)
            time.sleep(max(0, seconds) + .1)
            self.assertEqual(self.count(), 0)
            self.assertEqual(self.order([(kind, 1)], 'DEAL-25')[0], 201)
            self.assertEqual(self.count(), 1)
