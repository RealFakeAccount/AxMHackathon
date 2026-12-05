"""Exercise checkout transaction boundaries in the disposable rehearsal database."""
import os
import secrets
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from unittest.mock import patch

from app import commerce, create_app, inventory
from app.db import connection, db


class CheckoutTransactions(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.client = self.app.test_client()
        self.headers = {}
        slug = secrets.token_hex(12)
        registration = self.create("/api/auth/register", {
            "name": "Checkout fixture", "email": slug + "@example.test", "password": secrets.token_urlsafe(24),
        })
        self.headers["Authorization"] = "Bearer " + registration["token"]
        org = self.create("/api/orgs", {"name": "Checkout fixture", "slug": slug})["org"]["id"]
        self.org = "/api/orgs/" + org
        event = self.create(self.org + "/events", {
            "title": "Checkout fixture", "description": "", "timezone": "UTC",
            "starts_at_local": "2099-07-01T12:00:00", "ends_at_local": "2099-07-01T13:00:00",
        })["event"]["id"]
        self.event = "/api/events/" + event
        self.manage = self.org + "/events/" + event

    def create(self, path, body):
        response = self.client.post(path, headers=self.headers, json=body)
        self.assertEqual(response.status_code, 201, response.json)
        return response.json

    def publish_type(self, price):
        kind = self.create(self.manage + "/ticket-types", {"name": "Standard", "quantity": 2,
                                                           "price_cents": price})["ticket_type"]["id"]
        self.assertEqual(self.client.post(self.manage + "/publish", headers=self.headers).status_code, 200)
        return kind

    def order(self, kind, quantity, key):
        return self.client.post(self.event + "/orders", headers={**self.headers, "Idempotency-Key": key},
                                json={"items": [{"ticket_type_id": kind, "quantity": quantity}]})

    def test_receipt_read_failure_rolls_back_order_and_key(self):
        kind = self.publish_type(0)
        key = secrets.token_hex(16)
        with self.assertLogs(self.app.logger, level="ERROR"), \
                patch.object(inventory, "issued_ticket_rows", side_effect=RuntimeError("fixture read failure")):
            self.assertEqual(self.order(kind, 1, key).status_code, 500)
        self.assertEqual(self.client.get("/api/me/orders", headers=self.headers).json["items"], [])
        self.assertEqual(self.client.get("/api/me/tickets", headers=self.headers).json["items"], [])
        self.assertEqual(self.client.get(self.event).json["ticket_types"][0]["remaining"], 2)
        retried = self.order(kind, 2, key)
        self.assertEqual(retried.status_code, 201, retried.json)
        self.assertEqual(len(retried.json["tickets"]), 2)

    def test_logout_during_payment_validation_preserves_the_hold(self):
        kind = self.publish_type(100)
        pending = self.order(kind, 1, secrets.token_hex(16))
        self.assertEqual(pending.status_code, 201, pending.json)
        order_id = pending.json["order"]["id"]
        logout_app = create_app()
        read_body = commerce.body

        @logout_app.before_request
        def bound_logout_wait():
            db().execute("SET LOCAL lock_timeout = '2s'")

        def logout_after_input(*args):
            values = read_body(*args)
            with logout_app.test_client() as client:
                self.assertEqual(client.post("/api/auth/logout", headers=self.headers).status_code, 204)
            return values

        with patch.object(commerce, "body", side_effect=logout_after_input):
            result = self.client.post("/api/orders/" + order_id + "/pay", headers=self.headers,
                                      json={"card_number": "4242424242424242"})
        self.assertEqual(result.status_code, 401, result.json)
        self.assertEqual(self.client.get("/api/me", headers=self.headers).status_code, 401)
        with connection() as conn:
            order = inventory.read_order(conn, order_id)
            self.assertEqual((order["status"], order["card_last4"]), ("pending", None))
            self.assertIsNone(conn.execute("SELECT 1 FROM tickets WHERE order_id=%s", (order_id,)).fetchone())
            self.assertIsNone(conn.execute("SELECT 1 FROM ledger WHERE order_id=%s", (order_id,)).fetchone())

    def test_payment_rechecks_expiry_after_wait_for_order_lock(self):
        payer_pid = Queue()
        payer = create_app()
        # A separate app handles the single payment so we can observe its actual backend.
        payer.before_request(lambda: payer_pid.put(db().info.backend_pid))
        kind = self.publish_type(100)
        with patch.dict(os.environ, ORDER_HOLD_SECONDS="2"):
            pending = self.order(kind, 1, secrets.token_hex(16))
        self.assertEqual(pending.status_code, 201, pending.json)
        order_id = pending.json["order"]["id"]
        path = "/api/orders/" + order_id
        with ThreadPoolExecutor(max_workers=1) as executor:
            with connection() as holder:
                holder.execute("SELECT id FROM orders WHERE id=%s FOR UPDATE", (order_id,))
                result = executor.submit(payer.test_client().post, path + "/pay", headers=self.headers,
                                         json={"card_number": "4242424242424242"})
                pid = payer_pid.get(timeout=3)
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    state = holder.execute("""
                        SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s)) AS blocked,
                               extract(epoch FROM expires_at - clock_timestamp())::float8 AS seconds_left
                        FROM orders WHERE id=%s
                    """, (pid, order_id)).fetchone()
                    if state["blocked"]:
                        self.assertGreater(state["seconds_left"], 0, "The payment reached the row after expiry")
                        time.sleep(state["seconds_left"] + .03)
                        break
                    time.sleep(.01)
                else:
                    self.fail("The payment did not wait on the fixture order row")
            response = result.result(timeout=4)
        self.assertEqual(response.status_code, 409, response.json)
        self.assertEqual(response.json["error"]["code"], "invalid_order_state")
        detail = self.client.get(path, headers=self.headers).json
        self.assertEqual((detail["order"]["status"], detail["tickets"]), ("expired", []))
        self.assertEqual(self.client.get(self.org + "/ledger", headers=self.headers).json["items"], [])


if __name__ == "__main__":
    unittest.main()
