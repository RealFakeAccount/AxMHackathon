import unittest
import uuid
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
        self.assertEqual(ledger["summary"], {"gross_cents": 2500, "refunded_cents": 0, "net_cents": 2500})
        self.assertEqual(len(ledger["items"]), 1)


if __name__ == "__main__":
    unittest.main()
