"""Black-box transfer privacy, immutable receipts, and serialization at the door."""
import base64
import csv
import io
import json
import os
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from urllib.request import Request, urlopen
from uuid import uuid4

from checks.client import Client
from checks.test_operations import upload


class TicketTransfers(unittest.TestCase):
    def setUp(self):
        self.api = Client()
        self.owner = self.api.user("Owner")
        self.buyer = self.api.user("Buyer")
        self.recipient = self.api.user("Recipient")
        self.org = self.api.org(self.owner["token"])["id"]
        self.event = self.api.event(self.org, self.owner["token"])["id"]
        self.manage = f"/api/orgs/{self.org}/events/{self.event}"
        self.checkout = f"/api/events/{self.event}/orders"
        self.tt = self.api.ticket_type(self.org, self.event, self.owner["token"], quantity=10, price_cents=0)

    def issue(self, quantity=1):
        self.api.publish(self.org, self.event, self.owner["token"])
        self.cart = {"items": [{"ticket_type_id": self.tt["id"], "quantity": quantity}]}
        self.headers = {"Idempotency-Key": uuid4().hex}
        return self.buy()

    def buy(self):
        return self.api.expect(201, "POST", self.checkout, self.cart, self.buyer["token"], self.headers)

    def path(self, ticket):
        return "/api/tickets/" + ticket["id"]

    def move(self, ticket, actor, to_email, expected=200):
        return self.api.expect(expected, "POST", self.path(ticket) + "/transfer", {"to_email": to_email}, actor["token"])

    def read(self, ticket, actor):
        return self.api.expect(200, "GET", self.path(ticket), token=actor["token"])["ticket"]

    def test_transfer_rotates_and_redacts_all_buyer_views_but_replays_exactly(self):
        original = self.issue(2)
        ticket, other = original["tickets"]
        email = self.recipient["user"]["email"]
        self.assertEqual(ticket["transfer_count"], 0)
        self.api.expect(401, "GET", self.path(ticket))
        self.api.expect(404, "GET", self.path(ticket), token=self.owner["token"])
        self.api.expect(404, "POST", self.path(ticket) + "/transfer", {}, self.owner["token"])
        self.move(ticket, self.buyer, self.buyer["user"]["email"].upper(), 400)
        self.move(ticket, self.buyer, "invalid", 400)
        moved = self.move(ticket, self.buyer, email.upper())["ticket"]
        self.assertNotIn("code", moved)
        self.assertEqual(moved["holder_name"], email)
        self.assertNotIn(self.recipient["user"]["name"], json.dumps(moved))
        current = self.read(ticket, self.recipient)
        self.assertEqual(moved, {k: v for k, v in current.items() if k != "code"})
        self.assertEqual((current["holder_name"], current["holder_email"], current["transfer_count"]),
                         (email, email, 1))
        self.assertNotEqual(current["code"], ticket["code"])
        self.api.expect(404, "GET", self.path(ticket), token=self.buyer["token"])
        self.api.expect(404, "POST", self.manage + "/check-in", {"code": ticket["code"]}, self.owner["token"])
        for actor, expected in [(self.recipient, [current]), (self.buyer, [other])]:
            personal = self.api.expect(200, "GET", "/api/me/tickets", token=actor["token"])
            self.assertEqual(personal["items"], expected)
        order_path = "/api/orders/" + original["order"]["id"]
        buyer_order = self.api.expect(200, "GET", order_path, token=self.buyer["token"])
        my_orders = self.api.expect(200, "GET", "/api/me/orders", token=self.buyer["token"])
        self.assertEqual(buyer_order["tickets"], [moved, other])
        self.assertEqual(my_orders["items"][0]["tickets"], buyer_order["tickets"])
        self.assertEqual(self.api.expect(200, "GET", order_path, token=self.owner["token"])["tickets"], [current, other])
        self.api.expect(404, "GET", order_path, token=self.recipient["token"])
        attendees = self.api.expect(200, "GET", self.manage + "/attendees", token=self.owner["token"])
        self.assertEqual(attendees["items"], [current, other])
        export = self.api.expect(200, "GET", self.manage + "/attendees.csv", token=self.owner["token"])
        row = next(r for r in csv.DictReader(io.StringIO(export.decode())) if r["ticket_id"] == ticket["id"])
        self.assertEqual((row["name"], row["email"]), (email, email))
        self.api.expect(200, "POST", self.manage + "/check-in", {"code": current["code"]}, self.owner["token"])
        self.assertEqual(self.move(ticket, self.recipient, self.buyer["user"]["email"], 409)["error"]["code"],
                         "ticket_checked_in")
        self.assertEqual(self.buy(), original)

    def test_transfer_before_registration_and_limit(self):
        original = self.issue()
        ticket = original["tickets"][0]
        email = uuid4().hex + "@example.test"
        self.assertEqual(self.move(ticket, self.buyer, email)["ticket"]["holder_name"], email)
        new = self.api.expect(201, "POST", "/api/auth/register", {"email": email, "name": "New", "password": uuid4().hex})
        self.assertEqual(self.read(ticket, new)["holder_email"], email)
        self.move(ticket, new, self.buyer["user"]["email"])
        returned = self.read(ticket, self.buyer)
        self.assertNotEqual(returned["code"], ticket["code"])
        self.assertEqual(self.buy(), original)
        self.move(ticket, self.buyer, self.recipient["user"]["email"])
        self.assertEqual(self.read(ticket, self.recipient)["transfer_count"], 3)
        self.assertEqual(self.move(ticket, self.recipient, email, 409)["error"]["code"], "transfer_limit_reached")

    def test_buyer_order_stream_preserves_tickets_across_batch_and_page_boundaries(self):
        self.api.expect(200, "PATCH", self.manage + "/ticket-types/" + self.tt["id"],
                        {"quantity": 70, "max_per_order": 70}, self.owner["token"])
        first = self.issue(66)
        self.cart["items"][0]["quantity"] = 1
        self.headers = {"Idempotency-Key": uuid4().hex}
        second = self.buy()
        moved = self.move(first["tickets"][64], self.buyer, self.recipient["user"]["email"])["ticket"]
        req = Request(self.api.base + "/api/me/orders?limit=1",
                      headers={"Authorization": "Bearer " + self.buyer["token"]})
        with urlopen(req, timeout=10) as response:
            self.assertEqual(response.headers.get_content_type(), "application/json")
            first_page = json.load(response)
        expected = list(first["tickets"])
        expected[64] = moved
        self.assertEqual(first_page["items"], [{**first["order"], "tickets": expected}])
        self.assertIsInstance(first_page["next_cursor"], str)
        next_path = "/api/me/orders?limit=1&cursor=" + first_page["next_cursor"]
        second_page = self.api.expect(200, "GET", next_path, token=self.buyer["token"])
        self.assertEqual(second_page, {"items": [{**second["order"], "tickets": second["tickets"]}],
                                      "next_cursor": None})
        both = self.api.expect(200, "GET", "/api/me/orders?limit=2", token=self.buyer["token"])
        self.assertEqual(both["items"], first_page["items"] + second_page["items"])
        self.api.expect(400, "GET", next_path, token=self.recipient["token"])

    def test_invalid_destination_keeps_holder_and_active_code(self):
        ticket = self.issue()["tickets"][0]
        for email in ("pat@example..com", "pat@-bad.example", "p..at@example.com", "p,at@example.com",
                      "pat@[IPv6:fe80::1%en0]", "pat@" + ".".join(["é"] * 43)):
            self.assertEqual(self.move(ticket, self.buyer, email, 400)["error"]["code"], "validation_error")
        self.assertEqual(self.read(ticket, self.buyer), ticket)

    def test_quoted_mailbox_can_register_after_transfer_and_claim_ticket(self):
        tickets = self.issue(2)["tickets"]
        for local, ticket in zip(('"pat smith"', '"pat@desk"'), tickets):
            email = local + "@" + uuid4().hex + ".example"
            self.move(ticket, self.buyer, email)
            credentials = {"email": email, "password": uuid4().hex}
            self.api.expect(201, "POST", "/api/auth/register", dict(credentials, name="Holder"))
            signed_in = self.api.expect(200, "POST", "/api/auth/login", credentials)
            claimed = self.read(ticket, signed_in)
            self.assertEqual(claimed["holder_email"], email)
            self.assertNotEqual(claimed["code"], ticket["code"])

    def test_transferred_code_follows_staff_team_scope(self):
        base = f"/api/orgs/{self.org}"
        staff = self.api.user("Staff")
        self.api.expect(201, "POST", base + "/members", {"email": staff["user"]["email"], "role": "staff"},
                        self.owner["token"])
        covered, hidden = [self.api.expect(201, "POST", base + "/teams", {"name": name}, self.owner["token"])
                           ["team"]["id"] for name in ("Music", "Sports")]
        self.api.expect(201, "POST", f"{base}/teams/{covered}/members",
                        {"user_id": staff["user"]["id"], "role": "member"}, self.owner["token"])
        self.api.expect(200, "PATCH", self.manage, {"team_id": covered}, self.owner["token"])
        order = self.issue()
        ticket = order["tickets"][0]
        self.move(ticket, self.buyer, self.recipient["user"]["email"])
        current = self.read(ticket, self.recipient)
        order_path = "/api/orders/" + order["order"]["id"]
        self.assertEqual(self.api.expect(200, "GET", order_path, token=staff["token"])["tickets"], [current])
        self.api.expect(404, "GET", self.path(ticket), token=staff["token"])
        self.api.expect(200, "PATCH", self.manage, {"team_id": hidden}, self.owner["token"])
        self.api.expect(404, "GET", order_path, token=staff["token"])
        self.api.expect(404, "GET", self.manage + "/attendees", token=staff["token"])

    def test_draft_import_transfer_closed(self):
        email = self.buyer["user"]["email"]
        imported = f"email,name,ticket_type\r\n{email},Buyer,General\r\n"
        status, _, _ = upload("POST", self.manage + "/attendees/import", self.owner["token"], imported.encode())
        self.assertEqual(status, 200)
        ticket = self.api.expect(200, "GET", "/api/me/tickets", token=self.buyer["token"])["items"][0]
        self.assertEqual(self.move(ticket, self.buyer, self.recipient["user"]["email"], 409)["error"]["code"],
                         "transfer_closed")
        self.api.publish(self.org, self.event, self.owner["token"])
        self.move(ticket, self.buyer, self.recipient["user"]["email"])
        self.assertIsNone(self.read(ticket, self.recipient)["order_id"])
        self.api.expect(200, "PATCH", self.manage, {"starts_at_local": "2020-01-01T02:00",
                                                   "ends_at_local": "2020-01-01T03:00"}, self.owner["token"])
        self.assertEqual(self.move(ticket, self.recipient, email, 409)["error"]["code"], "transfer_closed")

    def test_paid_seated_transfer_preserves_price_and_refund_owner(self):
        self.api.expect(200, "PATCH", self.manage, {"tax_rate_bps": 1000}, self.owner["token"])
        fields = {"name": "Balcony", "seats": ["B1"], "price_cents": 1000, "fee_cents": 50}
        kind = self.api.expect(201, "POST", self.manage + "/ticket-types", fields, self.owner["token"])["ticket_type"]
        self.api.publish(self.org, self.event, self.owner["token"])
        self.cart = {"items": [{"ticket_type_id": kind["id"], "seats": ["B1"]}]}
        self.headers = {"Idempotency-Key": uuid4().hex}
        original = self.buy()
        order_id = original["order"]["id"]
        ticket = self.api.expect(200, "POST", f"/api/orders/{order_id}/pay", {"card_number": "4242424242424242"},
                                 self.buyer["token"])["tickets"][0]
        self.move(ticket, self.buyer, self.recipient["user"]["email"])
        current = self.read(ticket, self.recipient)
        self.assertEqual((current["seat"], current["price_paid_cents"], current["fee_cents"], current["tax_cents"]),
                         ("B1", 1000, 50, 105))
        refund_path = f"/api/orgs/{self.org}/orders/{order_id}/refunds"
        result = self.api.expect(201, "POST", refund_path, {"ticket_ids": [ticket["id"]]}, self.owner["token"],
                                 {"Idempotency-Key": uuid4().hex})
        self.assertEqual(result["order"]["user_id"], self.buyer["user"]["id"])
        self.assertEqual(result["refund"]["amount_cents"], 1105)
        void = self.read(ticket, self.recipient)
        self.assertEqual((void["status"], void["seat"], void["refunded_cents"]), ("void", "B1", 1105))
        self.assertEqual(self.buy(), original)

    def race(self, first, second):
        gate = threading.Barrier(2, timeout=5)

        def run(call):
            gate.wait()
            return self.api.call(*call)

        with ThreadPoolExecutor(max_workers=2) as workers:
            return list(workers.map(run, (first, second)))

    def test_concurrent_transfer_checkin_and_refund(self):
        original = self.issue(3)
        first, second, third = original["tickets"]
        def transfer(ticket):
            return ("POST", self.path(ticket) + "/transfer", {"to_email": self.recipient["user"]["email"]},
                    self.buyer["token"])

        results = self.race(transfer(first), transfer(first))
        self.assertEqual(sorted(status for status, _ in results), [200, 404])
        moved, scanned = self.race(transfer(second), ("POST", self.manage + "/check-in",
                                                     {"code": second["code"]}, self.owner["token"]))
        if moved[0] == 200:
            self.assertEqual(scanned[0], 404)
        else:
            self.assertEqual((scanned[0], moved[0], moved[1]["error"]["code"]), (200, 409, "ticket_checked_in"))
        refund_path = f"/api/orgs/{self.org}/orders/{original['order']['id']}/refunds"
        moved, refunded = self.race(transfer(third), ("POST", refund_path, {"ticket_ids": [third["id"]]},
                                                       self.owner["token"], {"Idempotency-Key": uuid4().hex}))
        self.assertEqual(refunded[0], 201)
        if moved[0] == 200:
            holder = self.recipient
        else:
            self.assertEqual((moved[0], moved[1]["error"]["code"]), (409, "ticket_void"))
            holder = self.buyer
        self.assertEqual(self.read(third, holder)["status"], "void")
        self.assertEqual(self.move(third, holder, self.owner["user"]["email"], 409)["error"]["code"], "ticket_void")
        self.assertEqual(self.buy(), original)

    @unittest.skipUnless(os.getenv("GATEHOUSE_TEST_RECEIVER") == "1", "Requires the rehearsal webhook receiver")
    def test_transfer_webhook_excludes_both_codes(self):
        key = uuid4().hex
        target = os.getenv("GATEHOUSE_RECEIVER_TARGET", "http://receiver:8090")
        hook = {"events": ["ticket.transferred"], "url": f"{target}/deliver/ok/{key}"}
        self.api.expect(201, "POST", f"/api/orgs/{self.org}/webhooks", hook, self.owner["token"])
        ticket = self.issue()["tickets"][0]
        email = self.recipient["user"]["email"]
        moved = self.move(ticket, self.buyer, email)["ticket"]
        current = self.read(ticket, self.recipient)
        receiver = os.getenv("GATEHOUSE_RECEIVER_URL", "http://127.0.0.1:18090")
        deadline = time.monotonic() + 7
        while time.monotonic() < deadline:
            with urlopen(f"{receiver}/records/ok/{key}", timeout=2) as response:
                records = json.load(response)
            if records:
                break
            time.sleep(0.1)
        self.assertTrue(records)
        raw = base64.b64decode(records[0]["raw"])
        self.assertNotIn(self.recipient["user"]["name"].encode(), raw)
        self.assertNotIn(ticket["code"].encode(), raw)
        self.assertNotIn(current["code"].encode(), raw)
        payload = json.loads(raw)
        self.assertEqual(payload["type"], "ticket.transferred")
        self.assertEqual(payload["data"], {"ticket": moved, "from_email": self.buyer["user"]["email"], "to_email": email})
