"""Verify cancellation recipients, refund payloads, and skipped receipt work."""
import json
import secrets
import unittest
from unittest.mock import patch

from app import inventory
from app.db import connection


class CancellationDelivery(unittest.TestCase):
    def test_refunds_follow_eligible_subscriptions(self):
        for interested in (False, True):
            with self.subTest(eligible_refund_hooks=interested), connection() as conn, conn.transaction(force_rollback=True):
                self.check_cancellation(conn, interested)

    def check_cancellation(self, conn, interested):
        def new_id(table_sql, params):
            return conn.execute(table_sql + " RETURNING id", params).fetchone()["id"]

        def staff():
            user = new_id("INSERT INTO users(email,name,password_hash) VALUES (%s,'Buyer','fixture')",
                          (secrets.token_hex(12) + "@example.test",))
            conn.execute("INSERT INTO memberships(org_id,user_id,role) VALUES (%s,%s,'staff')", (org, user))
            return user

        def subscribe(lead, kinds):
            return new_id("""INSERT INTO webhooks(org_id,url,events,secret,lead_user_id)
                             VALUES (%s,'https://fixture.example.test',%s,'fixture',%s)""", (org, kinds, lead))

        org = new_id("INSERT INTO orgs(name,slug) VALUES ('Venue',%s)", (secrets.token_hex(12),))
        main, sibling = [new_id("INSERT INTO teams(org_id,name) VALUES (%s,%s)", (org, name))
                         for name in ("Hall", "Studio")]
        lead, dormant = staff(), staff()
        conn.execute("INSERT INTO team_memberships(org_id,team_id,user_id,role) VALUES (%s,%s,%s,'lead')",
                     (org, main if interested else sibling, lead))
        both = ["order.refunded", "event.cancelled"]
        owner_hook = subscribe(None, both if interested else ["event.cancelled"])
        lead_hook = subscribe(lead, both)
        subscribe(dormant, both)
        event = conn.execute("""INSERT INTO events(org_id,team_id,title,timezone,starts_at_local,ends_at_local,
                                starts_at,ends_at,status) VALUES (%s,%s,'Show','UTC','2099-01-01','2099-01-02',
                                '2099-01-01','2099-01-02','published') RETURNING *""", (org, main)).fetchone()
        ticket_type = new_id("INSERT INTO ticket_types(event_id,name,quantity,price_cents) VALUES (%s,'Seat',2,100)",
                             (event["id"],))
        items = [{"ticket_type_id": ticket_type, "quantity": 1, "price_cents": 100}]
        order_ids = set()
        for buyer in (lead, dormant):
            order_id = inventory.new_order(conn, event, buyer, items)["id"]
            conn.execute("UPDATE orders SET status='paid', card_last4='4242' WHERE id=%s", (order_id,))
            inventory.issue_tickets(conn, event, inventory.read_order(conn, order_id))
            order_ids.add(order_id)

        with patch.object(inventory, "cancellation_recipients", wraps=inventory.cancellation_recipients) as recipients, \
             patch.object(inventory, "_refund_messages", wraps=inventory._refund_messages) as messages:
            inventory.cancel_event(conn, event)
        recipients.assert_called_once_with(conn, org, event["id"])
        self.assertEqual(messages.call_count, int(interested))
        refunds = conn.execute("SELECT * FROM refunds WHERE order_id=ANY(%s)", (list(order_ids),)).fetchall()
        self.assertEqual({r["order_id"] for r in refunds}, order_ids)
        rows = conn.execute("""SELECT j.webhook_id,j.event_id,j.payload FROM webhook_jobs j
                               JOIN webhooks h ON j.webhook_id=h.id WHERE h.org_id=%s""", (org,)).fetchall()
        recipients_by_event = {}
        for row in rows:
            message = json.loads(row["payload"])
            self.assertEqual(message["id"], row["event_id"])
            if message["type"] == "order.refunded":
                order, refund = message["data"]["order"], message["data"]["refund"]
                self.assertEqual(order["status"], "refunded")
                self.assertEqual(order["items"], items)
                self.assertEqual(order["id"], refund["order_id"])
                self.assertEqual(refund["amount_cents"], 100)
                key = refund["id"]
            else:
                self.assertEqual(message["type"], "event.cancelled")
                self.assertEqual(message["data"]["event"]["status"], "cancelled")
                key = event["id"]
            payload, hook_ids = recipients_by_event.setdefault(key, (row["payload"], []))
            self.assertEqual(payload, row["payload"])
            hook_ids.append(row["webhook_id"])
        expected_events = {event["id"]} | ({r["id"] for r in refunds} if interested else set())
        self.assertEqual(set(recipients_by_event), expected_events)
        for _, recipients in recipients_by_event.values():
            self.assertCountEqual(recipients, [owner_hook, lead_hook] if interested else [owner_hook])


if __name__ == "__main__":
    unittest.main()
