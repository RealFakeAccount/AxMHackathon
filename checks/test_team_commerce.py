"""Check buyer access, refunds, order lists and ledger totals across team boundaries."""
import unittest
from uuid import uuid4

from checks.client import Client


class TeamCommerce(unittest.TestCase):
    def setUp(self):
        self.api = Client()
        self.owner = self.api.user("Organizer")["token"]
        self.actor = self.api.user("Lead")
        self.lead = self.actor["token"]
        self.buyer = self.api.user("Buyer")["token"]
        self.org = self.api.org(self.owner)["id"]
        self.base = "/api/orgs/" + self.org
        self.api.expect(201, "POST", self.base + "/members",
                        {"email": self.actor["user"]["email"], "role": "staff"}, self.owner)
        self.root = self.team("Music")
        self.child = self.team("Local", self.root)
        self.sibling = self.team("Sports")
        self.manage = self.base + "/teams/" + self.root + "/members"
        self.api.expect(201, "POST", self.manage, {"user_id": self.actor["user"]["id"], "role": "lead"}, self.owner)

    def team(self, name, parent=None):
        return self.api.expect(201, "POST", self.base + "/teams",
                               {"name": name, "parent_team_id": parent}, self.owner)["team"]["id"]

    def sale(self, team, token, price):
        event = self.api.event(self.org, self.owner, team_id=team)["id"]
        kind = self.api.ticket_type(self.org, event, self.owner, price_cents=price)["id"]
        self.api.publish(self.org, event, self.owner)
        order = self.api.expect(201, "POST", f"/api/events/{event}/orders",
                                {"items": [{"ticket_type_id": kind, "quantity": 1}]}, token,
                                {"Idempotency-Key": uuid4().hex})["order"]["id"]
        result = self.api.expect(200, "POST", f"/api/orders/{order}/pay", {"card_number": "4242424242424242"}, token)
        return event, order, result["tickets"][0]["id"]

    def refund(self, order, ticket, expected, *, key=None):
        self.api.expect(expected, "POST", f"{self.base}/orders/{order}/refunds", {"ticket_ids": [ticket]}, self.lead,
                        {"Idempotency-Key": key or uuid4().hex})

    def test_inherited_refunds_and_filtered_ledger(self):
        _, visible, ticket = self.sale(self.child, self.buyer, 100)
        concealed_event, hidden, hidden_ticket = self.sale(self.sibling, self.buyer, 200)
        _, unassigned, unassigned_ticket = self.sale(None, self.buyer, 300)
        self.refund(hidden, hidden_ticket, 404)
        self.refund(unassigned, unassigned_ticket, 403)
        self.api.expect(404, "GET", "/api/orders/" + hidden, token=self.lead)
        self.api.expect(404, "POST", f"{self.base}/events/{concealed_event}/cancel", token=self.lead)
        self.api.expect(404, "POST", f"/api/orders/{hidden}/cancel", token=self.lead)
        self.api.expect(403, "POST", f"/api/orders/{visible}/cancel", token=self.lead)
        self.api.expect(200, "GET", "/api/orders/" + unassigned, token=self.lead)
        listed = self.api.expect(200, "GET", self.base + "/orders", token=self.lead)
        self.assertEqual({o["id"] for o in listed["items"]}, {visible, unassigned})
        key = uuid4().hex
        self.refund(visible, ticket, 201, key=key)
        ledger = self.api.expect(200, "GET", self.base + "/ledger?limit=1", token=self.lead)
        self.assertEqual(ledger["summary"], {"net_cents": 0, "fees_cents": 0, "tax_cents": 0, "gross_cents": 100, "refunded_cents": 100})
        self.assertIsNotNone(ledger["next_cursor"])
        next_page = self.api.expect(200, "GET", self.base + "/ledger?limit=1&cursor=" + ledger["next_cursor"],
                                    token=self.lead)
        self.assertEqual([ledger["items"][0]["order_id"], next_page["items"][0]["order_id"]], [visible, visible])
        self.assertEqual(next_page["summary"], ledger["summary"])
        self.assertIsNone(next_page["next_cursor"])
        self.assertEqual(self.api.expect(200, "GET", self.base + "/ledger", token=self.owner)["summary"]["net_cents"], 500)
        self.api.expect(204, "DELETE", self.manage + "/" + self.actor["user"]["id"], token=self.owner)
        self.refund(visible, ticket, 403, key=key)
        self.api.expect(403, "GET", self.base + "/ledger", token=self.lead)
        self.api.expect(200, "GET", "/api/orders/" + hidden, token=self.lead)

    def test_buyer_keeps_personal_order_for_an_outside_team(self):
        event, order, ticket = self.sale(self.sibling, self.lead, 250)
        self.api.expect(404, "GET", f"{self.base}/events/{event}", token=self.lead)
        self.api.expect(200, "GET", "/api/events/" + event, token=self.lead)
        result = self.api.expect(200, "GET", "/api/orders/" + order, token=self.lead)
        self.assertEqual(result["tickets"][0]["id"], ticket)
        self.assertEqual(self.api.expect(200, "GET", self.base + "/orders", token=self.lead)["items"], [])
        self.assertEqual(self.api.expect(200, "GET", "/api/me/orders", token=self.lead)["items"][0]["id"], order)
        self.refund(order, ticket, 404)
