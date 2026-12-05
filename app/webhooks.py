"""Transactional webhook fan-out and durable, bounded delivery attempts."""
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import secrets
import socket
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

from flask import Blueprint

from .common import auth, body, fail, no_body, page, uid, utc
from .db import connection, db
from .team_access import access, access_for_write

bp = Blueprint("webhooks", __name__)
EVENTS = {"order.paid", "order.refunded", "ticket.checked_in", "ticket.transferred",
          "waitlist.promoted", "event.cancelled"}
DNS_POOL = ThreadPoolExecutor(max_workers=4)
DNS_SLOTS = threading.BoundedSemaphore(8)
TIMEOUT = 5.0


class InvalidDestination(ValueError):
    pass


def _resolve(host, port, deadline):
    # Bound both wall time and outstanding work when the platform resolver stalls.
    if not DNS_SLOTS.acquire(timeout=max(0.0, deadline - time.monotonic())):
        raise InvalidDestination()
    try:
        future = DNS_POOL.submit(socket.getaddrinfo, host, port, 0, socket.SOCK_STREAM)
    except RuntimeError:
        DNS_SLOTS.release()
        raise InvalidDestination() from None
    future.add_done_callback(lambda _: DNS_SLOTS.release())
    try:
        return future.result(timeout=max(0.0, deadline - time.monotonic()))
    except (OSError, UnicodeError, FutureTimeoutError):
        future.cancel()
        raise InvalidDestination() from None


def _permitted_ip(address):
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return _permitted_ip(str(ip.ipv4_mapped))
        if ip.sixtofour or ip.teredo:
            return False
        if ip in ipaddress.IPv6Network("64:ff9b::/96"):
            return _permitted_ip(str(ipaddress.IPv4Address(int(ip) & 0xffffffff)))
    return ip.is_global and not ip.is_multicast and str(ip) != "168.63.129.16"


def _destination(url, deadline):
    if (not isinstance(url, str) or not 1 <= len(url) <= 8192 or "\\" in url
            or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url)):
        raise InvalidDestination()
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if (parts.scheme not in {"http", "https"} or not host or parts.username is not None
                or parts.password is not None or parts.fragment or "%" in host):
            raise InvalidDestination()
        supplied_host = host.lower()
        host = host.encode("idna").decode("ascii")
        if parts.port == 0:
            raise InvalidDestination()
        port = parts.port or (443 if parts.scheme == "https" else 80)
        addresses = _resolve(host, port, deadline)
        allowed = {s.strip().lower() for s in os.environ.get("WEBHOOK_ALLOWED_HOSTS", "").split(",")}
        if not addresses or (supplied_host not in allowed
                and any(not _permitted_ip(addr[4][0]) for addr in addresses)):
            raise InvalidDestination()
    except (UnicodeError, ValueError) as exc:
        raise InvalidDestination() from exc
    return parts, host, port, addresses


def _hook_json(row):
    return {**{k: row[k] for k in ("id", "org_id", "url", "events")}, "created_at": utc(row["created_at"])}


def _subscription_lead(conn, org_id, hook_id=None, *, write=False):
    """Return the lead's identity, or None for organization-wide owner access."""
    scope = access_for_write(conn, org_id) if write else access(conn, org_id, auth(conn)["id"])
    if hook_id is not None:
        hook = conn.execute("SELECT lead_user_id FROM webhooks WHERE org_id=%s AND id=%s",
                            (org_id, hook_id)).fetchone()
        if not hook:
            fail(404)
    if scope.role == "owner":
        return None
    if not scope.led:
        fail(403)
    if hook_id is not None and hook["lead_user_id"] != scope.user_id:
        fail(404)
    return scope.user_id


@bp.post("/orgs/<org_id>/webhooks")
def create(org_id):
    with connection() as preflight:
        _subscription_lead(preflight, org_id)
    values = body({"url", "events"}, {"url", "events"})
    events = values["events"]
    if (not isinstance(events, list) or not events
            or any(not isinstance(event, str) or event not in EVENTS for event in events)):
        fail(400)
    try:
        _destination(values["url"], time.monotonic() + TIMEOUT)
    except InvalidDestination:
        fail(400, message="Invalid webhook destination.")
    # Resolve the destination before taking the shared organization and session locks.
    conn = db()
    lead_id = _subscription_lead(conn, org_id, write=True)
    secret = secrets.token_urlsafe(32)
    hook = conn.execute(
        """INSERT INTO webhooks (org_id, url, events, secret, lead_user_id) VALUES (%s,%s,%s,%s,%s)
           RETURNING id, org_id, url, events, created_at""",
        (org_id, values["url"], list(dict.fromkeys(events)), secret, lead_id),
    ).fetchone()
    return {"webhook": _hook_json(hook), "secret": secret}, 201


@bp.get("/orgs/<org_id>/webhooks")
def list_hooks(org_id):
    conn = db()
    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    lead_id = _subscription_lead(conn, org_id)
    return page(conn, """SELECT id,org_id,url,events,created_at FROM webhooks WHERE org_id=%s
                         AND (%s::text IS NULL OR lead_user_id=%s)""", (org_id, lead_id, lead_id),
                serialize=_hook_json)


@bp.delete("/orgs/<org_id>/webhooks/<hook_id>")
def delete(org_id, hook_id):
    conn = db()
    _subscription_lead(conn, org_id, hook_id)
    no_body()
    _subscription_lead(conn, org_id, hook_id, write=True)
    if not conn.execute("DELETE FROM webhooks WHERE org_id=%s AND id=%s", (org_id, hook_id)).rowcount:
        fail(404, "not_found")
    return "", 204


@bp.get("/orgs/<org_id>/webhooks/<hook_id>/deliveries")
def deliveries(org_id, hook_id):
    conn = db()
    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    _subscription_lead(conn, org_id, hook_id)
    return page(conn, """SELECT id,event_id,attempt,status_code,created_at FROM webhook_attempts
                         WHERE webhook_id=%s""", (hook_id,),
                serialize=lambda row: {**row, "created_at": utc(row["created_at"])})


def _public_payload(value):
    if isinstance(value, datetime):
        return utc(value)
    if isinstance(value, dict):
        return {key: _public_payload(item) for key, item in value.items()
                if key not in {"code", "ticket_code", "secret", "password_hash", "token", "card_number"}}
    if isinstance(value, (list, tuple)):
        return [_public_payload(item) for item in value]
    return value


def _notification(event_type, data):
    event_id = uid()
    now = datetime.now(timezone.utc)
    envelope = {"id": event_id, "type": event_type, "created_at": utc(now), "data": _public_payload(data)}
    return event_id, json.dumps(envelope, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


# The brief requires one logical delivery per eligible subscription and specifies
# no subscription quota. The Teams addendum evaluates lead scope when the event fires.
_ELIGIBLE_HOOKS = """
    FROM webhooks h WHERE h.org_id=%s AND h.events && %s::text[]
    AND (h.lead_user_id IS NULL OR EXISTS (
        SELECT 1 FROM events e
        JOIN team_ancestry a ON a.org_id=e.org_id AND a.descendant_id=e.team_id
        JOIN team_memberships m ON m.org_id=a.org_id AND m.team_id=a.ancestor_id
        WHERE e.id=%s AND e.org_id=h.org_id AND m.user_id=h.lead_user_id AND m.role='lead'
    )) ORDER BY h.id FOR KEY SHARE OF h"""


def emit(conn, org_id, catalog_event_id, event_type, data):
    conn.execute("INSERT INTO webhook_jobs (webhook_id, event_id, payload) SELECT h.id,%s,%s " + _ELIGIBLE_HOOKS,
                 (*_notification(event_type, data), org_id, [event_type], catalog_event_id))


def cancellation_recipients(conn, org_id, catalog_event_id):
    # Refunds and cancellation come from one action. Lock its recipients once so
    # concurrent changes to subscriptions cannot split the batch.
    recipients = {"order.refunded": [], "event.cancelled": []}
    hooks = conn.execute("SELECT h.id, h.events " + _ELIGIBLE_HOOKS,
                         (org_id, list(recipients), catalog_event_id))
    for hook in hooks:
        for event_type in recipients:
            if event_type in hook["events"]:
                recipients[event_type].append(hook["id"])
    return recipients


def enqueue_notifications(conn, hook_ids, event_type, messages):
    with conn.cursor() as cursor:
        cursor.executemany("""INSERT INTO webhook_jobs (webhook_id, event_id, payload)
                              SELECT id,%s,%s FROM unnest(%s::text[]) AS hooks(id)""",
                           ((*_notification(event_type, data), hook_ids) for data in messages))


def _shutdown(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError()
    return remaining


def _send(url, secret, payload):
    deadline = time.monotonic() + TIMEOUT
    parts, host, port, addresses = _destination(url, deadline)
    for family, socktype, proto, _, address in addresses:
        sock = socket.socket(family, socktype, proto)
        try:
            sock.settimeout(_remaining(deadline))
            sock.connect(address)
            break
        except OSError:
            sock.close()
    else:
        raise OSError("Connection failed")
    client = http.client.HTTPConnection(host, port)
    try:
        if parts.scheme == "https":
            sock.settimeout(_remaining(deadline))
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
        client.sock = sock
        sock.settimeout(_remaining(deadline))
        timer = threading.Timer(_remaining(deadline), _shutdown, (sock,))
        timer.daemon = True
        timer.start()
        try:
            stamp = str(int(time.time()))
            signature = hmac.new(secret.encode(), stamp.encode() + b"." + payload, hashlib.sha256).hexdigest()
            path = quote(parts.path or "/", safe="/:@!$&'()*+,;=-._~%")
            if parts.query:
                path += "?" + quote(parts.query, safe="/?:@!$&'()*+,;=-._~%")
            authority = f"[{host}]" if ":" in host else host
            if port != (443 if parts.scheme == "https" else 80):
                authority += f":{port}"
            client.request("POST", path, payload, {"Host": authority, "Content-Type": "application/json",
                           "X-Gatehouse-Timestamp": stamp, "X-Gatehouse-Signature": "sha256=" + signature})
            response = client.getresponse()
            try:
                return response.status
            finally:
                response.close()
        finally:
            timer.cancel()
    finally:
        client.close()
        sock.close()


def deliver_one():
    # Commit the claim and its attempt before external I/O; other workers can take other jobs.
    with connection() as conn:
        job = conn.execute(
            """SELECT j.id,j.webhook_id,j.event_id,j.payload,j.attempts,h.url,h.secret
               FROM webhook_jobs j JOIN webhooks h ON h.id=j.webhook_id
               WHERE NOT j.done AND j.next_attempt_at <= clock_timestamp()
               ORDER BY j.next_attempt_at,j.id LIMIT 1 FOR KEY SHARE OF h SKIP LOCKED FOR UPDATE OF j SKIP LOCKED"""
        ).fetchone()
        if not job:
            return False
        attempt = job["attempts"] + 1
        conn.execute("""UPDATE webhook_jobs SET attempts=%s,done=%s,
                         next_attempt_at=clock_timestamp()+interval '12 seconds' WHERE id=%s""",
                     (attempt, attempt >= 5, job["id"]))
        record = conn.execute("""INSERT INTO webhook_attempts(webhook_id,event_id,attempt)
                                  VALUES(%s,%s,%s) RETURNING id""",
                              (job["webhook_id"], job["event_id"], attempt)).fetchone()["id"]
    try:
        status = _send(job["url"], job["secret"], bytes(job["payload"]))
    except (ValueError, OSError, http.client.HTTPException):
        status = None
    delay = float(os.environ.get("WEBHOOK_RETRY_BASE_SECONDS", "2")) * (2 ** (attempt - 1))
    done = attempt >= 5 or (status is not None and 200 <= status < 300)
    with connection() as conn:
        conn.execute("""UPDATE webhook_jobs SET done=%s,next_attempt_at=clock_timestamp()+%s*interval '1 second'
                         WHERE id=%s AND attempts=%s""", (done, delay, job["id"], attempt))
        conn.execute("UPDATE webhook_attempts SET status_code=%s WHERE id=%s", (status, record))
    return True
