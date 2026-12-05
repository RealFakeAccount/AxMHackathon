"""Exercise one sale across the Addendum B checkout, door, and accounting boundaries."""
import unittest

from .client import Client


class AddendumBSale(unittest.TestCase):
    def test_seated_promo_transfer_refund_and_event_cancellation(self):
        api = Client()
        owner = api.user()["token"]
        buyer = api.user()["token"]
        recipient = api.user()
        org = api.org(owner)["id"]
        event = api.event(org, owner, tax_rate_bps=1000)["id"]
        admin = f"/api/orgs/{org}/events/{event}"
        kind = api.expect(201, "POST", admin + "/ticket-types", {
            "name": "Balcony", "seats": ["B2", "b1"], "price_cents": 101, "fee_cents": 9
        }, owner)["ticket_type"]["id"]
        api.expect(201, "POST", admin + "/promo-codes", {
            "code": "half", "discount_type": "percent", "discount_value": 50
        }, owner)
        api.publish(org, event, owner)
        checkout = f"/api/events/{event}/orders"
        body = {"items": [{"ticket_type_id": kind, "seats": ["B1", "b2"]}], "promo_code": "HaLf"}
        key = {"Idempotency-Key": "seated-promo"}
        receipt = api.expect(201, "POST", checkout, body, buyer, key)
        order = receipt["order"]["id"]
        self.assertEqual([receipt["order"][k] for k in
                          ("subtotal_cents", "discount_cents", "fees_cents", "tax_cents", "total_cents")],
                         [202, 100, 18, 12, 132])
        api.expect(200, "PATCH", admin, {"tax_rate_bps": 2500}, owner)
        api.expect(200, "PATCH", admin + "/ticket-types/" + kind, {"fee_cents": 90, "price_cents": 250}, owner)
        tickets = api.expect(200, "POST", f"/api/orders/{order}/pay", {"card_number": "4242424242424242"}, buyer)["tickets"]
        self.assertEqual({t["seat"] for t in tickets}, {"B2", "b1"})
        for ticket in tickets:
            self.assertEqual((ticket["price_paid_cents"], ticket["fee_cents"], ticket["tax_cents"]), (51, 9, 6))
        ticket = tickets[0]
        holder_path = "/api/tickets/" + ticket["id"]
        api.expect(200, "POST", holder_path + "/transfer", {"to_email": recipient["user"]["email"]}, buyer)
        held = api.expect(200, "GET", holder_path, token=recipient["token"])["ticket"]
        self.assertEqual(held["seat"], ticket["seat"])
        self.assertNotEqual(held["code"], ticket["code"])
        refund = api.expect(201, "POST", f"/api/orgs/{org}/orders/{order}/refunds",
                            {"ticket_ids": [ticket["id"]]}, owner, {"Idempotency-Key": "refund-one"})["refund"]
        self.assertEqual(refund["amount_cents"], 57)
        def ledger():
            return api.expect(200, "GET", f"/api/orgs/{org}/ledger", token=owner)["summary"]
        self.assertEqual(ledger(), dict(gross_cents=132, refunded_cents=57, net_cents=75, fees_cents=18, tax_cents=6))
        replay = {"items": [{"ticket_type_id": kind, "seats": ["B2", "b1"]}], "promo_code": "HALF"}
        self.assertEqual(api.expect(201, "POST", checkout, replay, buyer, key), receipt)
        api.expect(200, "POST", admin + "/cancel", token=owner)
        self.assertEqual(ledger(), dict(gross_cents=132, refunded_cents=132, net_cents=0, fees_cents=0, tax_cents=0))
        for t in api.expect(200, "GET", f"/api/orders/{order}", token=owner)["tickets"]:
            self.assertEqual((t["status"], t["refunded_cents"]), ("void", 66))
