"""Run inside the API container against the rehearsal database."""
import secrets
import unittest
from io import BytesIO
from unittest.mock import patch

from flask import after_this_request
from psycopg.errors import LockNotAvailable

from app import attendees, create_app, webhooks
from app.db import connection, db


class WebhookAuthorization(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.app.testing = True
        self.client = self.app.test_client()

        def register():
            response = self.client.post("/api/auth/register", json={
                "email": secrets.token_hex(12) + "@example.test", "name": "Member",
                "password": secrets.token_urlsafe(24),
            })
            self.assertEqual(response.status_code, 201)
            return response.json["user"], {"Authorization": "Bearer " + response.json["token"]}

        self.creator, self.creator_headers = register()
        self.other, self.other_headers = register()
        response = self.client.post("/api/orgs", headers=self.creator_headers,
                                    json={"name": "Webhook fixture", "slug": secrets.token_hex(12)})
        self.assertEqual(response.status_code, 201)
        self.org_id = response.json["org"]["id"]
        self.org = "/api/orgs/" + self.org_id
        self.hooks = self.org + "/webhooks"

    def add_member(self, role):
        reply = self.client.post(self.org + "/members", headers=self.creator_headers,
                                 json={"email": self.other["email"], "role": role})
        self.assertEqual(reply.status_code, 201)

    def register_hook(self):
        return self.client.post(self.hooks, headers=self.creator_headers,
                                json={"url": "https://fixture.example.test/receive", "events": ["order.paid"]})

    def test_registration_commits_during_staff_import(self):
        self.add_member("staff")
        event = self.client.post(self.org + "/events", headers=self.creator_headers, json={
            "title": "Concert", "description": "", "timezone": "UTC",
            "starts_at_local": "2099-01-01T12:00:00", "ends_at_local": "2099-01-01T13:00:00",
        })
        self.assertEqual(event.status_code, 201)
        path = self.org + "/events/" + event.json["event"]["id"]
        kind = self.client.post(path + "/ticket-types", headers=self.creator_headers,
                                json={"name": "Standard", "quantity": 1, "price_cents": 0})
        self.assertEqual(kind.status_code, 201)
        validate_row = attendees._valid_row

        def register_during_import(row, types):
            # Row validation runs under the import's organization and event locks.
            with self.app.app_context():
                reply = self.register_hook()
                self.assertEqual(reply.status_code, 201, reply.get_json())
            return validate_row(row, types)

        def bounded_registration(url, deadline):
            db().execute("SET LOCAL lock_timeout = '2s'")

        data = {"file": (BytesIO(b"email,name,ticket_type\nfan@example.test,Fan,Standard\n"), "attendees.csv")}
        with patch.object(webhooks, "_destination", side_effect=bounded_registration), \
             patch.object(attendees, "_valid_row", side_effect=register_during_import) as validate:
            imported = self.client.post(path + "/attendees/import", headers=self.other_headers, data=data)
        validate.assert_called_once()
        self.assertEqual(imported.status_code, 200)
        self.assertEqual(imported.json, {"imported": 1, "errors": []})

    def test_registration_and_owner_revocation_commit_order(self):
        self.add_member("owner")
        member_path = self.org + "/members/" + self.creator["id"]

        def check_lock_at_commit(url, deadline):
            @after_this_request
            def check_lock(response):
                # Membership changes must wait until the subscription is committed.
                with self.assertRaises(LockNotAvailable), connection() as observer:
                    observer.execute("SELECT id FROM orgs WHERE id=%s FOR NO KEY UPDATE NOWAIT", (self.org_id,))
                return response

        with patch.object(webhooks, "_destination", side_effect=check_lock_at_commit):
            saved = self.register_hook()
        self.assertEqual(saved.status_code, 201)

        for method, body, changed, expected in (("PATCH", {"role": "staff"}, 200, 403), ("DELETE", None, 204, 404)):
            with self.subTest(method=method):
                def finish_validation(url, deadline):
                    with self.app.app_context():
                        reply = self.client.open(member_path, method=method, headers=self.other_headers, json=body)
                        self.assertEqual(reply.status_code, changed)

                with patch.object(webhooks, "_destination", side_effect=finish_validation) as validate:
                    denied = self.register_hook()
                validate.assert_called_once()
                self.assertEqual(denied.status_code, expected)
                self.assertNotIn("secret", denied.json)
                if method == "PATCH":
                    restored = self.client.patch(member_path, headers=self.other_headers, json={"role": "owner"})
                    self.assertEqual(restored.status_code, 200)
        listed = self.client.get(self.hooks, headers=self.other_headers)
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.json["items"], [saved.json["webhook"]])

    def test_registration_uses_team_role_after_destination_validation(self):
        self.add_member("owner")
        team = self.client.post(self.org + "/teams", headers=self.other_headers, json={"name": "Music"})
        self.assertEqual(team.status_code, 201)
        members = f"{self.org}/teams/{team.json['team']['id']}/members"
        added = self.client.post(members, headers=self.other_headers,
                                 json={"user_id": self.creator["id"], "role": "lead"})
        self.assertEqual(added.status_code, 201)

        def demote_to_lead(url, deadline):
            with self.app.app_context():
                reply = self.client.patch(self.org + "/members/" + self.creator["id"],
                                          headers=self.other_headers, json={"role": "staff"})
                self.assertEqual(reply.status_code, 200)

        with patch.object(webhooks, "_destination", side_effect=demote_to_lead):
            saved = self.register_hook()
        self.assertEqual(saved.status_code, 201)
        with connection() as observer:
            hook = observer.execute("SELECT lead_user_id FROM webhooks WHERE id=%s",
                                    (saved.json["webhook"]["id"],)).fetchone()
            self.assertEqual(hook["lead_user_id"], self.creator["id"])

        def revoke_lead(url, deadline):
            with self.app.app_context():
                reply = self.client.delete(members + "/" + self.creator["id"], headers=self.other_headers)
                self.assertEqual(reply.status_code, 204)

        with patch.object(webhooks, "_destination", side_effect=revoke_lead):
            denied = self.register_hook()
        self.assertEqual(denied.status_code, 403)
        self.assertNotIn("secret", denied.json)
        listed = self.client.get(self.hooks, headers=self.other_headers)
        self.assertEqual(listed.json["items"], [saved.json["webhook"]])


if __name__ == "__main__":
    unittest.main()
