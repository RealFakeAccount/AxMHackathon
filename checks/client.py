"""Black-box client for the public Gatehouse API. All fixtures belong to the test."""
import json
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.request import Request, urlopen

class Client:
    def __init__(self, base=None):
        self.base = (base or os.getenv("GATEHOUSE_URL", "http://127.0.0.1:8080")).rstrip("/")

    def call(self, method, path, body=None, token=None, headers=None):
        headers = dict(headers or {})
        if token:
            headers["Authorization"] = "Bearer " + token
        if body is not None and not isinstance(body, bytes):
            body = json.dumps(body).encode()
            headers.setdefault("Content-Type", "application/json")
        request = Request(self.base + path, data=body, headers=headers, method=method)
        try:
            response = urlopen(request, timeout=12)
        except HTTPError as error:
            response = error
        with response:
            data = response.read()
            if data and response.headers.get_content_type() == "application/json":
                data = json.loads(data)
            return response.status, data

    def expect(self, status, *args, **kwargs):
        actual, result = self.call(*args, **kwargs)
        if actual != status:
            raise AssertionError(f"{args[0]} {args[1]} returned {actual}, expected {status}")
        return result

    def user(self, name="User", password=None):
        email = f"{uuid.uuid4().hex}@example.test"
        fields = {"email": email, "name": name, "password": password or secrets.token_urlsafe(24)}
        return self.expect(201, "POST", "/api/auth/register", fields)

    def org(self, token):
        return self.expect(201, "POST", "/api/orgs", {"name": "Test venue", "slug": uuid.uuid4().hex},
                           token)["org"]

    def event(self, org_id, token, **overrides):
        start = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) + timedelta(days=365)
        fields = {"title": "Test show", "description": "Admission", "timezone": "UTC",
                  "starts_at_local": start.isoformat(), "ends_at_local": (start + timedelta(hours=1)).isoformat()}
        return self.expect(201, "POST", f"/api/orgs/{org_id}/events", fields | overrides, token)["event"]

    def ticket_type(self, org_id, event_id, token, **overrides):
        fields = {"name": "General", "quantity": 1, "price_cents": 2500}
        return self.expect(201, "POST", f"/api/orgs/{org_id}/events/{event_id}/ticket-types",
                           fields | overrides, token)["ticket_type"]

    def publish(self, org_id, event_id, token):
        return self.expect(200, "POST", f"/api/orgs/{org_id}/events/{event_id}/publish", token=token)["event"]
