"""Check authorization at commit on the disposable rehearsal database."""
import secrets
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from queue import Queue
from threading import Barrier
from unittest.mock import patch

from flask import after_this_request
from PIL import Image
from psycopg.errors import LockNotAvailable

from app import attendees, catalog, commerce, create_app, identity, teams, webhooks
from app.common import lock_org, member
from app.team_access import access_for_write
from app.db import connection, db


EVENT = {"title": "Concert", "description": "", "timezone": "UTC",
         "starts_at_local": "2099-01-01T12:00:00", "ends_at_local": "2099-01-01T13:00:00"}
TICKET = {"name": "Standard", "quantity": 2, "price_cents": 100}


class PrivilegedWrites(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.app.testing = True
        self.client = self.app.test_client()
        self.admin = {}
        for name in ("Admin", "Operator"):
            user = self.call("POST", "/api/auth/register", 201, {
                "name": name, "email": secrets.token_hex(12) + "@example.test",
                "password": secrets.token_urlsafe(24),
            })
            headers = {"Authorization": "Bearer " + user["token"]}
            if name == "Admin":
                self.admin = headers
            else:
                self.actor = headers
                self.user = user["user"]
        self.org_id = self.call("POST", "/api/orgs", 201, {"name": "Venue", "slug": secrets.token_hex(8)})["org"]["id"]
        self.org = "/api/orgs/" + self.org_id
        self.events = self.org + "/events"
        event = self.call("POST", self.events, 201, EVENT)["event"]["id"]
        self.event = self.events + "/" + event
        self.public = "/api/events/" + event
        self.types = self.event + "/ticket-types"
        self.kind = self.call("POST", self.types, 201, TICKET)["ticket_type"]["id"]
        self.members = self.org + "/members"
        self.member = self.members + "/" + self.user["id"]

    def call(self, method, path, status, data=None, headers=None):
        # A role change made inside a request must use its own connection and commit.
        payload = {"data": {"file": (BytesIO(data), "cover.png")}} if isinstance(data, bytes) else {"json": data}
        with self.app.app_context():
            reply = self.client.open(path, method=method, headers=headers or self.admin, **payload)
            self.assertEqual(reply.status_code, status, reply.get_json(silent=True))
            return reply.get_json(silent=True)

    def add(self, role):
        self.call("POST", self.members, 201, {"email": self.user["email"], "role": role})

    def role(self, role):
        self.call("PATCH", self.member, 200, {"role": role})

    def remove(self):
        self.call("DELETE", self.member, 204)

    def write(self, module, method, path, status, data=None, *, before=None, key=None, parser=None):
        """Place a membership change at the validation boundary, or inspect the successful write lock."""
        parser = parser or ("no_body" if data is None else "body")
        read = getattr(module, parser)

        def checked_input(*args):
            values = read(*args)
            if before:
                before()
            if status < 400:
                @after_this_request
                def check_lock(response):
                    # Other authorized writers can share it; role changes must wait through commit.
                    with connection() as observer:
                        observer.execute("SELECT id FROM orgs WHERE id=%s FOR SHARE NOWAIT", (self.org_id,))
                    with self.assertRaises(LockNotAvailable), connection() as observer:
                        observer.execute("SELECT id FROM orgs WHERE id=%s FOR NO KEY UPDATE NOWAIT", (self.org_id,))
                    return response
            return values

        headers = dict(self.actor)
        if key:
            headers["Idempotency-Key"] = key
        with patch.object(module, parser, side_effect=checked_input) as validated:
            result = self.call(method, path, status, data, headers)
        validated.assert_called_once()
        return result

    def catalog_state(self):
        events = self.call("GET", self.events, 200)["items"]
        return [self.call("GET", self.events + "/" + e["id"], 200) for e in events]

    def tracked_client(self):
        app = create_app()
        app.testing = True
        pids = Queue()
        app.before_request(lambda: pids.put(db().info.backend_pid))
        return app.test_client(), pids

    def wait_for_blocked_request(self, observer, pid, *, blocked_by=None):
        blocker_pid = blocked_by if blocked_by is not None else observer.info.backend_pid
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if observer.execute("SELECT %s = ANY(pg_blocking_pids(%s)) AS waiting",
                                (blocker_pid, pid)).fetchone()["waiting"]:
                return
            time.sleep(0.01)
        self.fail("Expected the pending request to wait for the current transaction")

    def test_waiting_write_guard_sees_committed_demotion(self):
        self.add("owner")
        membership = (self.org_id, self.user["id"])
        with connection() as reader, ThreadPoolExecutor(max_workers=1) as pool:
            def read_scope():
                with self.app.test_request_context(headers=self.actor):
                    return access_for_write(reader, self.org_id)

            with connection() as changer:
                lock_org(changer, self.org_id)
                changer.execute("UPDATE memberships SET role='staff' WHERE org_id=%s AND user_id=%s", membership)
                self.assertEqual(member(reader, *membership), "owner")
                reader_pid = reader.info.backend_pid
                scope = pool.submit(read_scope)
                self.wait_for_blocked_request(changer, reader_pid)
            self.assertEqual(scope.result(timeout=5).role, "staff")

    def test_two_authorized_owners_demoting_each_other(self):
        self.add("owner")
        admin_id = self.call("GET", "/api/me", 200)["user"]["id"]
        actor_id = self.user["id"]
        both_owners = Barrier(2, timeout=5)

        def contested_lock(conn, org_id):
            # Both requests have passed the owner check before either can take
            # the real PostgreSQL lock and commit its change.
            both_owners.wait()
            lock_org(conn, org_id)

        with patch.object(identity, "lock_org", side_effect=contested_lock), ThreadPoolExecutor(2) as pool:
            futures = [
                pool.submit(self.app.test_client().patch, f"{self.members}/{target}",
                            headers=headers, json={"role": "staff"})
                for target, headers in ((actor_id, self.admin), (admin_id, self.actor))
            ]
            replies = [future.result(timeout=8) for future in futures]
        self.assertCountEqual([reply.status_code for reply in replies], [200, 409])
        changed = next(reply.json for reply in replies if reply.status_code == 200)
        rejected = next(reply.json for reply in replies if reply.status_code == 409)
        self.assertEqual(rejected["error"]["code"], "last_owner")
        self.assertEqual(changed["role"], "staff")
        demoted = actor_id if replies[0].status_code == 200 else admin_id
        self.assertEqual(changed["user"]["id"], demoted)
        roster = self.call("GET", self.members, 200)["items"]
        roles = {item["user"]["id"]: item["role"] for item in roster}
        self.assertEqual(roles, {uid: "staff" if uid == demoted else "owner" for uid in (actor_id, admin_id)})

    def test_pending_owner_grant_rechecks_demoted_caller(self):
        self.add("owner")
        client, pids = self.tracked_client()
        with ThreadPoolExecutor(1) as pool:
            with connection() as changer:
                lock_org(changer, self.org_id)
                grant = pool.submit(client.patch, self.member, headers=self.actor, json={"role": "owner"})
                self.wait_for_blocked_request(changer, pids.get(timeout=5))
                changer.execute("UPDATE memberships SET role='staff' WHERE org_id=%s AND user_id=%s",
                               (self.org_id, self.user["id"]))
            reply = grant.result(timeout=5)
        self.assertEqual(reply.status_code, 403)
        self.assertEqual(reply.json["error"]["code"], "forbidden")
        with connection() as observer:
            self.assertEqual(member(observer, self.org_id, self.user["id"]), "staff")

    def test_pending_permission_edits_recheck_session_after_logout(self):
        self.add("owner")
        team = self.call("POST", self.org + "/teams", 201, {"name": "Music"})["team"]["id"]
        team_members = f"{self.org}/teams/{team}/members"
        client, pids = self.tracked_client()
        with ThreadPoolExecutor(max_workers=1) as pool:
            for method, path, data, headers in (
                ("POST", team_members, {"user_id": self.user["id"], "role": "lead"}, self.actor),
                ("PATCH", self.member, {"role": "staff"}, self.admin),
            ):
                with self.subTest(path=path):
                    with connection() as blocker:
                        lock_org(blocker, self.org_id)
                        pending = pool.submit(client.open, path, method=method, json=data, headers=headers)
                        self.wait_for_blocked_request(blocker, pids.get(timeout=5))
                        self.call("POST", "/api/auth/logout", 204, headers=headers)
                    reply = pending.result(timeout=5)
                    self.assertEqual(reply.status_code, 401)
                    self.assertEqual(reply.json["error"]["code"], "unauthenticated")
        with connection() as observer:
            self.assertIsNone(observer.execute("SELECT 1 FROM team_memberships WHERE team_id=%s", (team,)).fetchone())
            self.assertEqual(member(observer, self.org_id, self.user["id"]), "owner")

    def test_logout_waits_for_authorized_team_grant(self):
        self.add("staff")
        team = self.call("POST", self.org + "/teams", 201, {"name": "Music"})["team"]["id"]
        path = f"{self.org}/teams/{team}/members"
        client, pids = self.tracked_client()
        read = teams.body
        logout = None
        with ThreadPoolExecutor(max_workers=1) as pool:
            def grant_body(*args):
                @after_this_request
                def start_logout(reply):
                    nonlocal logout
                    logout = pool.submit(client.post, "/api/auth/logout", headers=self.admin)
                    self.wait_for_blocked_request(db(), pids.get(timeout=5))
                    return reply
                return read(*args)

            with patch.object(teams, "body", side_effect=grant_body):
                self.call("POST", path, 201, {"user_id": self.user["id"], "role": "lead"})
            self.assertEqual(logout.result(timeout=5).status_code, 204)
        self.call("GET", "/api/me", 401)
        roster = self.call("GET", path, 200, headers=self.actor)["items"]
        self.assertEqual(roster, [{"user": self.user, "role": "lead"}])

    def test_catalog_writes_follow_current_membership(self):
        for method, path, body, success in (
            ("POST", self.events, dict(EVENT, title="Second concert"), 201),
            ("PATCH", self.event, {"title": "Evening concert"}, 200),
            ("POST", self.types, dict(TICKET, name="Youth"), 201),
            ("PATCH", self.types + "/" + self.kind, {"price_cents": 125, "quantity": 3}, 200),
            ("POST", self.event + "/publish", None, 200),
        ):
            with self.subTest(method=method, path=path):
                original = self.catalog_state()
                self.add("staff")
                self.write(catalog, method, path, 404, body, before=self.remove)
                self.assertEqual(self.catalog_state(), original)
                self.add("owner")
                self.write(catalog, method, path, success, body, before=lambda: self.role("staff"))
                self.remove()
                self.assertNotEqual(self.catalog_state(), original)

    def test_cover_replacement_follows_current_membership(self):
        def png(color):
            out = BytesIO()
            Image.new("RGB", (1, 1), color).save(out, format="PNG")
            return out.getvalue()

        self.call("POST", self.event + "/publish", 200)
        original, replacement = png("blue"), png("orange")
        path = self.event + "/cover"
        self.call("PUT", path, 200, original)
        self.add("staff")
        self.write(attendees, "PUT", path, 404, replacement, parser="_media_type", before=self.remove)
        self.assertEqual(self.client.get(self.public + "/cover").data, original)
        self.add("staff")
        self.write(attendees, "PUT", path, 200, replacement, parser="_media_type")
        self.remove()
        self.assertEqual(self.client.get(self.public + "/cover").data, replacement)

    def paid_order(self):
        self.call("POST", self.event + "/publish", 200)
        order = self.call("POST", self.public + "/orders", 201, {
            "items": [{"ticket_type_id": self.kind, "quantity": 1}],
        }, dict(self.admin, **{"Idempotency-Key": secrets.token_hex(12)}))["order"]["id"]
        detail = "/api/orders/" + order
        return self.call("POST", detail + "/pay", 200, {"card_number": "4242424242424242"})

    def check_financial_write_and_logout(self, *, cancel, logout_first):
        self.add("owner")
        paid = self.paid_order()
        order_id = paid["order"]["id"]
        key = secrets.token_hex(12)
        path = self.event + "/cancel" if cancel else f"{self.org}/orders/{order_id}/refunds"
        payload = {} if cancel else {"json": {"ticket_ids": [paid["tickets"][0]["id"]]}}
        headers = self.actor if cancel else {**self.actor, "Idempotency-Key": key}
        client, write_pids = self.tracked_client()
        logout_client, logout_pids = self.tracked_client()
        with ThreadPoolExecutor(max_workers=2) as pool:
            with connection() as blocker:
                if logout_first:
                    lock_org(blocker, self.org_id)
                else:
                    # The event lock parks a financial write after it has acquired its session lock.
                    blocker.execute("SELECT id FROM events WHERE id=%s FOR UPDATE", (paid["order"]["event_id"],))
                write = pool.submit(client.post, path, headers=headers, **payload)
                write_pid = write_pids.get(timeout=5)
                self.wait_for_blocked_request(blocker, write_pid)
                logout = pool.submit(logout_client.post, "/api/auth/logout", headers=self.actor)
                if logout_first:
                    self.assertEqual(logout.result(timeout=5).status_code, 204)
                else:
                    self.wait_for_blocked_request(blocker, logout_pids.get(timeout=5), blocked_by=write_pid)
            reply = write.result(timeout=5)
            self.assertEqual(logout.result(timeout=5).status_code, 204)

        self.call("GET", "/api/me", 401, headers=self.actor)
        detail = self.call("GET", "/api/orders/" + order_id, 200)
        refunded = self.call("GET", self.org + "/ledger", 200)["summary"]["refunded_cents"]
        event_status = self.call("GET", self.event, 200)["event"]["status"]
        with connection() as conn:
            refunds = conn.execute("SELECT count(*) AS n FROM refunds WHERE order_id=%s", (order_id,)).fetchone()["n"]
            receipt = conn.execute("SELECT 1 FROM idempotency WHERE user_id=%s AND operation='refund' AND key=%s",
                                   (self.user["id"], key)).fetchone()
        if logout_first:
            self.assertEqual(reply.status_code, 401, reply.json)
            self.assertEqual(reply.json["error"]["code"], "unauthenticated")
            self.assertEqual(detail, paid)
            self.assertEqual((event_status, refunded, refunds), ("published", 0, 0))
            self.assertIsNone(receipt)
        else:
            self.assertEqual(reply.status_code, 200 if cancel else 201, reply.json)
            self.assertEqual(detail["tickets"][0]["status"], "void")
            self.assertEqual(detail["order"]["status"], "refunded")
            self.assertEqual((event_status, refunded, refunds), ("cancelled" if cancel else "published", 100, 1))
            self.assertEqual(receipt is not None, not cancel)

    def test_logout_before_refund(self):
        self.check_financial_write_and_logout(cancel=False, logout_first=True)

    def test_logout_before_event_cancellation(self):
        self.check_financial_write_and_logout(cancel=True, logout_first=True)

    def test_refund_before_logout(self):
        self.check_financial_write_and_logout(cancel=False, logout_first=False)

    def test_event_cancellation_before_logout(self):
        self.check_financial_write_and_logout(cancel=True, logout_first=False)

    def test_refund_follows_current_owner_role(self):
        paid = self.paid_order()
        order = paid["order"]["id"]
        detail = "/api/orders/" + order
        body = {"ticket_ids": [paid["tickets"][0]["id"]]}
        path = self.org + "/orders/" + order + "/refunds"
        ledger = self.org + "/ledger"
        ledger_before = self.call("GET", ledger, 200)
        key = secrets.token_hex(12)
        self.add("owner")
        self.write(commerce, "POST", path, 403, body, before=lambda: self.role("staff"), key=key)
        self.assertEqual(self.call("GET", detail, 200), paid)
        self.assertEqual(self.call("GET", ledger, 200), ledger_before)
        with connection() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM idempotency WHERE user_id=%s AND operation='refund' AND key=%s",
                                           (self.user["id"], key)).fetchone())
        self.role("owner")
        self.write(commerce, "POST", path, 201, body, key=key)
        self.role("staff")
        self.assertEqual(self.call("GET", detail, 200)["tickets"][0]["status"], "void")
        self.assertEqual(self.call("GET", ledger, 200)["summary"]["refunded_cents"], 100)
        self.call("POST", path, 403, body, dict(self.actor, **{"Idempotency-Key": key}))

    def test_pending_lead_refund_rechecks_event_assignment(self):
        self.add("staff")
        teams = self.org + "/teams"
        music = self.call("POST", teams, 201, {"name": "Music"})["team"]["id"]
        sports = self.call("POST", teams, 201, {"name": "Sports"})["team"]["id"]
        self.call("POST", f"{teams}/{music}/members", 201, {"user_id": self.user["id"], "role": "lead"})
        self.call("PATCH", self.event, 200, {"team_id": music})
        paid = self.paid_order()
        order = paid["order"]["id"]
        ledger = self.org + "/ledger"
        before = self.call("GET", ledger, 200)
        self.write(commerce, "POST", f"{self.org}/orders/{order}/refunds", 404,
                   {"ticket_ids": [paid["tickets"][0]["id"]]}, key=secrets.token_hex(12),
                   before=lambda: self.call("PATCH", self.event, 200, {"team_id": sports}))
        self.assertEqual(self.call("GET", "/api/orders/" + order, 200), paid)
        self.assertEqual(self.call("GET", ledger, 200), before)

    def test_event_cancellation_follows_current_owner_role(self):
        paid = self.paid_order()
        detail = "/api/orders/" + paid["order"]["id"]
        lifecycle = self.event + "/cancel"
        ledger = self.org + "/ledger"
        original = self.call("GET", ledger, 200)
        self.add("owner")
        self.write(commerce, "POST", lifecycle, 403, before=lambda: self.role("staff"))
        self.assertEqual(self.call("GET", self.public, 200)["event"]["status"], "published")
        self.assertEqual(self.call("GET", ledger, 200), original)
        self.assertEqual(self.call("GET", detail, 200), paid)
        self.role("owner")
        self.write(commerce, "POST", lifecycle, 200)
        self.role("staff")
        self.assertEqual(self.call("GET", self.event, 200)["event"]["status"], "cancelled")
        self.assertEqual(self.call("GET", ledger, 200)["summary"]["refunded_cents"], 100)
        self.assertEqual(self.call("GET", detail, 200)["tickets"][0]["status"], "void")

    def test_webhook_deletion_follows_current_owner_role(self):
        hooks = self.org + "/webhooks"
        with patch.object(webhooks, "_destination"):
            hook = self.call("POST", hooks, 201, {"url": "https://example.test", "events": ["event.cancelled"]})["webhook"]
        hook_id = hook["id"]
        with connection() as conn:
            conn.execute("""INSERT INTO webhook_jobs(webhook_id,event_id,payload,attempts,next_attempt_at)
                            VALUES (%s,'fixture',%s,1,'2099-01-01')""", (hook_id, b"{}"))
            conn.execute("""INSERT INTO webhook_attempts(webhook_id,event_id,attempt,status_code)
                            VALUES (%s,'fixture',1,503)""", (hook_id,))

        def counts():
            with connection() as conn:
                return conn.execute("""SELECT (SELECT count(*) FROM webhooks WHERE id=%s) AS hooks,
                                       (SELECT count(*) FROM webhook_jobs WHERE webhook_id=%s) AS jobs,
                                       (SELECT count(*) FROM webhook_attempts WHERE webhook_id=%s) AS attempts""",
                                    (hook_id, hook_id, hook_id)).fetchone()

        self.add("owner")
        self.write(webhooks, "DELETE", hooks + "/" + hook_id, 403, before=lambda: self.role("staff"))
        self.assertEqual(counts(), {"hooks": 1, "jobs": 1, "attempts": 1})
        self.role("owner")
        self.write(webhooks, "DELETE", hooks + "/" + hook_id, 204)
        self.role("staff")
        self.assertEqual(counts(), {"hooks": 0, "jobs": 0, "attempts": 0})


if __name__ == "__main__":
    unittest.main()
