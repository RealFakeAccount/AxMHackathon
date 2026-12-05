import unittest
import uuid
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from checks.client import Client


def race(operations):
    barrier = Barrier(len(operations), timeout=8)

    def run(operation):
        barrier.wait()
        return operation()

    with ThreadPoolExecutor(max_workers=len(operations)) as executor:
        return list(executor.map(run, operations))


class LastTicketTest(unittest.TestCase):
    def test_last_ticket_and_double_payment_balance(self):
        client = Client()
        owner = client.user()["token"]
        buyers = [client.user()["token"] for _ in range(2)]
        org = client.org(owner)["id"]
        event = client.event(org, owner)["id"]
        kind = client.ticket_type(org, event, owner)["id"]
        client.publish(org, event, owner)
        body = {"items": [{"ticket_type_id": kind, "quantity": 1}]}

        def buy(token):
            return client.call("POST", f"/api/events/{event}/orders", body, token,
                               {"Idempotency-Key": uuid.uuid4().hex})

        orders = race([lambda t=t: buy(t) for t in buyers])
        self.assertCountEqual([s for s, _ in orders], [201, 409])
        self.assertEqual(next(r for s, r in orders if s == 409)["error"]["code"], "sold_out")
        winner = next(i for i, (s, _) in enumerate(orders) if s == 201)
        order_id = orders[winner][1]["order"]["id"]
        path = f"/api/orders/{order_id}"

        def pay():
            return client.call("POST", path + "/pay", {"card_number": "4242424242424242"}, buyers[winner])

        payments = race([pay, pay])
        self.assertCountEqual([s for s, _ in payments], [200, 409])
        self.assertEqual(next(r for s, r in payments if s == 409)["error"]["code"], "invalid_order_state")
        order = client.expect(200, "GET", path, token=buyers[winner])
        self.assertEqual(order["order"]["status"], "paid")
        self.assertEqual(len(order["tickets"]), 1)
        self.assertEqual(len(client.expect(200, "GET", "/api/me/tickets", token=buyers[winner])["items"]), 1)
        self.assertEqual(client.call("GET", path, token=buyers[1 - winner])[0], 404)
        detail = client.expect(200, "GET", f"/api/events/{event}")
        self.assertEqual(detail["ticket_types"][0]["remaining"], 0)
        ledger = client.expect(200, "GET", f"/api/orgs/{org}/ledger", token=owner)
        self.assertEqual(ledger["summary"], {"fees_cents": 0, "tax_cents": 0, "gross_cents": 2500, "refunded_cents": 0, "net_cents": 2500})
        self.assertEqual(len(ledger["items"]), 1)


    def test_refund_error_precedence_and_ownership(self):
        api = Client()
        owner, staff, outsider, buyer = [api.user() for _ in range(4)]
        token = owner["token"]
        org = api.org(token)["id"]
        api.expect(201, "POST", f"/api/orgs/{org}/members", {"email": staff["user"]["email"], "role": "staff"}, token)
        event = api.event(org, token)["id"]
        kind = api.ticket_type(org, event, token)["id"]
        api.publish(org, event, token)
        sale = api.expect(201, "POST", f"/api/events/{event}/orders",
                          {"items": [{"ticket_type_id": kind, "quantity": 1}]}, buyer["token"],
                          {"Idempotency-Key": uuid.uuid4().hex})
        path = "/api/orders/" + sale["order"]["id"]
        api.expect(200, "POST", path + "/pay", {"card_number": "4242424242424242"}, buyer["token"])
        refund = f"/api/orgs/{org}/orders/{sale['order']['id']}/refunds"
        headers = {"Idempotency-Key": uuid.uuid4().hex, "Content-Type": "application/json"}
        for person, status, code in [(None, 401, "unauthenticated"), (outsider, 404, "not_found"),
                                     (staff, 403, "forbidden"), (owner, 400, "validation_error")]:
            with self.subTest(status=status):
                actual, response = api.call("POST", refund, b"{", person["token"] if person else None, headers)
                self.assertEqual((actual, response["error"]["code"]), (status, code))
                self.assertIsInstance(response["error"]["message"], str)
        for person in (owner, staff):
            api.expect(200, "GET", path, token=person["token"])
            self.assertEqual(api.call("POST", path + "/cancel", token=person["token"])[0], 403)
        self.assertEqual(api.call("GET", path, token=outsider["token"])[0], 404)
        self.assertEqual(api.expect(200, "GET", path, token=token)["order"]["status"], "paid")
        self.assertEqual(api.expect(200, "GET", f"/api/orgs/{org}/ledger", token=token)["summary"]["net_cents"], 2500)

    def test_sales_window_failure_preserves_key_and_inventory(self):
        api = Client()
        token = api.user()["token"]
        org = api.org(token)["id"]
        event = api.event(org, token)["id"]
        tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat().replace("+00:00", "Z")
        kind = api.ticket_type(org, event, token, sales_start=tomorrow)["id"]
        api.publish(org, event, token)
        body = {"items": [{"ticket_type_id": kind, "quantity": 1}]}
        headers = {"Idempotency-Key": uuid.uuid4().hex}
        path = f"/api/events/{event}/orders"
        status, result = api.call("POST", path, body, token, headers)
        self.assertEqual((status, result["error"]["code"]), (409, "sales_closed"))
        self.assertEqual(api.expect(200, "GET", f"/api/events/{event}")["ticket_types"][0]["remaining"], 1)
        api.expect(200, "PATCH", f"/api/orgs/{org}/events/{event}/ticket-types/{kind}", {"sales_start": None}, token)
        api.expect(201, "POST", path, body, token, headers)


if __name__ == "__main__":
    unittest.main()
