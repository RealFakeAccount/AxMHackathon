"""Event assignments, inherited staff visibility, and public event access."""
import unittest

from checks.client import Client
from checks.test_operations import upload


class TeamEvents(unittest.TestCase):
    def setUp(self):
        self.api = Client()
        self.owner = self.api.user("Owner")["token"]
        self.org = self.api.org(self.owner)
        self.base = "/api/orgs/" + self.org["id"]
        self.staff = self.api.user("Staff")
        self.token = self.staff["token"]
        self.api.expect(201, "POST", self.base + "/members", {"email": self.staff["user"]["email"], "role": "staff"}, self.owner)
        self.city = self.team("Toronto")
        self.music = self.team("Music", self.city)
        self.stage = self.team("Stage", self.music)
        self.sports = self.team("Sports", self.city)

    def team(self, name, parent=None):
        fields = {"name": name}
        if parent:
            fields["parent_team_id"] = parent
        return self.api.expect(201, "POST", self.base + "/teams", fields, self.owner)["team"]["id"]

    def join(self, team, role):
        self.api.expect(201, "POST", self.base + f"/teams/{team}/members",
                        {"user_id": self.staff["user"]["id"], "role": role}, self.owner)

    def listed_events(self):
        path = self.base + "/events?limit=1"
        ids = []
        while True:
            result = self.api.expect(200, "GET", path, token=self.token)
            ids.extend(event["id"] for event in result["items"])
            if not result["next_cursor"]:
                return ids
            path = self.base + "/events?limit=1&cursor=" + result["next_cursor"]

    def test_catalog_and_door_visibility(self):
        events = {team: self.api.event(self.org["id"], self.owner, team_id=team)["id"]
                  for team in (None, self.city, self.music, self.stage, self.sports)}
        self.assertEqual(set(self.listed_events()), set(events.values()))
        self.join(self.music, "member")
        self.assertEqual(set(self.listed_events()), {events[None], events[self.music], events[self.stage]})
        secret = events[self.sports]
        path = self.base + "/events/" + secret
        kind = self.api.ticket_type(self.org["id"], secret, self.owner)
        self.assertEqual(self.api.publish(self.org["id"], secret, self.owner)["team_id"], self.sports)
        for method, suffix in (("GET", ""), ("PATCH", ""), ("POST", "/publish"), ("POST", "/cancel"),
                               ("POST", "/ticket-types"), ("PATCH", "/ticket-types/" + kind["id"]),
                               ("POST", "/check-in"), ("GET", "/attendees"), ("GET", "/attendees.csv"),
                               ("POST", "/attendees/import"), ("PUT", "/cover")):
            with self.subTest(method=method, suffix=suffix):
                error = self.api.expect(404, method, path + suffix, token=self.token)
                self.assertEqual(error["error"]["code"], "not_found")
        public = self.api.expect(200, "GET", "/api/events/" + secret, token=self.token)
        self.assertEqual(public["event"]["team_id"], self.sports)
        listing = self.api.expect(200, "GET", "/api/events?org=" + self.org["slug"])
        self.assertEqual([(e["id"], e["team_id"]) for e in listing["items"]], [(secret, self.sports)])

        covered = events[self.stage]
        path = self.base + "/events/" + covered
        self.api.ticket_type(self.org["id"], covered, self.token)
        status, _, report = upload("POST", path + "/attendees/import", self.token,
                                   b"email,name,ticket_type\nfan@example.test,Fan,General\n")
        self.assertEqual((status, report["imported"]), (200, 1))
        tickets = self.api.expect(200, "GET", path + "/attendees", token=self.token)["items"]
        self.api.expect(200, "POST", path + "/check-in", {"code": tickets[0]["code"]}, self.token)
        self.assertIn(b"checked_in", self.api.expect(200, "GET", path + "/attendees.csv", token=self.token))
        self.api.expect(200, "PATCH", self.base + "/teams/" + self.stage,
                        {"parent_team_id": self.sports}, self.owner)
        self.api.expect(404, "GET", path + "/attendees.csv", token=self.token)
        self.join(self.sports, "member")
        self.assertIn(b"checked_in", self.api.expect(200, "GET", path + "/attendees.csv", token=self.token))
        visible = self.api.expect(200, "GET", self.base + "/events/" + secret, token=self.token)
        self.assertEqual(visible["event"]["team_id"], self.sports)

    def test_team_assignment_and_lead_moves(self):
        # Staff without team memberships may choose any org team on creation.
        event = self.api.event(self.org["id"], self.token, team_id=self.stage)
        url = self.base + "/events/" + event["id"]
        self.api.expect(403, "PATCH", url, {"team_id": self.music}, self.token)
        neutral = self.api.event(self.org["id"], self.owner)
        self.assertIsNone(neutral["team_id"])
        self.join(self.music, "lead")
        self.join(self.sports, "member")
        self.api.event(self.org["id"], self.token, team_id=self.stage)
        self.api.event(self.org["id"], self.token, team_id=None)
        fields = {k: event[k] for k in ("title", "description", "timezone", "starts_at_local", "ends_at_local")}
        self.api.expect(403, "POST", self.base + "/events", {**fields, "team_id": self.city}, self.token)
        self.api.expect(403, "PATCH", url, {"team_id": self.sports}, self.token)
        self.api.expect(403, "PATCH", url, {"team_id": None}, self.token)
        neutral_path = self.base + "/events/" + neutral["id"]
        self.api.expect(403, "PATCH", neutral_path, {"team_id": self.music}, self.token)
        moved = self.api.expect(200, "PATCH", url, {"team_id": self.music}, self.token)
        self.assertEqual(moved["event"]["team_id"], self.music)
        self.assertIsNone(self.api.expect(200, "PATCH", url, {"team_id": None}, self.owner)["event"]["team_id"])
        other_org = self.api.org(self.owner)
        foreign = self.api.expect(201, "POST", f"/api/orgs/{other_org['id']}/teams", {"name": "Outside"}, self.owner)["team"]["id"]
        self.api.expect(404, "PATCH", url, {"team_id": foreign}, self.owner)
        self.api.expect(404, "POST", self.base + "/events", {**fields, "team_id": foreign}, self.token)

        # Visibility and assignment permissions take precedence over missing or unknown fields.
        for method, path, body, status in (
            ("POST", self.base + "/events", {"team_id": foreign}, 404),
            ("PATCH", url, {"team_id": foreign, "typo": True}, 404),
            ("POST", self.base + "/events", {"team_id": self.city}, 403),
            ("PATCH", url, {"team_id": self.music, "typo": True}, 403),
        ):
            with self.subTest(method=method, body=body):
                self.api.expect(status, method, path, body, self.token)
