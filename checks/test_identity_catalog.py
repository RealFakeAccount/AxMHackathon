import unittest
import uuid
from datetime import datetime, timezone

from checks.client import Client


class IdentityCatalogChecks(unittest.TestCase):
    def setUp(self):
        self.api = Client()

    def check_error(self, result, status, code):
        actual, payload = result
        self.assertEqual(actual, status, payload)
        self.assertEqual(payload["error"]["code"], code)
        self.assertTrue(payload["error"]["message"])

    def test_accounts_sessions_and_login_window(self):
        email = f"{uuid.uuid4().hex}@example.test"
        user = {"email": email.upper(), "name": "Alice", "password": "correct horse battery"}
        status, registered = self.api.call("POST", "/api/auth/register", user)
        self.assertEqual(status, 201, registered)
        self.assertTrue({"id", "name", "email"} <= registered["user"].keys())
        self.assertFalse({"password", "password_hash", "token"} & registered["user"].keys())
        self.check_error(self.api.call("POST", "/api/auth/register", dict(user, email=email)), 409, "email_taken")
        credentials = {"email": email, "password": user["password"]}
        status, logged_in = self.api.call("POST", "/api/auth/login", credentials)
        self.assertEqual(status, 200)
        self.assertEqual(logged_in["user"]["id"], registered["user"]["id"])
        self.assertEqual(self.api.call("POST", "/api/auth/logout", token=logged_in["token"])[0], 204)
        self.check_error(self.api.call("GET", "/api/me", token=logged_in["token"]), 401, "unauthenticated")
        self.assertEqual(self.api.call("GET", "/api/me", token=registered["token"])[0], 200)

        bad = {"email": email, "password": "wrong password"}
        nonexistent = self.api.call("POST", "/api/auth/login", dict(bad, email=f"x{email}"))
        for _ in range(10):
            self.assertEqual(self.api.call("POST", "/api/auth/login", bad), nonexistent)
        self.check_error(nonexistent, 401, "unauthenticated")
        self.check_error(self.api.call("POST", "/api/auth/login", bad), 429, "rate_limited")
        self.check_error(self.api.call("POST", "/api/auth/login", credentials), 429, "rate_limited")

    def test_add_member_error_precedence(self):
        owner, staff, outsider = [self.api.user() for _ in range(3)]
        org = self.api.org(owner["token"])
        members = f"/api/orgs/{org['id']}/members"
        existing = {"email": staff["user"]["email"].upper(), "role": "staff"}
        self.api.expect(201, "POST", members, existing, owner["token"])
        missing = {"email": f"{uuid.uuid4().hex}@example.test", "role": "staff"}
        for token, data, status, code in (
            (None, dict(missing, extra=True), 401, "unauthenticated"),
            (outsider["token"], existing, 404, "not_found"),
            (owner["token"], dict(missing, extra=True), 404, "not_found"),
            (owner["token"], {"email": missing["email"]}, 404, "not_found"),
            (staff["token"], missing, 404, "not_found"),
            (staff["token"], dict(existing, extra=True), 403, "forbidden"),
            (staff["token"], {"email": []}, 403, "forbidden"),
            (owner["token"], {"role": "staff"}, 400, "validation_error"),
            (owner["token"], {"email": "bad\0@example.test", "role": "staff"}, 400, "validation_error"),
            (owner["token"], dict(existing, extra=True), 400, "validation_error"),
            (owner["token"], existing, 409, "already_member"),
        ):
            with self.subTest(data=data, status=status):
                self.check_error(self.api.call("POST", members, data, token), status, code)

    def test_org_scope_and_error_precedence(self):
        creator, stranger, staff = [self.api.user() for _ in range(3)]
        org = self.api.org(creator["token"])
        org_path = f"/api/orgs/{org['id']}"
        event = self.api.event(org["id"], creator["token"])
        path = f"{org_path}/events/{event['id']}"
        for unknown in ("unknown", str(uuid.uuid4())):
            missing = f"{org_path}/events/{unknown}"
            self.check_error(self.api.call("PATCH", missing, {"bad": True}), 401, "unauthenticated")
            self.check_error(self.api.call("PATCH", missing, {"bad": True}, creator["token"]), 404, "not_found")
        self.check_error(self.api.call("PATCH", path, {"bad": True}), 401, "unauthenticated")
        self.check_error(self.api.call("PATCH", path, {"bad": True}, stranger["token"]), 404, "not_found")
        self.check_error(self.api.call("PATCH", path, {"bad": True}, creator["token"]), 400, "validation_error")
        self.assertEqual(self.api.call("POST", f"{org_path}/members",
                                       {"email": staff["user"]["email"], "role": "staff"},
                                       creator["token"])[0], 201)
        self.check_error(self.api.call("POST", f"{path}/cancel", {"bad": True}, staff["token"]), 403, "forbidden")
        self.check_error(self.api.call("GET", f"/api/events/{event['id']}"), 404, "not_found")
        foreign_org = self.api.org(stranger["token"])
        self.check_error(self.api.call("GET", f"/api/orgs/{foreign_org['id']}/events/{event['id']}",
                                       token=stranger["token"]), 404, "not_found")

    def test_last_owner_and_already_demoted_staff(self):
        alice, bob = self.api.user(), self.api.user()
        org = self.api.org(alice["token"])
        path = f"/api/orgs/{org['id']}/members"
        self.assertEqual(self.api.call("POST", path, {"email": bob["user"]["email"], "role": "owner"},
                                       alice["token"])[0], 201)
        alice_path = f"{path}/{alice['user']['id']}"
        bob_path = f"{path}/{bob['user']['id']}"
        demote = {"role": "staff"}
        self.assertEqual(self.api.call("PATCH", bob_path, demote, alice["token"])[0], 200)
        self.check_error(self.api.call("PATCH", alice_path, demote, bob["token"]), 403, "forbidden")
        self.check_error(self.api.call("PATCH", alice_path, demote, alice["token"]), 409, "last_owner")
        self.check_error(self.api.call("DELETE", alice_path, token=alice["token"]), 409, "last_owner")
        status, members = self.api.call("GET", path, token=alice["token"])
        self.assertEqual(status, 200)
        roles = {item["user"]["id"]: item["role"] for item in members["items"]}
        self.assertEqual(roles, {alice["user"]["id"]: "owner", bob["user"]["id"]: "staff"})

    def test_local_time_conversion_patching_and_publication(self):
        token = self.api.user()["token"]
        org = self.api.org(token)
        path = f"/api/orgs/{org['id']}/events"
        fields = {
            "title": "Show", "description": "", "timezone": "America/Toronto",
            "starts_at_local": "2027-03-14T02:30", "ends_at_local": "2027-03-14T05:00",
        }
        self.check_error(self.api.call("POST", path, fields, token), 400, "invalid_local_time")
        self.check_error(self.api.call("POST", path, dict(fields, timezone="Not/A_Zone"), token),
                         400, "validation_error")
        fields.update(starts_at_local="2027-11-07T01:30", ends_at_local="2027-11-07T02:30")
        status, result = self.api.call("POST", path, fields, token)
        self.assertEqual(status, 201, result)
        event = result["event"]
        for key, hour in (("starts_at", 5), ("ends_at", 7)):
            self.assertTrue(event[key].endswith("Z"))
            self.assertEqual(datetime.fromisoformat(event[key].replace("Z", "+00:00")),
                             datetime(2027, 11, 7, hour, 30, tzinfo=timezone.utc))
        private = f"{path}/{event['id']}"
        public = f"/api/events/{event['id']}"
        self.check_error(self.api.call("POST", private + "/publish", token=token), 409, "no_ticket_types")
        status, changed = self.api.call("PATCH", private, {"title": "Renamed"}, token)
        self.assertEqual(status, 200)
        self.assertEqual(changed["event"]["starts_at"], event["starts_at"])
        ticket_type = self.api.ticket_type(org["id"], event["id"], token)
        published = self.api.publish(org["id"], event["id"], token)
        self.assertEqual(self.api.publish(org["id"], event["id"], token), published)
        status, visible = self.api.call("GET", public)
        self.assertEqual(status, 200)
        self.assertEqual(visible["event"]["title"], "Renamed")
        self.assertEqual(visible["ticket_types"][0]["remaining"], ticket_type["quantity"])
        self.assertEqual(self.api.call("POST", private + "/cancel", token=token)[0], 200)
        self.check_error(self.api.call("GET", public), 404, "not_found")
        self.check_error(self.api.call("PATCH", private, {"title": "No"}, token), 409, "event_cancelled")

    def test_cursor_pagination_oldest_first_and_stable(self):
        token = self.api.user()["token"]
        orgs = [self.api.org(token)["id"] for _ in range(3)]
        status, first = self.api.call("GET", "/api/orgs?limit=2", token=token)
        self.assertEqual(status, 200)
        self.assertEqual([org["id"] for org in first["items"]], orgs[:2])
        cursor = first["next_cursor"]
        self.assertTrue(cursor)
        status, second = self.api.call("GET", f"/api/orgs?limit=2&cursor={cursor}", token=token)
        self.assertEqual(status, 200)
        self.assertEqual([org["id"] for org in second["items"]], orgs[2:])
        self.assertIsNone(second["next_cursor"])
        for query in ("limit=0", "cursor=made-up", f"cursor={cursor}A"):
            self.check_error(self.api.call("GET", f"/api/orgs?{query}", token=token), 400, "validation_error")
        orgs.extend(self.api.org(token)["id"] for _ in range(98))
        for query, count in (("", 50), ("?limit=101", 100)):
            status, result = self.api.call("GET", f"/api/orgs{query}", token=token)
            self.assertEqual(status, 200)
            self.assertEqual([item["id"] for item in result["items"]], orgs[:count])
            self.assertTrue(result["next_cursor"])

    def test_account_membership_and_ticket_type_boundaries(self):
        email = f"{uuid.uuid4().hex}@example.test"
        for n in (9, 1025):
            self.check_error(self.api.call("POST", "/api/auth/register",
                                           {"name": "Test", "email": email, "password": "x" * n}),
                             400, "validation_error")
        status, result = self.api.call("POST", "/api/auth/register",
                                       {"name": "Test", "email": email, "password": "x" * 1024})
        self.assertEqual(status, 201)
        token = result["token"]
        self.check_error(self.api.call("POST", "/api/orgs", {"name":"Space","slug":"BAD"}, token),
                         400, "validation_error")
        org = self.api.org(token)
        self.check_error(self.api.call("POST", "/api/orgs", {"name":"Space","slug":org["slug"]}, token),
                         409, "slug_taken")
        members = f"/api/orgs/{org['id']}/members"
        self.check_error(self.api.call("POST", members, {"email":email,"role":"staff"}, token),
                         409, "already_member")
        self.check_error(self.api.call("POST", members, {"email":f"x{email}","role":"staff"}, token),
                         404, "not_found")
        event = self.api.event(org["id"], token)
        types = f"/api/orgs/{org['id']}/events/{event['id']}/ticket-types"
        fields = {"name":"Pool","price_cents":475,"quantity":2}
        for field, invalid in (("price_cents", True), ("quantity", 1_000_001), ("max_per_order", 1001)):
            self.check_error(self.api.call("POST", types, {**fields, field: invalid}, token), 400, "validation_error")
        status, response = self.api.call("POST", types, fields, token)
        self.assertEqual(status, 201)
        kind = response["ticket_type"]
        self.assertEqual(kind["remaining"], 2)
        self.assertEqual(kind["max_per_order"], 10)
        self.api.publish(org["id"], event["id"], token)
        status, _ = self.api.call("POST", f"/api/events/{event['id']}/orders",
                                  {"items":[{"ticket_type_id":kind["id"], "quantity":2}]},
                                  token, {"Idempotency-Key":uuid.uuid4().hex})
        self.assertEqual(status, 201)
        self.check_error(self.api.call("PATCH", f"{types}/{kind['id']}", {"quantity":1}, token),
                         409, "quantity_below_sold")
