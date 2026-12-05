"""Reserved-seat behavior through the organizer, buyer and door HTTP endpoints."""
import csv
import io
import os
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier
from uuid import uuid4

from checks.client import Client
from checks.test_operations import upload


class ReservedSeats(unittest.TestCase):
    def setUp(self):
        self.client = Client()
        self.owner = self.client.user("Venue owner")["token"]
        self.buyer = self.client.user("Seat buyer")["token"]
        self.org = self.client.org(self.owner)["id"]
        self.event = self.client.event(self.org, self.owner)["id"]
        self.manage = f"/api/orgs/{self.org}/events/{self.event}"
        self.public = f"/api/events/{self.event}"

    def seated(self, labels, price=500, **fields):
        body = {"name": "Balcony", "price_cents": price, "seats": labels, **fields}
        return self.client.expect(201, "POST", self.manage + "/ticket-types", body, self.owner)["ticket_type"]

    def publish(self):
        self.client.publish(self.org, self.event, self.owner)

    def map_path(self, kind):
        return f"{self.public}/ticket-types/{kind}/seats"

    def seat_states(self, kind):
        rows = self.client.expect(200, "GET", self.map_path(kind))["items"]
        return {r["label"]: r["status"] for r in rows}

    def buy(self, lines, *, status=201, token=None, key=None):
        return self.client.expect(status, "POST", self.public + "/orders", {"items": lines}, token or self.buyer,
                                  {"Idempotency-Key": key or uuid4().hex})

    def pay(self, order_id, token):
        return self.client.expect(200, "POST", f"/api/orders/{order_id}/pay",
                                  {"card_number": "4242424242424242"}, token)["tickets"]

    def refund(self, order_id, ticket_id):
        return self.client.expect(201, "POST", f"/api/orgs/{self.org}/orders/{order_id}/refunds",
                                  {"ticket_ids": [ticket_id]}, self.owner, {"Idempotency-Key": uuid4().hex})

    def test_catalog_validation_and_seat_map_pagination(self):
        fields = {"name": "Reserved", "price_cents": 123}
        for selection in ({}, {"seats": ["A1"], "quantity": 1}, {"seats": []}, {"seats": ["A1", "a1"]},
                          {"seats": ["bal_03"]}, {"seats": ["１２"]}, {"seats": ["X" * 11]},
                          {"seats": [str(i) for i in range(5001)]}):
            with self.subTest(selection=list(selection), size=len(selection.get("seats", []))):
                error = self.client.expect(400, "POST", self.manage + "/ticket-types", fields | selection, self.owner)
                self.assertEqual(error["error"]["code"], "validation_error")
        labels = ["z-3", "A10", "a2"] + [str(i) for i in range(4997)]
        kind = self.seated(labels)
        self.assertEqual((kind["quantity"], kind["seated"], kind["remaining"]), (5000, True, 5000))
        path = self.map_path(kind["id"])
        self.client.expect(404, "GET", path)
        for change in ({"seats": labels[:2]}, {"quantity": 4999}):
            error = self.client.expect(400, "PATCH", self.manage + "/ticket-types/" + kind["id"], change, self.owner)
            self.assertEqual(error["error"]["code"], "validation_error")
        self.publish()
        first = self.client.expect(200, "GET", path + "?limit=10")
        second = self.client.expect(200, "GET", path + "?limit=10&cursor=" + first["next_cursor"])
        self.assertEqual(first["items"] + second["items"], [{"label": label, "status": "available"}
                                                           for label in labels[:20]])
        self.client.expect(200, "POST", self.manage + "/cancel", token=self.owner)
        self.client.expect(404, "GET", path)

    def test_invalid_selections_and_order_replay(self):
        kind = self.seated(["a1", "B2", "c-3"], max_per_order=2)["id"]
        other = self.seated(["a1"])["id"]
        general = self.client.ticket_type(self.org, self.event, self.owner)
        self.assertFalse(general["seated"])
        self.publish()
        for lines in ([{"ticket_type_id": kind, "quantity": 1}],
                      [{"ticket_type_id": general["id"], "seats": ["a1"]}],
                      [{"ticket_type_id": kind, "seats": ["a1", "A1"]}],
                      [{"ticket_type_id": kind, "seats": ["a1"]}, {"ticket_type_id": kind, "seats": ["A1"]}],
                      [{"ticket_type_id": kind, "seats": ["B2", "q"]}],
                      [{"ticket_type_id": kind, "quantity": 1, "seats": ["a1"]}]):
            with self.subTest(lines=lines):
                self.assertEqual(self.buy(lines, status=400)["error"]["code"], "validation_error")
        too_many = [{"ticket_type_id": kind, "seats": ["a1", "b2", "c-3"]}]
        self.assertEqual(self.buy(too_many, status=400)["error"]["code"], "max_per_order_exceeded")

        key = uuid4().hex
        lines = [{"ticket_type_id": kind, "seats": ["b2", "A1"]}, {"ticket_type_id": other, "seats": ["a1"]}]
        created = self.buy(lines, key=key)
        self.assertEqual(self.seat_states(kind), {"a1": "held", "B2": "held", "c-3": "available"})
        conflict = [{"ticket_type_id": kind, "seats": ["b2", "c-3"]}]
        self.assertEqual(self.buy(conflict, status=409, key=key)["error"]["code"], "idempotency_conflict")
        tickets = self.pay(created["order"]["id"], self.buyer)
        self.assertCountEqual([(t["ticket_type_id"], t["seat"]) for t in tickets],
                              [(kind, "a1"), (kind, "B2"), (other, "a1")])
        equivalent = [{"ticket_type_id": other, "seats": ["A1"]}, {"ticket_type_id": kind, "seats": ["a1", "B2"]}]
        self.assertEqual(self.buy(equivalent, key=key), created)
        self.assertEqual(self.seat_states(kind), {"a1": "sold", "B2": "sold", "c-3": "available"})

    def test_overlapping_orders_are_atomic_then_cancel_releases_the_winning_seats(self):
        kind = self.seated(["A", "B", "C"])["id"]
        self.publish()
        barrier = Barrier(2, timeout=5)

        def reserve(args):
            token, selection = args
            barrier.wait()
            return self.client.call("POST", self.public + "/orders",
                                    {"items": [{"ticket_type_id": kind, "seats": selection}]}, token,
                                    {"Idempotency-Key": uuid4().hex})

        attempts = [(self.buyer, ["A", "B"]), (self.owner, ["b", "C"])]
        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(reserve, attempts))
        self.assertCountEqual([status for status, _ in outcomes], [201, 409])
        winner = next(i for i, (status, _) in enumerate(outcomes) if status == 201)
        self.assertEqual(outcomes[1 - winner][1]["error"]["code"], "seat_unavailable")
        token, selected = attempts[winner]
        held = {label.upper() for label in selected}
        self.assertEqual(self.seat_states(kind), {label: "held" if label in held else "available" for label in "ABC"})
        order = outcomes[winner][1]["order"]["id"]
        self.client.expect(200, "POST", f"/api/orders/{order}/cancel", token=token)
        self.assertEqual(self.seat_states(kind), {label: "available" for label in "ABC"})

    def test_refunded_seat_goes_to_first_waiter_even_when_free(self):
        kind = self.seated(["Floor-8"], price=0)["id"]
        self.publish()
        receipt = self.buy([{"ticket_type_id": kind, "seats": ["FLOOR-8"]}])
        self.assertEqual(receipt["order"]["status"], "paid")
        second = self.client.user("Second waiter")["token"]
        path = f"{self.public}/ticket-types/{kind}/waitlist"
        for position, token in enumerate((self.owner, second), 1):
            self.assertEqual(self.client.expect(201, "POST", path, token=token)["position"], position)
        self.refund(receipt["order"]["id"], receipt["tickets"][0]["id"])
        self.assertEqual(self.seat_states(kind), {"Floor-8": "held"})
        promoted, = self.client.expect(200, "GET", "/api/me/orders", token=self.owner)["items"]
        self.assertEqual((promoted["status"], promoted["total_cents"]), ("pending", 0))
        self.assertEqual(self.client.expect(200, "GET", path + "/me", token=second)["position"], 1)
        self.client.expect(200, "POST", f"/api/orders/{promoted['id']}/cancel", token=self.owner)
        next_order, = self.client.expect(200, "GET", "/api/me/orders", token=second)["items"]
        self.assertEqual(next_order["status"], "pending")
        ticket, = self.pay(next_order["id"], second)
        self.assertEqual(ticket["seat"], "Floor-8")
        self.assertEqual(self.seat_states(kind), {"Floor-8": "sold"})

    @unittest.skipUnless(os.environ.get("GATEHOUSE_SHORT_HOLD_TEST") == "1", "Needs short checkout holds")
    def test_expiry_releases_seat_for_waitlist(self):
        kind = self.seated(["Bal-3"])["id"]
        self.publish()
        created = self.buy([{"ticket_type_id": kind, "seats": ["bal-3"]}])["order"]
        self.client.expect(201, "POST", f"{self.public}/ticket-types/{kind}/waitlist", token=self.owner)
        expires = datetime.fromisoformat(created["expires_at"].replace("Z", "+00:00"))
        time.sleep(max(0, (expires - datetime.now(timezone.utc)).total_seconds()) + 0.15)
        self.assertEqual(self.seat_states(kind), {"Bal-3": "held"})
        expired = self.client.expect(200, "GET", "/api/orders/" + created["id"], token=self.buyer)
        self.assertEqual(expired["order"]["status"], "expired")
        promoted, = self.client.expect(200, "GET", "/api/me/orders", token=self.owner)["items"]
        ticket, = self.pay(promoted["id"], self.owner)
        self.assertEqual(ticket["seat"], "Bal-3")

    def test_seat_visibility_at_the_door_and_mixed_csv_import(self):
        kind = self.seated(["Lower-1"], price=0)["id"]
        general = self.client.ticket_type(self.org, self.event, self.owner, name="General", fee_cents=100)
        self.publish()
        receipt = self.buy([{"ticket_type_id": kind, "seats": ["lower-1"]}])
        ticket, = receipt["tickets"]
        scanned = self.client.expect(200, "POST", self.manage + "/check-in", {"code": ticket["code"]}, self.owner)
        self.assertEqual(scanned["ticket"]["seat"], "Lower-1")
        rows = b"email,name,ticket_type\na@example.test,A,Balcony\nb@example.test,B,General\n"
        status, _, imported = upload("POST", self.manage + "/attendees/import", self.owner, rows)
        self.assertEqual((status, imported["imported"], [e["row"] for e in imported["errors"]]), (200, 1, [1]))
        attendees = self.client.expect(200, "GET", self.manage + "/attendees", token=self.owner)["items"]
        keyed = {row["ticket_type_id"]: row for row in attendees}
        self.assertEqual(keyed[kind]["seat"], "Lower-1")
        self.assertIsNone(keyed[general["id"]]["seat"])
        self.assertEqual([keyed[general["id"]][field] for field in ("price_paid_cents", "fee_cents", "tax_cents")],
                         [0, 0, 0])
        contents = self.client.expect(200, "GET", self.manage + "/attendees.csv", token=self.owner)
        reader = csv.DictReader(io.StringIO(contents.decode()))
        self.assertEqual(reader.fieldnames[reader.fieldnames.index("ticket_type") + 1], "seat")
        self.assertEqual({row["ticket_type"]: row["seat"] for row in reader}, {"Balcony": "Lower-1", "General": ""})
