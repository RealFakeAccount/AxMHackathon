"""Exercise the public order lifecycle using isolated organizations and real HTTP requests."""
import json
import os
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier
from urllib.request import Request, urlopen
from uuid import uuid4

from checks.client import Client


class CommerceCases(unittest.TestCase):
    def setUp(self):
        self.client = Client()
        self.owner = self.client.user()['token']
        self.buyer = self.client.user()['token']
        self.org = self.client.org(self.owner)['id']
        self.event = self.client.event(self.org, self.owner)['id']
        self.manage = f'/api/orgs/{self.org}/events/{self.event}'

    def ticket_type(self, price, quantity, name):
        return self.client.ticket_type(self.org, self.event, self.owner, name=name,
                                       quantity=quantity, price_cents=price)['id']

    def send(self, method, path, expected, token=None, data=None, key=None):
        headers = {'Idempotency-Key': key} if key else None
        status, result = self.client.call(method, path, body=data, token=token, headers=headers)
        self.assertEqual(status, expected, (method, path, result))
        return result

    def order(self, items, expected=201, *, token=None, key=None):
        lines = [{'ticket_type_id': type_id, 'quantity': quantity} for type_id, quantity in items]
        return self.send('POST', f'/api/events/{self.event}/orders', expected, token or self.buyer,
                         {'items': lines}, key or uuid4().hex)

    def pay(self, order, token=None):
        return self.send('POST', f"/api/orders/{order['id']}/pay", 200, token or self.buyer,
                         {'card_number': '4242424242424242'})

    def refund(self, order, tickets, expected=201, key=None):
        return self.send('POST', f"/api/orgs/{self.org}/orders/{order['id']}/refunds", expected,
                         self.owner, {'ticket_ids': [ticket['id'] for ticket in tickets]}, key or uuid4().hex)

    def wait_url(self, ticket_type):
        return f'/api/events/{self.event}/ticket-types/{ticket_type}/waitlist'

    def read_my_orders(self, token):
        return self.send('GET', '/api/me/orders', 200, token)['items']

    def test_one_buyer_can_hold_two_orders_of_ten(self):
        adult = self.client.ticket_type(self.org, self.event, self.owner, name='Adult',
                                        price_cents=100, quantity=20, max_per_order=10)['id']
        self.client.publish(self.org, self.event, self.owner)
        first_key, second_key = uuid4().hex, uuid4().hex
        first = self.order([(adult, 10)], key=first_key)
        second = self.order([(adult, 10)], key=second_key)
        self.assertNotEqual(first['order']['id'], second['order']['id'])
        self.assertEqual(self.order([(adult, 10)], key=first_key), first)
        self.assertEqual(self.order([(adult, 1)], expected=409)['error']['code'], 'sold_out')

        orders = self.read_my_orders(self.buyer)
        self.assertCountEqual([o['id'] for o in orders], [first['order']['id'], second['order']['id']])
        for order in orders:
            self.assertEqual(order['status'], 'pending')
            self.assertEqual([(i['ticket_type_id'], i['quantity']) for i in order['items']], [(adult, 10)])
        detail = self.send('GET', f'/api/events/{self.event}', 200)
        self.assertEqual(detail['ticket_types'][0]['remaining'], 0)

    def test_order_replay_line_normalization_and_rollback(self):
        first = self.ticket_type(150, 3, 'First')
        second = self.ticket_type(225, 1, 'Second')
        self.client.publish(self.org, self.event, self.owner)
        key = uuid4().hex
        failed = self.order([(first, 1), (second, 2)], 409, key=key)
        self.assertEqual(failed['error']['code'], 'sold_out')
        self.assertEqual(self.read_my_orders(self.buyer), [])
        remaining = self.send('GET', f'/api/events/{self.event}', 200)['ticket_types']
        self.assertEqual({t['id']: t['remaining'] for t in remaining}, {first: 3, second: 1})
        forms = [[(first, 1), (second, 1), (first, 1)], [(second, 1), (first, 2)]]
        start = Barrier(2)

        def buy(lines):
            start.wait(timeout=5)
            return self.order(lines, key=key)

        with ThreadPoolExecutor(max_workers=2) as executor:
            original, simultaneous = executor.map(buy, forms)
        self.assertEqual(original, simultaneous)
        self.assertEqual(original['order']['total_cents'], 525)
        self.assertEqual(len(self.read_my_orders(self.buyer)), 1)
        self.pay(original['order'])
        self.assertEqual(self.order(forms[1], key=key), original)
        self.assertEqual(self.order([(first, 1)], 409, key=key)['error']['code'], 'idempotency_conflict')
        self.assertEqual(self.order([('unknown-type', 1)], 400, key=key)['error']['code'], 'validation_error')
        self.assertEqual(self.order([(first, 1)], token=self.owner, key=key)['order']['total_cents'], 150)

    def test_free_order_replays_original_bytes_after_check_in_and_refund(self):
        adult = self.ticket_type(0, 20, 'Adult')
        youth = self.ticket_type(0, 20, 'Youth')
        self.client.publish(self.org, self.event, self.owner)
        key = uuid4().hex
        error = self.order([(adult, 6), (adult, 5)], 400, key=key)
        self.assertEqual(error['error']['code'], 'max_per_order_exceeded')

        def receipt(lines):
            payload = {'items': [{'ticket_type_id': typ, 'quantity': qty} for typ, qty in lines]}
            req = Request(f'{self.client.base}/api/events/{self.event}/orders', method='POST',
                          data=json.dumps(payload).encode(), headers={
                              'Authorization': 'Bearer ' + self.buyer, 'Content-Type': 'application/json',
                              'Idempotency-Key': key,
                          })
            with urlopen(req, timeout=12) as response:
                self.assertEqual(response.status, 201)
                return response.read()

        original = receipt([(youth, 10), (adult, 10)])
        order = json.loads(original)
        self.assertCountEqual([t['ticket_type_id'] for t in order['tickets']], [adult] * 10 + [youth] * 10)
        scanned, refunded = order['tickets'][:2]
        self.send('POST', self.manage + '/check-in', 200, self.owner, {'code': scanned['code']})
        self.refund(order['order'], [refunded])
        self.send('PATCH', f'{self.manage}/ticket-types/{adult}', 200, self.owner,
                  {'price_cents': 100, 'max_per_order': 1})
        current = self.send('GET', '/api/orders/' + order['order']['id'], 200, self.buyer)
        self.assertEqual(current['order']['status'], 'partially_refunded')
        states = {t['id']: t['status'] for t in current['tickets']}
        self.assertEqual((states[scanned['id']], states[refunded['id']]), ('checked_in', 'void'))
        self.assertEqual(receipt([(adult, 4), (youth, 10), (adult, 6)]), original)
        self.send('POST', self.manage + '/cancel', 200, self.owner)
        self.assertEqual(self.order([(adult, 10), (youth, 10)], 404, key=key)['error']['code'], 'not_found')

    def test_refund_is_atomic_and_event_cancellation_balances_ledger(self):
        vip = self.ticket_type(750, 2, 'VIP')
        standard = self.ticket_type(200, 2, 'Standard')
        self.client.publish(self.org, self.event, self.owner)
        order = self.order([(vip, 2), (standard, 1)])['order']
        self.send('PATCH', f'{self.manage}/ticket-types/{vip}', 200, self.owner, {'price_cents': 900})
        tickets = self.pay(order)['tickets']
        first, second = [t for t in tickets if t['ticket_type_id'] == vip]
        third = next(t for t in tickets if t['ticket_type_id'] == standard)
        self.send('POST', self.manage + '/check-in', 200, self.owner, {'code': first['code']})
        error = self.refund(order, [third, first], 409)['error']
        self.assertEqual(error['code'], 'ticket_checked_in')
        self.assertEqual(self.send('GET', f"/api/orders/{order['id']}", 200, self.buyer)['order']['status'], 'paid')
        key = uuid4().hex
        partial = self.refund(order, [second], key=key)
        self.assertEqual(partial['refund']['amount_cents'], 750)
        self.assertEqual(partial['order']['status'], 'partially_refunded')
        self.assertEqual(self.refund(order, [second], key=key), partial)
        self.assertEqual(self.refund(order, [second], 409)['error']['code'], 'already_refunded')
        held = self.order([(standard, 1)])['order']
        waiting = self.client.user()['token']
        self.assertEqual(self.send('POST', self.wait_url(standard), 201, waiting)['position'], 1)
        self.send('POST', self.manage + '/cancel', 200, self.owner)
        after = self.send('GET', f"/api/orders/{order['id']}", 200, self.buyer)
        self.assertEqual(after['order']['status'], 'refunded')
        self.assertEqual([t['status'] for t in after['tickets']], ['void'] * 3)
        self.assertEqual(self.send('GET', f"/api/orders/{held['id']}", 200, self.buyer)['order']['status'], 'cancelled')
        self.assertEqual(self.read_my_orders(waiting), [])
        path = f'/api/orgs/{self.org}/ledger?limit=1'
        page = self.send('GET', path, 200, self.owner)
        entries = []
        while True:
            self.assertEqual(page['summary'], {'fees_cents': 0, 'tax_cents': 0, 'gross_cents': 1700, 'refunded_cents': 1700, 'net_cents': 0})
            entries.extend((item['type'], item['amount_cents']) for item in page['items'])
            if page['next_cursor'] is None:
                break
            self.assertLessEqual(len(entries), 3)
            page = self.send('GET', path + '&cursor=' + page['next_cursor'], 200, self.owner)
        self.assertEqual(entries, [('payment', 1700), ('refund', 750), ('refund', 950)])

    def test_released_units_promote_fifo_before_another_buyer(self):
        entry = self.ticket_type(150, 1, 'Standard')
        self.client.publish(self.org, self.event, self.owner)
        paid = self.pay(self.order([(entry, 1)])['order'])
        first, second = [self.client.user()['token'] for _ in range(2)]
        wait = self.wait_url(entry)
        for index, token in enumerate((first, second), 1):
            self.assertEqual(self.send('POST', wait, 201, token)['position'], index)
        start = Barrier(2)

        def release():
            start.wait(timeout=5)
            return self.refund(paid['order'], paid['tickets'])

        def attempt():
            start.wait(timeout=5)
            return self.order([(entry, 1)], 409, token=self.owner)

        with ThreadPoolExecutor(max_workers=2) as executor:
            released, attempted = executor.submit(release), executor.submit(attempt)
            self.assertEqual(released.result()['order']['status'], 'refunded')
            self.assertEqual(attempted.result()['error']['code'], 'sold_out')
        promoted, = self.read_my_orders(first)
        self.assertEqual(promoted['status'], 'pending')
        self.assertEqual(self.send('GET', wait + '/me', 200, second)['position'], 1)
        self.send('POST', f"/api/orders/{promoted['id']}/cancel", 200, first)
        next_order, = self.read_my_orders(second)
        self.assertEqual(next_order['status'], 'pending')
        self.assertEqual(self.send('GET', wait + '/me', 404, second)['error']['code'], 'not_found')

    def test_free_waitlist_promotion_and_declined_payment(self):
        free = self.ticket_type(0, 1, 'Complimentary')
        priced = self.ticket_type(400, 1, 'Paid')
        self.client.publish(self.org, self.event, self.owner)
        issued = self.order([(free, 1)])
        self.assertEqual(issued['order']['status'], 'paid')
        self.assertEqual(len(issued['tickets']), 1)
        ledger = f'/api/orgs/{self.org}/ledger'
        self.assertEqual(self.send('GET', ledger, 200, self.owner)['items'], [])
        wait = self.wait_url(free)
        self.send('HEAD', wait + '/me', 404, self.owner)
        self.assertEqual(self.send('POST', wait, 201, self.owner)['position'], 1)
        self.refund(issued['order'], issued['tickets'])
        promoted, = self.read_my_orders(self.owner)
        self.assertEqual((promoted['status'], promoted['total_cents']), ('paid', 0))
        ticket, = self.send('GET', '/api/me/tickets', 200, self.owner)['items']
        self.assertEqual(ticket['order_id'], promoted['id'])
        pending = self.order([(priced, 1)])['order']
        path = f"/api/orders/{pending['id']}"
        for number, status, code in [('0000', 400, 'invalid_card'), ('4000000000000002', 402, 'payment_declined')]:
            result = self.send('POST', path + '/pay', status, self.buyer, {'card_number': number})
            self.assertEqual(result['error']['code'], code)
        state = self.send('GET', path, 200, self.buyer)
        self.assertEqual((state['order']['status'], state['tickets']), ('pending', []))
        self.assertEqual(self.send('GET', ledger, 200, self.owner)['summary']['gross_cents'], 0)
        self.assertEqual(self.pay(pending)['order']['status'], 'paid')

    def test_overlapping_refunds_after_concurrent_sales_conserve_money_and_tickets(self):
        price = 350
        entry = self.ticket_type(price, 9, 'Reserved')
        self.client.publish(self.org, self.event, self.owner)
        buyers = [self.buyer, self.client.user()['token'], self.client.user()['token']]
        start = Barrier(len(buyers), timeout=5)
        pay_together = Barrier(len(buyers), timeout=5)

        def buy_and_pay(token):
            start.wait()
            pending = self.order([(entry, 3)], token=token)['order']
            pay_together.wait()
            return self.pay(pending, token)

        with ThreadPoolExecutor(max_workers=len(buyers)) as executor:
            paid = list(executor.map(buy_and_pay, buyers))
        requests = []
        for purchase in paid:
            ids = [ticket['id'] for ticket in purchase['tickets']]
            path = f"/api/orgs/{self.org}/orders/{purchase['order']['id']}/refunds"
            requests.extend([(path, ids[:2]), (path, ids[1:])])
        refund_together = Barrier(len(requests), timeout=5)

        def refund_pair(args):
            path, ids = args
            refund_together.wait()
            return self.client.call('POST', path, {'ticket_ids': ids}, self.owner,
                                    {'Idempotency-Key': uuid4().hex})

        with ThreadPoolExecutor(max_workers=len(requests)) as executor:
            results = list(executor.map(refund_pair, requests))
        for i, token in enumerate(buyers):
            pair = results[i * 2:i * 2 + 2]
            self.assertCountEqual([status for status, _ in pair], [201, 409])
            self.assertEqual(next(body for status, body in pair if status == 409)['error']['code'], 'already_refunded')
            holder = self.send('GET', '/api/me/tickets', 200, token)['items']
            self.assertCountEqual([t['status'] for t in holder], ['valid', 'void', 'void'])
            self.assertTrue(all(t['order_id'] == paid[i]['order']['id'] for t in holder))
        ledger = self.send('GET', f'/api/orgs/{self.org}/ledger', 200, self.owner)
        self.assertEqual(ledger['summary'], {'fees_cents': 0, 'tax_cents': 0, 'gross_cents': 9 * price, 'refunded_cents': 6 * price, 'net_cents': 3 * price})
        expected = [(p['order']['id'], kind, price * qty) for p in paid for kind, qty in [('payment', 3), ('refund', 2)]]
        self.assertCountEqual([(e['order_id'], e['type'], e['amount_cents']) for e in ledger['items']], expected)
        detail = self.send('GET', f'/api/events/{self.event}', 200)
        self.assertEqual(detail['ticket_types'][0]['remaining'], 6)

    def expiry_scenario(self):
        entry = self.ticket_type(350, 1, 'Held')
        self.client.publish(self.org, self.event, self.owner)
        order = self.order([(entry, 1)])['order']
        expiry = datetime.fromisoformat(order['expires_at'].replace('Z', '+00:00'))
        seconds = (expiry - datetime.now(timezone.utc)).total_seconds()
        self.assertLessEqual(seconds, 10, 'Start the test API with ORDER_HOLD_SECONDS between 3 and 10.')
        self.send('POST', self.wait_url(entry), 201, self.owner)
        time.sleep(max(0, (expiry - datetime.now(timezone.utc)).total_seconds()) + 0.03)
        path = f"/api/orders/{order['id']}"
        for endpoint, payload in (('/pay', {'card_number': '4242424242424242'}), ('/cancel', None)):
            self.assertEqual(self.send('POST', path + endpoint, 409, self.buyer, payload)['error']['code'], 'invalid_order_state')
        self.assertEqual(self.send('GET', path, 200, self.buyer)['order']['status'], 'expired')
        deadline = time.monotonic() + 2
        promoted = self.read_my_orders(self.owner)
        while not promoted and time.monotonic() < deadline:
            time.sleep(0.05)
            promoted = self.read_my_orders(self.owner)
        self.assertEqual([item['status'] for item in promoted], ['pending'])

    if os.getenv('GATEHOUSE_SHORT_HOLD_TEST') == '1':
        test_expiry_rejects_payment_and_promotes_waitlist = expiry_scenario
