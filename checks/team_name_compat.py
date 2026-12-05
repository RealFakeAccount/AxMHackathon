"""Exercise a team page containing names saved before the shorter input limit."""
import json
import secrets
import unittest

from app import create_app
from app.db import connection


class TeamNameCompatibility(unittest.TestCase):
    def test_legacy_names_remain_readable_moveable_and_renameable(self):
        client = create_app().test_client()
        registered = client.post("/api/auth/register", json={"email": secrets.token_hex(12) + "@example.test",
                                 "name": "Owner", "password": secrets.token_urlsafe(24)})
        self.assertEqual(registered.status_code, 201)
        headers = {"Authorization": "Bearer " + registered.json["token"]}
        created = client.post("/api/orgs", json={"name": "Venue", "slug": secrets.token_hex(8)}, headers=headers)
        self.assertEqual(created.status_code, 201)
        org_id = created.json["org"]["id"]
        path = f"/api/orgs/{org_id}/teams"
        names = ["🎟" * 513 + '"', "Second " + "🎟" * 513]
        with connection() as conn:
            ids = [conn.execute("INSERT INTO teams(org_id,name) VALUES (%s,%s) RETURNING id",
                                (org_id, name)).fetchone()["id"] for name in names]
        parent = client.post(path, json={"name": "Root"}, headers=headers)
        self.assertEqual(parent.status_code, 201)
        root = parent.json["team"]
        with client.get(path + "?limit=2", headers=headers, buffered=False) as response:
            self.assertEqual(response.status_code, 200)
            moved = client.patch(f"{path}/{ids[0]}", json={"parent_team_id": root["id"]}, headers=headers)
            self.assertEqual(moved.status_code, 200)
            self.assertEqual(moved.json["team"], {"id": ids[0], "name": names[0], "parent_team_id": root["id"]})
            renamed = client.patch(f"{path}/{ids[1]}", json={"name": "Renamed"}, headers=headers)
            self.assertEqual(renamed.status_code, 200)
            chunks = list(response.response)
            self.assertGreater(len(chunks), 1)
            first = json.loads(b"".join(chunks))
        self.assertEqual(first["items"], [{"id": team_id, "name": name, "parent_team_id": None}
                                           for team_id, name in zip(ids, names)])
        rest = client.get(path, query_string={"cursor": first["next_cursor"]}, headers=headers)
        self.assertEqual(rest.json, {"items": [root], "next_cursor": None})
        self.assertEqual([t["name"] for t in client.get(path, headers=headers).json["items"]],
                         [names[0], "Renamed", "Root"])


if __name__ == "__main__":
    unittest.main()
