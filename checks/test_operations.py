"""Black-box door, import, cover, and webhook checks against a running Gatehouse API."""
import base64
import csv
import hashlib
import hmac
import io
import json
import os
import struct
import subprocess
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
import zlib
from concurrent.futures import ThreadPoolExecutor

from checks.client import Client


def pixel(red):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    data = zlib.compress(bytes([0, red, 0, 0]))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", data) + chunk(b"IEND", b"")


def raw_call(method, path, token=None, data=None, headers=None):
    base = os.environ.get("GATEHOUSE_URL", "http://127.0.0.1:8080").rstrip("/")
    values = dict(headers or {})
    if token:
        values["Authorization"] = "Bearer " + token
    req = urllib.request.Request(base + path, method=method, data=data, headers=values)
    try:
        response = urllib.request.urlopen(req, timeout=8)
    except urllib.error.HTTPError as exc:
        response = exc
    with response:
        raw = response.read()
        mime = response.headers.get_content_type()
        return response.status, mime, json.loads(raw) if mime == "application/json" else raw


def upload(method, path, token, content, *, filename="attendees.csv", media_type="text/csv"):
    boundary = "gatehouse-" + uuid.uuid4().hex
    prefix = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
              f'Content-Type: {media_type}\r\n\r\n').encode()
    raw = prefix + content + f"\r\n--{boundary}--\r\n".encode()
    return raw_call(method, path, token, raw, {"Content-Type": "multipart/form-data; boundary=" + boundary})


class DoorFixture(unittest.TestCase):
    def setUp(self):
        self.client = Client()
        self.token = self.client.user("Organizer")["token"]
        self.org = self.client.org(self.token)["id"]
        self.event = self.client.event(self.org, self.token)["id"]
        self.tt = self.client.ticket_type(self.org, self.event, self.token,
                                          name="Standard", price_cents=1500, quantity=3)
        self.path = f"/api/orgs/{self.org}/events/{self.event}"
        self.hooks = f"/api/orgs/{self.org}/webhooks"

    def admit(self, rows):
        return upload("POST", self.path + "/attendees/import", self.token,
                      ("email,name,ticket_type\r\n" + rows).encode())


class Operations(DoorFixture):
    def test_csv_checkin_and_visibility(self):
        outsider = self.client.user()["token"]
        self.assertEqual(self.admit(
            'door1@example.com,"=SUM(1,2)",Standard\r\n'
            'bad-address,Example,Standard\r\ndoor3@example.com,Rate%_One,Standard\r\n'
        )[2]["errors"][0]["row"], 2)
        status, listed = self.client.call("GET", self.path + "/attendees", token=self.token)
        self.assertEqual(status, 200)
        self.assertEqual(len(listed["items"]), 2)
        self.assertTrue(all(ticket["order_id"] is None and ticket["price_cents"] == 0 for ticket in listed["items"]))
        status, filtered = self.client.call("GET", self.path + "/attendees?q=%25_", token=self.token)
        self.assertEqual([r["holder_name"] for r in filtered["items"]], ["Rate%_One"])
        code = listed["items"][0]["code"]
        status, hidden = self.client.call("POST", self.path + "/check-in", {"code": code}, outsider)
        self.assertEqual((status, hidden["error"]["code"]), (404, "not_found"))
        barrier = threading.Barrier(2, timeout=5)

        def scan(_):
            barrier.wait()
            return self.client.call("POST", self.path + "/check-in", {"code": code}, self.token)

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = dict(workers.map(scan, range(2)))
        self.assertEqual(set(results), {200, 409})
        self.assertEqual(results[409]["error"]["code"], "already_checked_in")
        self.assertTrue(results[200]["ticket"]["checked_in_at"].endswith("Z"))
        status, mime, raw = raw_call("GET", self.path + "/attendees.csv", self.token)
        self.assertEqual((status, mime), (200, "text/csv"))
        rows = list(csv.DictReader(io.StringIO(raw.decode())))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["status"], "checked_in")
        self.assertFalse(rows[0]["name"].startswith("="))
        self.assertEqual(rows[0]["ticket_id"], results[200]["ticket"]["id"])

    def test_csv_atomic_capacity_and_size(self):
        rows = "test@example.com,Example,Standard\n"
        status, _, err = self.admit(rows * 4)
        self.assertEqual((status, err["error"]["code"]), (409, "sold_out"))
        status, event = self.client.call("GET", self.path, token=self.token)
        self.assertEqual(event["ticket_types"][0]["remaining"], 3)
        status, _, err = self.admit(rows * 1001)
        self.assertEqual((status, err["error"]["code"]), (413, "payload_too_large"))
        status, _, err = upload("POST", self.path + "/attendees/import", self.token, b"x" * 1_048_577)
        self.assertEqual((status, err["error"]["code"]), (413, "payload_too_large"))
        self.assertEqual(self.client.call("GET", self.path + "/attendees", token=self.token)[1]["items"], [])

    def test_cover_sniffing_replacement_and_visibility(self):
        private = self.path + "/cover"
        public = f"/api/events/{self.event}/cover"
        status, _, first = upload("PUT", private, self.token, pixel(0), filename="x.txt", media_type="text/plain")
        self.assertEqual(status, 200)
        self.assertTrue(first["cover_url"].endswith(public))
        self.assertEqual(raw_call("GET", public)[0], 404)
        self.client.publish(self.org, self.event, self.token)
        self.assertEqual(raw_call("GET", public), (200, "image/png", pixel(0)))
        status, _, err = upload("PUT", private, self.token, b"plain text", filename="x.png", media_type="image/png")
        self.assertEqual((status, err["error"]["code"]), (400, "unsupported_media_type"))
        status, _, err = upload("PUT", private, self.token, b"x" * 5_242_881)
        self.assertEqual((status, err["error"]["code"]), (413, "payload_too_large"))
        jpeg = base64.b64decode(
            "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0a"
            "HBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAABAAAAAAAA"
            "AAAAAAAAAAAACP/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AP7//2Q==")
        self.assertEqual(upload("PUT", private, self.token, jpeg, filename="x.png", media_type="image/png")[0], 200)
        self.assertEqual(raw_call("GET", public), (200, "image/jpeg", jpeg))

    def test_webhook_destinations_and_permissions(self):
        outsider = self.client.user()["token"]
        payload = {"url": "http://127.0.0.1/", "events": ["order.paid"]}
        status, error = self.client.call("POST", self.hooks, payload, outsider)
        self.assertEqual((status, error["error"]["code"]), (404, "not_found"))
        status, error = self.client.call("POST", self.hooks, payload, self.token)
        self.assertEqual((status, error["error"]["code"]), (400, "validation_error"))
        self.assertEqual(self.client.call("GET", self.hooks, token=self.token)[1]["items"], [])


@unittest.skipUnless(os.environ.get("GATEHOUSE_TEST_RECEIVER") == "1",
                     "Run with checks/compose.receiver.yml and GATEHOUSE_TEST_RECEIVER=1")
class WebhookDelivery(DoorFixture):
    def register_and_scan(self, mode):
        key = uuid.uuid4().hex
        target = os.getenv("GATEHOUSE_RECEIVER_TARGET", "http://receiver:8090")
        api = os.getenv("GATEHOUSE_RECEIVER_URL", "http://127.0.0.1:" + os.getenv("GATEHOUSE_RECEIVER_PORT", "18090"))
        status, registered = self.client.call("POST", self.hooks, {
            "url": target + "/deliver/" + mode + "/" + key, "events": ["ticket.checked_in"],
        }, self.token)
        self.assertEqual(status, 201, registered)
        secret = registered["secret"]
        hook_id = registered["webhook"]["id"]
        self.assertNotIn("secret", registered["webhook"])
        listing = self.client.call("GET", self.hooks, token=self.token)[1]
        self.assertNotIn("secret", listing["items"][0])
        self.assertEqual(self.admit("webhook@example.com,Example,Standard\n")[0], 200)
        ticket = self.client.call("GET", self.path + "/attendees", token=self.token)[1]["items"][0]
        status, _ = self.client.call("POST", self.path + "/check-in", {"code": ticket["code"]}, self.token)
        self.assertEqual(status, 200)
        status, _ = self.client.call("POST", self.path + "/check-in", {"code": ticket["code"]}, self.token)
        self.assertEqual(status, 409)
        return api + "/records/" + mode + "/" + key, hook_id, secret, ticket

    def attempts(self, hook_id):
        return self.client.expect(200, "GET", f"{self.hooks}/{hook_id}/deliveries", token=self.token)["items"]

    def test_subscription_deletion_racing_checkin(self):
        target = os.getenv("GATEHOUSE_RECEIVER_TARGET", "http://receiver:8090")
        self.assertEqual(self.admit("race@example.com,Example,Standard\n")[0], 200)
        code = self.client.expect(200, "GET", self.path + "/attendees", token=self.token)["items"][0]["code"]
        hook = self.client.expect(201, "POST", self.hooks, {"url": target + "/deliver/ok/" + uuid.uuid4().hex,
                                  "events": ["ticket.checked_in"]}, self.token)["webhook"]["id"]
        barrier = threading.Barrier(2, timeout=5)

        def operate(args):
            barrier.wait()
            return self.client.call(*args)[0]

        with ThreadPoolExecutor(max_workers=2) as workers:
            statuses = list(workers.map(operate, [
                ("DELETE", self.hooks + "/" + hook, None, self.token),
                ("POST", self.path + "/check-in", {"code": code}, self.token),
            ]))
        self.assertEqual(statuses, [204, 200])
        self.assertEqual(self.client.expect(200, "GET", self.hooks, token=self.token)["items"], [])
        attendees = self.client.expect(200, "GET", self.path + "/attendees", token=self.token)
        self.assertEqual(attendees["items"][0]["status"], "checked_in")

    def test_redirect_recorded_without_following(self):
        record_url, hook_id, _, _ = self.register_and_scan("redirect")
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            attempts = self.attempts(hook_id)
            if attempts and attempts[0]["status_code"] == 302:
                break
            time.sleep(.1)
        else:
            self.fail("Expected a recorded HTTP redirect")
        self.client.expect(204, "DELETE", self.hooks + "/" + hook_id, token=self.token)
        with urllib.request.urlopen(record_url.replace("/records/redirect/", "/records/ok/"), timeout=3) as response:
            self.assertEqual(json.load(response), [])

    def test_retry_signature_and_redaction(self):
        record_url, hook_id, secret, ticket = self.register_and_scan("retry")
        deadline = time.monotonic() + 18
        while time.monotonic() < deadline:
            attempts = self.attempts(hook_id)
            if [a["status_code"] for a in attempts] == [503, 204]:
                break
            time.sleep(.1)
        else:
            self.fail("Expected a failed attempt followed by a successful delivery")
        with urllib.request.urlopen(record_url, timeout=3) as response:
            records = json.load(response)
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["raw"], records[1]["raw"])
        for record in records:
            raw = base64.b64decode(record["raw"])
            expected = hmac.new(secret.encode(), record["timestamp"].encode("ascii") + b"." + raw, hashlib.sha256)
            self.assertEqual(record["signature"], "sha256=" + expected.hexdigest())
            envelope = json.loads(raw)
            self.assertEqual(envelope["type"], "ticket.checked_in")
            self.assertEqual(envelope["data"]["ticket"]["id"], ticket["id"])
            self.assertNotIn(ticket["code"], raw.decode())
        self.assertGreaterEqual(records[1]["received"] - records[0]["received"], .9)
        self.assertEqual(self.client.call("DELETE", f"{self.hooks}/{hook_id}", token=self.token)[0], 204)

    def test_retry_backoff_and_five_attempt_cap(self):
        record_url, hook_id, _, _ = self.register_and_scan("fail")
        deadline = time.monotonic() + 35
        project = os.getenv("GATEHOUSE_RESTART_TEST_PROJECT")
        while time.monotonic() < deadline:
            attempts = self.attempts(hook_id)
            if project and attempts and attempts[0]["status_code"] == 503:
                subprocess.run(["docker", "compose", "-p", project, "-f", "docker-compose.yml", "-f",
                                "checks/compose.receiver.yml", "restart", "worker"], check=True, timeout=20)
                project = None
            if [a["status_code"] for a in attempts] == [503] * 5:
                break
            time.sleep(.2)
        else:
            self.fail("Expected five recorded failed attempts")
        with urllib.request.urlopen(record_url, timeout=3) as response:
            records = json.load(response)
        self.assertEqual(len(records), 5)
        self.assertEqual(len({r["raw"] for r in records}), 1)
        for prev, curr, delay in zip(records, records[1:], [1, 2, 4, 8]):
            self.assertGreaterEqual(curr["received"] - prev["received"], delay - .1)
        # A sixth attempt would be due sixteen seconds after the fifth failure.
        time.sleep(17)
        self.assertEqual(len(self.attempts(hook_id)), 5)
        with urllib.request.urlopen(record_url, timeout=3) as response:
            self.assertEqual(len(json.load(response)), 5)
