"""Run inside the API container against the rehearsal database."""
import secrets
import unittest
from unittest.mock import patch

from app import create_app, webhooks


class WebhookAuthorization(unittest.TestCase):
    def test_registration_and_owner_demotion_commit_order(self):
        app = create_app()
        client = app.test_client()

        def register():
            email = secrets.token_hex(12) + "@example.test"
            response = client.post("/api/auth/register", json={
                "email": email, "name": "Owner", "password": secrets.token_urlsafe(24),
            })
            self.assertEqual(response.status_code, 201)
            return response.json["user"], {"Authorization": "Bearer " + response.json["token"]}

        creator, creator_headers = register()
        backup, backup_headers = register()
        response = client.post("/api/orgs", headers=creator_headers,
                               json={"name": "Webhook fixture", "slug": secrets.token_hex(12)})
        self.assertEqual(response.status_code, 201)
        org = "/api/orgs/" + response.json["org"]["id"]
        response = client.post(org + "/members", headers=creator_headers,
                               json={"email": backup["email"], "role": "owner"})
        self.assertEqual(response.status_code, 201)
        hooks = org + "/webhooks"
        payload = {"url": "https://fixture.example.test/receive", "events": ["order.paid"]}

        with patch.object(webhooks, "_destination"):
            saved = client.post(hooks, headers=creator_headers, json=payload)
        self.assertEqual(saved.status_code, 201)

        def finish_validation(url, deadline):
            # Commit the second owner's role change while destination validation is pending.
            with app.app_context():
                response = app.test_client().patch(org + "/members/" + creator["id"],
                                                   headers=backup_headers, json={"role": "staff"})
                self.assertEqual(response.status_code, 200)

        with patch.object(webhooks, "_destination", side_effect=finish_validation) as validate:
            denied = client.post(hooks, headers=creator_headers, json=payload)
        validate.assert_called_once()
        self.assertEqual(denied.status_code, 403)
        self.assertNotIn("secret", denied.json)
        listed = client.get(hooks, headers=backup_headers)
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.json["items"], [saved.json["webhook"]])


if __name__ == "__main__":
    unittest.main()
