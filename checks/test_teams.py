"""Black-box Teams addendum checks for tree structure and delegated membership changes."""
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from checks.client import Client


class Teams(unittest.TestCase):
    def setUp(self):
        self.api = Client()
        self.owner = self.api.user()
        self.org = self.api.org(self.owner["token"])["id"]
        self.teams = f"/api/orgs/{self.org}/teams"

    def call(self, status, method, path, data=None, user=None):
        return self.api.expect(status, method, path, data, (user or self.owner)["token"])

    def error(self, status, code, method, path, data=None, user=None):
        self.assertEqual(self.call(status, method, path, data, user)["error"]["code"], code)

    def team(self, name, parent=None, user=None):
        fields = {"name": name}
        if parent is not None:
            fields["parent_team_id"] = parent
        result = self.call(201, "POST", self.teams, fields, user)["team"]
        self.assertEqual(result, {"id": result["id"], "name": name, "parent_team_id": parent})
        return result["id"]

    def staff(self):
        user = self.api.user()
        self.call(201, "POST", f"/api/orgs/{self.org}/members", {"email": user["user"]["email"], "role": "staff"})
        return user

    def members(self, team_id):
        return f"{self.teams}/{team_id}/members"

    def join(self, team_id, user, role, caller=None):
        values = {"user_id": user["user"]["id"], "role": role}
        result = self.call(201, "POST", self.members(team_id), values, caller)
        public_user = {field: user["user"][field] for field in ("id", "email", "name")}
        self.assertEqual(result, {"team_id": team_id, "user": public_user, "role": role})

    def test_team_name_limit_applies_to_creation_and_renaming(self):
        name = "🎟" * 512
        team_id = self.team(name)
        path = f"{self.teams}/{team_id}"
        self.error(400, "validation_error", "POST", self.teams, {"name": name + "🎟"})
        self.error(400, "validation_error", "PATCH", path, {"name": name + "x"})
        self.assertEqual([team["name"] for team in self.call(200, "GET", self.teams)["items"]], [name])
        updated = self.call(200, "PATCH", path, {"name": "a" * 512})
        self.assertEqual(updated["team"]["name"], "a" * 512)

    def test_hierarchy_depth_cycle_moves_and_deletion(self):
        root = self.team("Root")
        path = [root]
        for level in range(2, 6):
            path.append(self.team(f"Level {level}", path[-1]))
        spare = self.team("Second root")
        self.error(400, "team_too_deep", "POST", self.teams, {"name": "Six", "parent_team_id": path[-1]})
        self.error(400, "team_too_deep", "PATCH", f"{self.teams}/{root}", {"parent_team_id": spare})
        for parent in (root, path[-1]):
            self.error(400, "team_cycle", "PATCH", f"{self.teams}/{root}", {"parent_team_id": parent})
        self.error(409, "team_not_empty", "DELETE", f"{self.teams}/{root}")
        moved = self.call(200, "PATCH", f"{self.teams}/{path[1]}",
                          {"parent_team_id": spare, "name": "Moved"})["team"]
        self.assertEqual(moved, {"id": path[1], "name": "Moved", "parent_team_id": spare})
        self.call(204, "DELETE", f"{self.teams}/{root}")
        detached = self.call(200, "PATCH", f"{self.teams}/{path[1]}", {"parent_team_id": None})["team"]
        self.assertIsNone(detached["parent_team_id"])
        self.api.event(self.org, self.owner["token"], team_id=spare)
        self.error(409, "team_not_empty", "DELETE", f"{self.teams}/{spare}")

        staff = self.staff()
        first = self.call(200, "GET", self.teams + "?limit=2", user=staff)
        self.assertEqual([r["id"] for r in first["items"]], path[1:3])
        rest = self.call(200, "GET", self.teams + "?cursor=" + first["next_cursor"], user=staff)
        self.assertEqual([r["id"] for r in rest["items"]], path[3:] + [spare])
        self.error(403, "forbidden", "PATCH", f"{self.teams}/{spare}", {"name": "Staff edit"}, staff)
        self.error(403, "forbidden", "DELETE", f"{self.teams}/{spare}", user=staff)
        self.error(403, "forbidden", "POST", self.teams, {"name": "Staff root"}, staff)

    def test_delegated_memberships_and_tenant_boundaries(self):
        lead, target, other = self.staff(), self.staff(), self.staff()
        region, sibling = self.team("Region"), self.team("Other region")
        left = self.team("Left", region)
        self.join(region, lead, "lead")
        self.join(sibling, lead, "lead")
        right = self.team("Right", region, lead)
        grandchild = self.team("Stage", left, lead)
        values = {"user_id": target["user"]["id"], "role": "member"}

        self.error(403, "forbidden", "POST", self.members(right), values, lead)
        self.join(sibling, target, "member")
        self.error(403, "forbidden", "POST", self.members(right), values, lead)
        self.join(left, target, "member")
        self.join(right, target, "lead", lead)
        self.join(grandchild, target, "member", lead)
        self.error(409, "already_member", "POST", self.members(right), values, lead)
        self.assertEqual(self.call(200, "GET", self.members(right), user=other)["items"],
                         [{"user": target["user"], "role": "lead"}])
        self.call(204, "DELETE", self.members(right) + "/" + target["user"]["id"], user=lead)
        self.error(404, "not_found", "DELETE", self.members(right) + "/" + target["user"]["id"], user=lead)

        self.call(204, "DELETE", self.members(sibling) + "/" + lead["user"]["id"], user=lead)
        self.error(403, "forbidden", "DELETE", self.members(region) + "/" + lead["user"]["id"], user=lead)
        self.join(left, other, "member")
        self.error(403, "forbidden", "DELETE", self.members(left) + "/" + other["user"]["id"], user=lead)
        self.error(403, "forbidden", "POST", self.teams, {"name": "Other child", "parent_team_id": sibling}, lead)
        self.error(403, "forbidden", "POST", self.teams, {"name": "Root"}, lead)

        outsider = self.api.user()
        unknown = {"user_id": outsider["user"]["id"], "role": "lead"}
        self.error(404, "not_found", "POST", self.members(region), unknown)
        self.error(404, "not_found", "GET", self.members(region), user=outsider)
        foreign_org = self.api.org(outsider["token"])["id"]
        foreign_path = f"/api/orgs/{foreign_org}/teams"
        foreign = self.call(201, "POST", foreign_path, {"name": "Foreign"}, outsider)["team"]["id"]
        self.error(404, "not_found", "GET", self.members(foreign), user=other)
        self.error(404, "not_found", "POST", self.teams, {"name": "Child", "parent_team_id": foreign}, lead)
        self.error(404, "not_found", "PATCH", f"{self.teams}/{region}", {"parent_team_id": foreign}, lead)
        self.call(204, "DELETE", f"/api/orgs/{self.org}/members/" + target["user"]["id"])
        self.call(201, "POST", f"/api/orgs/{self.org}/members",
                  {"email": target["user"]["email"], "role": "staff"})
        self.assertEqual(self.call(200, "GET", self.members(sibling))["items"], [])
        self.call(204, "DELETE", f"{self.teams}/{grandchild}")

    def test_concurrent_lead_removals_preserve_last_team(self):
        lead, target = self.staff(), self.staff()
        root = self.team("Venue")
        first, second = self.team("Hall A", root), self.team("Hall B", root)
        self.join(root, lead, "lead")
        self.join(first, target, "member")
        self.join(second, target, "member", lead)
        barrier = Barrier(2, timeout=5)

        def remove(team):
            barrier.wait()
            return self.api.call("DELETE", self.members(team) + "/" + target["user"]["id"], token=lead["token"])[0]

        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(remove, [first, second]), [204, 403])
        remaining = [team for team in (first, second) if self.call(200, "GET", self.members(team))["items"]]
        self.assertEqual(len(remaining), 1)
        self.call(204, "DELETE", f"{self.teams}/{remaining[0]}")
        self.error(403, "forbidden", "POST", self.members(root), {"user_id": target["user"]["id"], "role": "lead"}, lead)
