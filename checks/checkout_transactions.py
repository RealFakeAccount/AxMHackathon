"""Exercise checkout transaction boundaries in the disposable rehearsal database."""
import json
import os
import secrets
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Barrier
from unittest.mock import patch

from app import commerce, create_app, inventory, webhooks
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

    def ticket_type(self, name, quantity, price=0):
        return self.create(self.manage + "/ticket-types", {"name": name, "quantity": quantity,
                                                           "price_cents": price})["ticket_type"]["id"]

    def publish(self):
        self.assertEqual(self.client.post(self.manage + "/publish", headers=self.headers).status_code, 200)

    def publish_type(self, price):
        kind = self.ticket_type("Standard", 2, price)
        self.publish()
        return kind

    def basket(self, lines, key, client=None):
        items = [{"ticket_type_id": kind, "quantity": quantity} for kind, quantity in lines]
        return (client or self.client).post(self.event + "/orders", json={"items": items},
                                            headers={**self.headers, "Idempotency-Key": key})

    def order(self, kind, quantity, key):
        return self.basket([(kind, quantity)], key)

    def wait_for_row_lock(self, conn, waiting_pid):
        timeout = time.monotonic() + 3
        while time.monotonic() < timeout:
            if conn.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s)) AS blocked",
                            (waiting_pid,)).fetchone()["blocked"]:
                return
            time.sleep(.01)
        self.fail("Request did not block on the fixture's row lock")

    def hold_past_deadline(self, conn, waiting_pid, closes_at):
        self.wait_for_row_lock(conn, waiting_pid)
        seconds = conn.execute(
            "SELECT extract(epoch FROM %s::timestamptz - clock_timestamp())::float8 AS seconds_left",
            (closes_at,)).fetchone()["seconds_left"]
        self.assertGreater(seconds, 0, "Request reached the lock after the deadline")
        time.sleep(seconds + .03)

    def test_seat_map_only_locks_the_event_for_a_valid_page_with_due_holds(self):
        kind = self.create(self.manage + "/ticket-types", {"name": "Balcony", "price_cents": 100,
                                                            "seats": ["B-3"]})["ticket_type"]["id"]
        seat_map = self.event + "/ticket-types/" + kind + "/seats"
        event_id = self.event.rsplit("/", 1)[-1]
        self.assertEqual(self.client.get(seat_map + "?limit=0").status_code, 404)
        self.publish()
        reader = create_app()
        readers = Queue()

        @reader.before_request
        def record_backend():
            readers.put(db().info.backend_pid)

        with ThreadPoolExecutor(max_workers=1) as executor:
            with connection() as holder:
                holder.execute("SELECT id FROM events WHERE id=%s FOR UPDATE", (event_id,))
                reply = executor.submit(reader.test_client().get, seat_map).result(timeout=3)
                readers.get(timeout=1)
                self.assertEqual(reply.status_code, 200, reply.json)
                self.assertEqual(reply.json["items"], [{"label": "B-3", "status": "available"}])

            with patch.dict(os.environ, ORDER_HOLD_SECONDS="2"):
                held = self.client.post(self.event + "/orders", headers={**self.headers, "Idempotency-Key": "seat"},
                                        json={"items": [{"ticket_type_id": kind, "seats": ["B-3"]}]})
            self.assertEqual(held.status_code, 201, held.json)
            self.assertEqual(self.client.post(self.event + "/ticket-types/" + kind + "/waitlist",
                                              headers=self.headers).status_code, 201)
            expires_at = held.json["order"]["expires_at"]
            with connection() as holder:
                holder.execute("SELECT id FROM events WHERE id=%s FOR UPDATE", (event_id,))
                # Keep the sweeper off this event while the hold becomes due.
                holder.execute("SELECT pg_sleep(GREATEST(0,extract(epoch FROM %s::timestamptz - clock_timestamp())) + .05)",
                               (expires_at,))
                for query in ("?limit=0", "?cursor=bad"):
                    bad = executor.submit(reader.test_client().get, seat_map + query).result(timeout=3)
                    readers.get(timeout=1)
                    self.assertEqual((bad.status_code, bad.json["error"]["code"]), (400, "validation_error"))
                pending = executor.submit(reader.test_client().get, seat_map)
                self.wait_for_row_lock(holder, readers.get(timeout=2))
            page = pending.result(timeout=4)
        self.assertEqual(page.status_code, 200, page.json)
        self.assertEqual(page.json["items"], [{"label": "B-3", "status": "held"}])
        orders = self.client.get("/api/me/orders", headers=self.headers).json["items"]
        self.assertCountEqual([o["status"] for o in orders], ["expired", "pending"])

    def test_staging_requires_eight_complete_baskets_of_each_type(self):
        adult = self.ticket_type("Adult", 200)
        youth = self.ticket_type("Youth", 16)
        self.publish()
        lines = [(adult, 1), (youth, 1), (youth, 1)]
        with patch.object(inventory, "stage_free_order", wraps=inventory.stage_free_order) as stage:
            over_limit = self.basket([(adult, 6), (adult, 5)], secrets.token_hex(12))
            self.assertEqual(over_limit.status_code, 400)
            self.assertEqual(over_limit.json["error"]["code"], "max_per_order_exceeded")
            stage.assert_not_called()
            plentiful = self.basket(lines, secrets.token_hex(12))
            self.assertEqual(plentiful.status_code, 201, plentiful.json)
            stage.assert_called_once()
            stage.reset_mock()
            scarce = self.basket(lines, secrets.token_hex(12))
            self.assertEqual(scarce.status_code, 201, scarce.json)
            self.assertEqual(len(scarce.json["tickets"]), 3)
            stage.assert_not_called()

    def test_large_free_baskets_reserve_first_and_replay(self):
        kinds = [self.ticket_type(f"Section {i}", 200) for i in range(11)]
        self.publish()
        hundred = [(kind, 10) for kind in kinds[:10]]
        with patch.object(inventory, "stage_free_order", wraps=inventory.stage_free_order) as stage:
            key = secrets.token_hex(12)
            first = self.basket(hundred, key)
            self.assertEqual(first.status_code, 201, first.json)
            self.assertEqual(len(first.json["tickets"]), 100)
            replay = self.basket(reversed(hundred), key)
            self.assertEqual((replay.status_code, replay.data), (201, first.data))
            stage.assert_called_once()
            stage.reset_mock()

            larger_key = secrets.token_hex(12)
            over_type_limit = self.basket(hundred + [(kinds[0], 1)], larger_key)
            self.assertEqual(over_type_limit.status_code, 400, over_type_limit.json)
            self.assertEqual(over_type_limit.json["error"]["code"], "max_per_order_exceeded")
            valid = hundred + [(kinds[10], 1)]
            larger = self.basket(valid, larger_key)
            self.assertEqual(larger.status_code, 201, larger.json)
            self.assertCountEqual([ticket["ticket_type_id"] for ticket in larger.json["tickets"]],
                                  [kind for kind, quantity in valid for _ in range(quantity)])
            replay = self.basket(reversed(valid), larger_key)
            self.assertEqual((replay.status_code, replay.data), (201, larger.data))
            stage.assert_not_called()

    def test_staged_order_paid_webhook_scope_and_replay(self):
        teams = self.org + "/teams"
        root = self.create(teams, {"name": "North"})["team"]["id"]
        child = self.create(teams, {"name": "Music", "parent_team_id": root})["team"]["id"]
        sibling = self.create(teams, {"name": "South"})["team"]["id"]
        assigned = self.client.patch(self.manage, headers=self.headers, json={"team_id": child})
        self.assertEqual(assigned.status_code, 200, assigned.json)
        kind = self.ticket_type("Free admission", 80)
        self.publish()

        def subscribe(headers):
            with patch.object(webhooks, "_destination"):
                hook = self.client.post(self.org + "/webhooks", headers=headers, json={
                    "url": "https://fixture.example.test/receive", "events": ["order.paid"],
                })
            self.assertEqual(hook.status_code, 201, hook.json)
            return hook.json["webhook"]["id"]

        def lead_subscription(team_id, *, remove=False):
            email = secrets.token_hex(12) + "@example.test"
            account = self.create("/api/auth/register", {
                "name": "Lead", "email": email, "password": secrets.token_urlsafe(24),
            })
            self.create(self.org + "/members", {"email": email, "role": "staff"})
            members = f"{teams}/{team_id}/members"
            user_id = account["user"]["id"]
            self.create(members, {"user_id": user_id, "role": "lead"})
            hook_id = subscribe({"Authorization": "Bearer " + account["token"]})
            if remove:
                self.assertEqual(self.client.delete(f"{members}/{user_id}", headers=self.headers).status_code, 204)
            return hook_id

        owner = subscribe(self.headers)
        ancestor = lead_subscription(root)
        outside = lead_subscription(sibling)
        dormant = lead_subscription(root, remove=True)

        def jobs():
            with connection() as conn:
                return conn.execute("""SELECT id,webhook_id,event_id,payload FROM webhook_jobs
                                       WHERE webhook_id=ANY(%s) ORDER BY webhook_id,id""",
                                    ([owner, ancestor, outside, dormant],)).fetchall()

        key = secrets.token_hex(12)
        with patch.object(inventory, "stage_free_order", wraps=inventory.stage_free_order) as stage:
            first = self.order(kind, 2, key)
            self.assertEqual(first.status_code, 201, first.json)
            stage.assert_called_once()
            original_jobs = jobs()
            self.assertCountEqual([job["webhook_id"] for job in original_jobs], [owner, ancestor])
            self.assertEqual(len({job["payload"] for job in original_jobs}), 1)
            for job in original_jobs:
                message = json.loads(job["payload"])
                self.assertEqual(message["id"], job["event_id"])
                self.assertEqual(message["type"], "order.paid")
                self.assertEqual(message["data"], {"order": first.json["order"]})
            replay = self.order(kind, 2, key)
            self.assertEqual(replay.status_code, 201, replay.json)
            self.assertEqual(replay.data, first.data)
            stage.assert_called_once()
        self.assertEqual(jobs(), original_jobs)

    def test_unpaid_hold_on_another_type_disables_staging_until_paid(self):
        free = self.ticket_type("Free", 80)
        charged = self.ticket_type("Charged", 80, price=100)
        self.publish()
        with patch.object(inventory, "stage_free_order", wraps=inventory.stage_free_order) as stage:
            hold = self.order(charged, 1, secrets.token_hex(12))
            self.assertEqual(hold.status_code, 201, hold.json)
            self.assertEqual(hold.json["order"]["status"], "pending")
            during_hold = self.order(free, 1, secrets.token_hex(12))
            self.assertEqual(during_hold.status_code, 201, during_hold.json)
            stage.assert_not_called()
            payment = self.client.post("/api/orders/" + hold.json["order"]["id"] + "/pay", headers=self.headers,
                                       json={"card_number": "4242424242424242"})
            self.assertEqual(payment.status_code, 200, payment.json)
            after_payment = self.order(free, 1, secrets.token_hex(12))
            self.assertEqual(after_payment.status_code, 201, after_payment.json)
            stage.assert_called_once()
            stage.reset_mock()
            mixed = self.basket([(free, 1), (charged, 1)], secrets.token_hex(12))
            self.assertEqual(mixed.status_code, 201, mixed.json)
            self.assertEqual(mixed.json["order"]["status"], "pending")
            stage.assert_not_called()

    def test_plentiful_free_receipt_replays_original_bytes(self):
        kind = self.ticket_type("Free", 40)
        self.publish()
        key = secrets.token_hex(12)
        with patch.object(inventory, "stage_free_order", wraps=inventory.stage_free_order) as stage:
            original = self.order(kind, 2, key)
            self.assertEqual(original.status_code, 201, original.json)
            stage.assert_called_once()
            scanned, refunded = original.json["tickets"]
            self.assertEqual(self.client.post(self.manage + "/check-in", headers=self.headers,
                                              json={"code": scanned["code"]}).status_code, 200)
            order_id = original.json["order"]["id"]
            refund = self.client.post(f"{self.org}/orders/{order_id}/refunds",
                                      headers={**self.headers, "Idempotency-Key": secrets.token_hex(12)},
                                      json={"ticket_ids": [refunded["id"]]})
            self.assertEqual(refund.status_code, 201, refund.json)
            replay = self.basket([(kind, 1), (kind, 1)], key)
            self.assertEqual(replay.status_code, 201, replay.json)
            self.assertEqual(replay.data, original.data)
            stage.assert_called_once()

    def test_overlapping_staged_orders_commit_whole_baskets(self):
        adult = self.ticket_type("Adult", 36)
        youth = self.ticket_type("Youth", 8)
        self.publish()
        keys = [secrets.token_hex(12) for _ in range(9)]
        staged = Barrier(len(keys), timeout=6)
        allocate = commerce.allocate_staged_order

        def allocate_together(*args, **kwargs):
            # All nine transactions have prepared tickets. Eight baskets fit.
            staged.wait()
            return allocate(*args, **kwargs)

        def buy(i):
            lines = [(adult, 2), (youth, 1)]
            return self.basket(lines if i % 2 else reversed(lines), keys[i], self.app.test_client())

        with patch.object(commerce, "allocate_staged_order", side_effect=allocate_together), \
             ThreadPoolExecutor(max_workers=len(keys)) as pool:
            replies = list(pool.map(buy, range(len(keys))))
        self.assertCountEqual([reply.status_code for reply in replies], [201] * 8 + [409])
        loser = next(i for i, reply in enumerate(replies) if reply.status_code == 409)
        self.assertEqual(replies[loser].json["error"]["code"], "sold_out")
        remaining = self.client.get(self.event).json["ticket_types"]
        self.assertEqual({t["id"]: t["remaining"] for t in remaining}, {adult: 20, youth: 0})
        orders = self.client.get("/api/me/orders", headers=self.headers).json["items"]
        tickets = self.client.get("/api/me/tickets?limit=100", headers=self.headers).json["items"]
        self.assertEqual(len(orders), 8)
        self.assertCountEqual([t["ticket_type_id"] for t in tickets], [adult] * 16 + [youth] * 8)
        updated = self.client.patch(self.manage + "/ticket-types/" + youth, headers=self.headers,
                                    json={"quantity": 9})
        self.assertEqual(updated.status_code, 200, updated.json)
        retried = buy(loser)
        self.assertEqual(retried.status_code, 201, retried.json)
        self.assertEqual(len(retried.json["tickets"]), 3)

    def test_staged_order_rechecks_sale_deadline_after_waiting_for_stock(self):
        kind = self.ticket_type("Free", 80)
        self.publish()
        key = secrets.token_hex(16)
        allocator_pids = Queue()
        allocate = commerce.allocate_staged_order

        def observed_allocation(conn, *args, **kwargs):
            allocator_pids.put(conn.info.backend_pid)
            return allocate(conn, *args, **kwargs)

        with connection() as setup:
            closes_at = setup.execute("""
                UPDATE ticket_types SET sales_end=clock_timestamp()+interval '2 seconds'
                WHERE id=%s RETURNING sales_end
            """, (kind,)).fetchone()["sales_end"]
        with patch.object(commerce, "allocate_staged_order", side_effect=observed_allocation), \
             ThreadPoolExecutor(max_workers=1) as pool:
            with connection() as holder:
                # Ticket inserts can take foreign-key locks while this lock holds the final allocation.
                holder.execute("SELECT id FROM ticket_types WHERE id=%s FOR NO KEY UPDATE", (kind,))
                purchase = pool.submit(self.basket, [(kind, 1)], key, self.app.test_client())
                self.hold_past_deadline(holder, allocator_pids.get(timeout=3), closes_at)
            reply = purchase.result(timeout=4)
        self.assertEqual(reply.status_code, 409, reply.json)
        self.assertEqual(reply.json["error"]["code"], "sales_closed")
        self.assertEqual(self.client.get(self.event).json["ticket_types"][0]["remaining"], 80)
        self.assertEqual(self.client.get("/api/me/orders", headers=self.headers).json["items"], [])
        self.assertEqual(self.client.get("/api/me/tickets", headers=self.headers).json["items"], [])
        with connection() as observer:
            self.assertIsNone(observer.execute("SELECT 1 FROM idempotency WHERE operation='order' AND key=%s",
                                               (key,)).fetchone())

    def test_free_stock_hint_is_rechecked_after_catalog_commit(self):
        kind = self.ticket_type("Initially free", 80)
        self.publish()
        shared_pids = Queue()
        public_event = commerce.public_event

        def observed_event(conn, event_id, *, lock=None):
            if lock == "shared":
                shared_pids.put(conn.info.backend_pid)
            return public_event(conn, event_id, lock=lock)

        with patch.object(commerce, "public_event", side_effect=observed_event), \
             patch.object(inventory, "stage_free_order", wraps=inventory.stage_free_order) as stage, \
             ThreadPoolExecutor(max_workers=1) as pool:
            with connection() as editor:
                editor.execute("""SELECT e.id FROM events e JOIN ticket_types t ON t.event_id=e.id
                                    WHERE t.id=%s FOR UPDATE OF e""", (kind,))
                editor.execute("UPDATE ticket_types SET price_cents=125 WHERE id=%s", (kind,))
                purchase = pool.submit(self.basket, [(kind, 2)], secrets.token_hex(12), self.app.test_client())
                self.wait_for_row_lock(editor, shared_pids.get(timeout=3))
            reply = purchase.result(timeout=4)
            stage.assert_not_called()
        self.assertEqual(reply.status_code, 201, reply.json)
        self.assertEqual((reply.json["order"]["status"], reply.json["order"]["total_cents"]), ("pending", 250))
        self.assertEqual(reply.json["tickets"], [])
        self.assertEqual(self.client.get(self.event).json["ticket_types"][0]["remaining"], 78)

    def test_invalid_duplicate_quantity_is_bounded_before_fingerprinting(self):
        kind = self.publish_type(0)
        key = secrets.token_hex(12)

        def lines(first, second):
            return [{"ticket_type_id": kind, "quantity": q} for q in (first, second)]

        self.assertEqual(commerce.normalize_items(lines(900, 100)), ({kind: 1000}, {}))
        self.assertEqual(commerce.normalize_items(lines(900, 900)), ({kind: 1001}, {}))
        failed = self.basket([(kind, 900), (kind, 900)], key)
        self.assertEqual(failed.status_code, 400, failed.json)
        self.assertEqual(failed.json["error"]["code"], "max_per_order_exceeded")
        retried = self.order(kind, 1, key)
        self.assertEqual(retried.status_code, 201, retried.json)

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
                self.hold_past_deadline(holder, payer_pid.get(timeout=3), pending.json["order"]["expires_at"])
            response = result.result(timeout=4)
        self.assertEqual(response.status_code, 409, response.json)
        self.assertEqual(response.json["error"]["code"], "invalid_order_state")
        detail = self.client.get(path, headers=self.headers).json
        self.assertEqual((detail["order"]["status"], detail["tickets"]), ("expired", []))
        self.assertEqual(self.client.get(self.org + "/ledger", headers=self.headers).json["items"], [])


if __name__ == "__main__":
    unittest.main()
