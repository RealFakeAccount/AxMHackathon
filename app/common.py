"""Shared HTTP contract and tenant-scoped lookups."""
import base64
import binascii
import hashlib
import hmac
import json
import math
import re
import secrets
from datetime import datetime, timezone

from flask import request
from psycopg import DataError
from werkzeug.exceptions import HTTPException


class APIError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


_DEFAULT_CODES = {
    400: "validation_error", 401: "unauthenticated", 402: "payment_declined",
    403: "forbidden", 404: "not_found", 409: "invalid_order_state",
    413: "payload_too_large", 429: "rate_limited",
}


def fail(status, code=None, message=None):
    code = code or _DEFAULT_CODES[status]
    raise APIError(status, code, message or code.replace("_", " ").capitalize())


RESOURCE_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
MAX_PER_ORDER = 1000


def install_errors(app):
    @app.url_value_preprocessor
    def normalize_resource_ids(endpoint, values):
        for name, value in (values or {}).items():
            if name.endswith("_id") and not RESOURCE_ID.fullmatch(value):
                values[name] = ""  # An unissued ID follows the route's ordinary visibility check.

    @app.errorhandler(APIError)
    def api_error(error):
        return {"error": {"code": error.code, "message": error.message}}, error.status

    @app.errorhandler(DataError)
    @app.errorhandler(UnicodeError)
    def invalid_data(error):
        return {"error": {"code": "validation_error", "message": "Invalid input"}}, 400

    @app.errorhandler(HTTPException)
    def http_error(error):
        status = error.code
        code = _DEFAULT_CODES.get(status, "validation_error")
        return {"error": {"code": code, "message": error.name}}, status


def uid():
    return secrets.token_urlsafe(24)


def utc(value):
    if value is None:
        return None
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def text_value(value, max_length=4096, *, empty=False):
    if not isinstance(value, str) or len(value) > max_length or (not empty and not value.strip()):
        fail(400)
    if "\x00" in value:
        fail(400)
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        fail(400)
    return value


def body(allowed, required=()):
    if not request.is_json:
        fail(400)
    try:
        obj = request.get_json(silent=True)
    except (RecursionError, ValueError):
        fail(400)
    if not isinstance(obj, dict) or obj.keys() - set(allowed) or set(required) - obj.keys():
        fail(400)
    pending = [obj]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value.keys())
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, str):
            text_value(value, 1_048_576, empty=True)
        elif isinstance(value, float) and not math.isfinite(value):
            fail(400)
    return obj


def no_body():
    if request.get_data(cache=True):
        body(())


def token_digest():
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", token):
        fail(401)
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def auth(conn, *, lock_session=False):
    query = """SELECT u.id, u.email, u.name FROM users u
               JOIN sessions s ON s.user_id = u.id
               WHERE s.token_hash = %s AND s.expires_at > clock_timestamp()"""
    if lock_session:
        # Logout deletes this row. Concurrent writes can share it through
        # commit, and an earlier logout makes this lookup return no row.
        query += " FOR KEY SHARE OF s"
    user = conn.execute(query, (token_digest(),)).fetchone()
    if not user:
        fail(401)
    return user


def member(conn, org_id, user_id):
    row = conn.execute(
        "SELECT role FROM memberships WHERE org_id = %s AND user_id = %s",
        (org_id, user_id),
    ).fetchone()
    if not row:
        fail(404)
    return row["role"]


def lock_org(conn, org_id, *, shared=False):
    # Membership changes need to exclude role-guarded writes, while foreign-key
    # checks on the organization can proceed in either mode.
    mode = "FOR SHARE" if shared else "FOR NO KEY UPDATE"
    conn.execute(f"SELECT id FROM orgs WHERE id=%s {mode}", (org_id,)).fetchone()


def owner(role):
    if role != "owner":
        fail(403)


EVENT_FIELDS = ("id, org_id, team_id, title, description, timezone, starts_at_local, "
                "ends_at_local, starts_at, ends_at, status, cover_type, created_at, tax_rate_bps")


def org_event(conn, org_id, event_id, lock=False):
    sql = f"SELECT {EVENT_FIELDS} FROM events WHERE org_id = %s AND id = %s"
    if lock:
        sql += " FOR UPDATE"
    row = conn.execute(sql, (org_id, event_id)).fetchone()
    if not row:
        fail(404)
    return row


def default_view(row):
    return {key: utc(value) if isinstance(value, datetime) else value
            for key, value in row.items()}


def _cursor_secret(conn):
    row = conn.execute("SELECT value FROM app_settings WHERE key = 'cursor_secret'").fetchone()
    return row["value"].encode("utf-8")


def _scope():
    filters = sorted((key, value) for key in request.args if key not in {"cursor", "limit"}
                     for value in request.args.getlist(key))
    context = [request.path, filters, request.headers.get("Authorization", "")]
    return hashlib.sha256(json.dumps(context, separators=(",", ":")).encode()).hexdigest()


def _encode_cursor(conn, row):
    data = json.dumps([utc(row["created_at"]), str(row["id"]), _scope()],
                      separators=(",", ":")).encode()
    signature = hmac.digest(_cursor_secret(conn), data, "sha256")
    return base64.urlsafe_b64encode(signature + data).rstrip(b"=").decode("ascii")


def _decode_cursor(conn, cursor):
    if len(cursor) > 1024 or not re.fullmatch(r"[A-Za-z0-9_-]+", cursor):
        fail(400)
    try:
        packed = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        valid_encoding = base64.urlsafe_b64encode(packed).rstrip(b"=").decode() == cursor
        signature, data = packed[:32], packed[32:]
        if not valid_encoding or not hmac.compare_digest(signature, hmac.digest(_cursor_secret(conn), data, "sha256")):
            fail(400)
        timestamp, row_id, scope = json.loads(data)
        if scope != _scope():
            fail(400)
        return datetime.fromisoformat(timestamp.replace("Z", "+00:00")), row_id
    except (ValueError, TypeError, UnicodeError, binascii.Error):
        fail(400)


def pagination(conn):
    raw_limit = request.args.get("limit", "50")
    if not re.fullmatch(r"[0-9]+", raw_limit):
        fail(400)
    digits = raw_limit.lstrip("0")
    if not digits:
        fail(400)
    limit = min(100, int(digits[:3])) if len(digits) < 4 else 100
    cursor = _decode_cursor(conn, request.args["cursor"]) if "cursor" in request.args else None
    return limit, cursor


def page(conn, select_sql, params=(), *, serialize=None, bounds=None):
    limit, cursor = bounds if bounds is not None else pagination(conn)
    sql = f"SELECT * FROM ({select_sql}) AS listing"
    values = list(params)
    if cursor is not None:
        sql += " WHERE (listing.created_at, listing.id) > (%s, %s)"
        values.extend(cursor)
    rows = conn.execute(sql + " ORDER BY listing.created_at, listing.id LIMIT %s",
                        (*values, limit + 1)).fetchall()
    cursor = _encode_cursor(conn, rows[limit - 1]) if len(rows) > limit else None
    convert = serialize or default_view
    return {"items": [convert(row) for row in rows[:limit]], "next_cursor": cursor}
