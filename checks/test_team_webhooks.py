"""Exercise team webhook ownership and event-time routing through the HTTP API."""
import base64
import json
import os
import time
import unittest
import uuid
from urllib.request import urlopen

from checks.client import Client


@unittest.skipUnless(os.getenv("GATEHOUSE_TEST_RECEIVER") == "1", "Requires the rehearsal webhook receiver")
class TeamWebhooks(unittest.TestCase):
    def setUp(self):
        self.api = Client()
        self.owner = self.api.user("Owner")["token"]
        self.org_id = self.api.org(self.owner)["id"]
        self.org = "/api/orgs/" + self.org_id
        self.hooks = self.org + "/webhooks"
        self.root = self.team("North")
        self.child = self.team("Music", self.root)
        self.other = self.team("South")
        self.lead = self.staff()
        self.join(self.root, self.lead, "lead")

    def team(self, name, parent=None):
        data = {"name": name}
        if parent is not None:
            data["parent_team_id"] = parent
        return self.api.expect(201, "POST", self.org + "/teams", data, self.owner)["team"]["id"]

    def staff(self):
        user = self.api.user("Staff")
        self.api.expect(201, "POST", self.org + "/members",
                        {"email": user["user"]["email"], "role": "staff"}, self.owner)
        return user

    def join(self, team, user, role):
        self.api.expect(201, "POST", f"{self.org}/teams/{team}/members",
                        {"user_id": user["user"]["id"], "role": role}, self.owner)

    def subscribe(self, token):
        key = uuid.uuid4().hex
        target = os.getenv("GATEHOUSE_RECEIVER_TARGET", "http://receiver:8090")
        result = self.api.expect(201, "POST", self.hooks,
                                 {"events": ["event.cancelled"], "url": target + "/deliver/ok/" + key}, token)
        self.assertNotIn("secret", result["webhook"])
        self.assertTrue(result["secret"])
        return result["webhook"]["id"], key

    def test_leads_manage_only_their_own_hooks(self):
        peer = self.staff()
        self.join(self.root, peer, "lead")
        owner_hook, _ = self.subscribe(self.owner)
        lead_hook, _ = self.subscribe(self.lead["token"])
        peer_hook, _ = self.subscribe(peer["token"])
        for token, allowed in ((self.owner, [owner_hook, lead_hook, peer_hook]),
                               (self.lead["token"], [lead_hook]), (peer["token"], [peer_hook])):
            listed = self.api.expect(200, "GET", self.hooks, token=token)["items"]
            self.assertEqual([row["id"] for row in listed], allowed)
        for hidden in (owner_hook, peer_hook):
            self.api.expect(404, "GET", f"{self.hooks}/{hidden}/deliveries", token=self.lead["token"])
            self.api.expect(404, "DELETE", f"{self.hooks}/{hidden}", token=self.lead["token"])
        self.api.expect(200, "GET", f"{self.hooks}/{lead_hook}/deliveries", token=self.lead["token"])
        self.api.expect(204, "DELETE", f"{self.hooks}/{lead_hook}", token=self.lead["token"])
        self.api.expect(204, "DELETE", f"{self.hooks}/{peer_hook}", token=self.owner)

    def test_fanout_uses_current_lead_subtree(self):
        _, owner_key = self.subscribe(self.owner)
        lead_hook, lead_key = self.subscribe(self.lead["token"])
        self.join(self.other, self.lead, "member")

        def cancel(team_id):
            event = self.api.event(self.org_id, self.owner, team_id=team_id)
            self.api.expect(200, "POST", f"{self.org}/events/{event['id']}/cancel", token=self.owner)
            return event["id"]

        descendant = cancel(self.child)
        sibling = cancel(self.other)
        unassigned = cancel(None)
        self.api.expect(204, "DELETE", f"{self.org}/teams/{self.root}/members/{self.lead['user']['id']}",
                        token=self.owner)
        self.api.expect(403, "GET", self.hooks, token=self.lead["token"])
        dormant = cancel(self.child)
        self.join(self.root, self.lead, "lead")
        listed = self.api.expect(200, "GET", self.hooks, token=self.lead["token"])["items"]
        self.assertEqual([row["id"] for row in listed], [lead_hook])
        self.api.expect(200, "PATCH", f"{self.org}/teams/{self.child}", {"parent_team_id": self.other}, self.owner)
        moved_out = cancel(self.child)
        restored = cancel(self.root)

        def received(key):
            base = os.getenv("GATEHOUSE_RECEIVER_URL", "http://127.0.0.1:18090")
            with urlopen(f"{base}/records/ok/{key}", timeout=3) as response:
                return [json.loads(base64.b64decode(row["raw"]))["data"]["event"]["id"]
                        for row in json.load(response)]

        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            owner_events, lead_events = received(owner_key), received(lead_key)
            if restored in owner_events and restored in lead_events:
                break
            time.sleep(.05)
        self.assertCountEqual(owner_events, [descendant, sibling, unassigned, dormant, moved_out, restored])
        self.assertCountEqual(lead_events, [descendant, restored])
