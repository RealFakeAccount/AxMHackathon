import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import Blueprint, request

from . import seats
from .common import (APIError, EVENT_FIELDS, MAX_PER_ORDER, RESOURCE_ID, auth, body, fail,
                     no_body, org_event, page, pagination, text_value, utc)
from .db import db
from .team_access import access, access_for_write, scoped_event


bp = Blueprint("catalog", __name__)
EVENT_REQUIRED = {"title", "description", "timezone", "starts_at_local", "ends_at_local"}
EVENT_INPUTS = EVENT_REQUIRED | {"team_id", "tax_rate_bps"}
TYPE_INPUTS = {"name", "price_cents", "fee_cents", "quantity", "seats", "max_per_order", "sales_start", "sales_end"}
TYPE_FIELDS = "id,event_id,name,price_cents,fee_cents,quantity,max_per_order,sales_start,sales_end,allocated,seated"
WALL_TIME = r"\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d(?:\.\d{1,6})?)?"


def local_text(value):
    if value.microsecond:
        return value.isoformat(timespec="microseconds")
    return value.isoformat(timespec="seconds" if value.second else "minutes")


def event_view(row):
    result = {k: row[k] for k in ("id","org_id","team_id","title","description","timezone","status","tax_rate_bps")}
    result.update({k: local_text(row[k]) for k in ("starts_at_local","ends_at_local")})
    result.update({k: utc(row[k]) for k in ("starts_at","ends_at")})
    result["cover_url"] = f"/api/events/{row['id']}/cover" if row["cover_type"] else None
    return result


def ticket_type_view(row):
    result = {k: row[k] for k in ("id","event_id","name","price_cents","fee_cents","quantity","max_per_order","seated")}
    result.update({k: utc(row[k]) for k in ("sales_start","sales_end")})
    result["remaining"] = row["quantity"] - row["allocated"]
    return result


def parse_zone(value):
    name = text_value(value, 256)
    try:
        return ZoneInfo(name)
    except (OSError, ValueError, ZoneInfoNotFoundError):
        fail(400, message="Unknown time zone")


def local_time(value, zone):
    if isinstance(value, datetime):
        wall = value
    else:
        if not re.fullmatch(WALL_TIME, text_value(value, 32)):
            fail(400)
        try:
            wall = datetime.fromisoformat(value)
        except ValueError:
            fail(400)
    try:
        # fold=0 chooses the earlier instant; imaginary times fail the UTC round trip.
        instant = wall.replace(tzinfo=zone, fold=0).astimezone(timezone.utc)
        if instant.astimezone(zone).replace(tzinfo=None) != wall:
            fail(400, "invalid_local_time")
    except (OverflowError, ValueError):
        fail(400)
    return wall, instant


def event_values(data):
    title = text_value(data["title"], 512)
    description = text_value(data["description"], 65536, empty=True)
    zone = parse_zone(data["timezone"])
    start_wall, start = local_time(data["starts_at_local"], zone)
    end_wall, end = local_time(data["ends_at_local"], zone)
    if end <= start:
        fail(400, message="Event must end after it starts")
    tax = bounded_integer(data.get("tax_rate_bps", 0), 0, 2500)
    return title, description, data["timezone"], start_wall, end_wall, start, end, tax


def bounded_integer(value, lo, hi):
    if type(value) is not int or not lo <= value <= hi:
        fail(400)
    return value


def sales_time(value):
    if value is None or isinstance(value, datetime):
        return value
    value = text_value(value, 40)
    if not re.fullmatch(WALL_TIME + r"(?:Z|[+-]00:00)", value):
        fail(400, message="Expected a UTC timestamp")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        fail(400)


def type_values(data):
    name = text_value(data["name"], 512)
    price = bounded_integer(data["price_cents"], 0, 100_000_000)
    quantity = bounded_integer(data["quantity"], 1, 1_000_000)
    max_count = bounded_integer(data.get("max_per_order", 10), 1, MAX_PER_ORDER)
    start = sales_time(data.get("sales_start"))
    end = sales_time(data.get("sales_end"))
    if start and end and end < start:
        fail(400, message="Sales end precedes sales start")
    fee = bounded_integer(data.get("fee_cents", 0), 0, 100_000_000)
    return name, price, quantity, max_count, start, end, fee


def require_active(event):
    if event["status"] == "cancelled":
        fail(409, "event_cancelled")


def refresh_expirations(conn, event):
    from .inventory import expire_event
    expire_event(conn, event)


def detail(conn, event, public=False):
    # Reads only take the write lock when a hold is actually due for release.
    due = conn.execute("""SELECT 1 FROM orders WHERE event_id=%s AND status='pending'
                          AND expires_at<=clock_timestamp() LIMIT 1""", (event["id"],)).fetchone()
    if due:
        if public:
            event = org_event(conn, event["org_id"], event["id"], lock=True)
            if event["status"] != "published":
                fail(404)
        else:
            # Expiring holds needs a writable transaction and current authorization.
            conn.commit()
            _, event = staff_event(conn, event["org_id"], event["id"], lock=True)
        refresh_expirations(conn, event)
    types = conn.execute(f"""SELECT {TYPE_FIELDS} FROM ticket_types WHERE event_id=%s
                             ORDER BY created_at,id""", (event["id"],)).fetchall()
    return {"event": event_view(event), "ticket_types": [ticket_type_view(t) for t in types]}


def staff_event(conn, org_id, event_id, *, lock=False):
    scope = access_for_write(conn, org_id) if lock else access(conn, org_id, auth(conn)["id"])
    return scope, scoped_event(conn, scope, org_id, event_id, lock=lock)


def assigned_team(conn, org_id, scope, data, event=None):
    current = event["team_id"] if event else None
    team_id = data.get("team_id", current)
    if team_id == current:
        return current
    if team_id is not None:
        if not isinstance(team_id, str):
            fail(400)
        if not RESOURCE_ID.fullmatch(team_id) or not conn.execute(
            "SELECT 1 FROM teams WHERE org_id=%s AND id=%s", (org_id, team_id)
        ).fetchone():
            fail(404)
    if event is None:
        allowed = scope.covers(team_id)
    else:
        allowed = scope.role == "owner" or (scope.leads(current) and scope.leads(team_id))
    if not allowed:
        fail(403)
    return team_id


def event_body(conn, org_id, scope, event=None):
    try:
        return body(EVENT_INPUTS, EVENT_REQUIRED if event is None else ())
    except APIError:
        # An unrelated invalid field cannot conceal a missing team or forbidden move.
        try:
            submitted = request.get_json(silent=True)
        except (RecursionError, ValueError):
            submitted = None
        if isinstance(submitted, dict) and "team_id" in submitted:
            assigned_team(conn, org_id, scope, submitted, event)
        raise


@bp.post("/orgs/<org_id>/events")
def create_event(org_id):
    conn = db()
    user_id = auth(conn)["id"]
    scope = access(conn, org_id, user_id)
    data = event_body(conn, org_id, scope)
    scope = access_for_write(conn, org_id)
    team_id = assigned_team(conn, org_id, scope, data)
    values = event_values(data)
    row = conn.execute(f"""INSERT INTO events(org_id,team_id,title,description,timezone,starts_at_local,
                          ends_at_local,starts_at,ends_at,tax_rate_bps,status) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'draft')
                          RETURNING {EVENT_FIELDS}""", (org_id, team_id, *values)).fetchone()
    return {"event": event_view(row)}, 201


@bp.get("/orgs/<org_id>/events")
def list_events(org_id):
    conn = db()
    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    scope = access(conn, org_id, auth(conn)["id"])
    sql = f"SELECT {EVENT_FIELDS} FROM events WHERE org_id=%s"
    params = [org_id]
    if scope.covered is not None:
        sql += " AND (team_id IS NULL OR team_id=ANY(%s))"
        params.append(list(scope.covered))
    return page(conn, sql, params, serialize=event_view)


@bp.get("/orgs/<org_id>/events/<event_id>")
def get_event(org_id, event_id):
    conn = db()
    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    _, event = staff_event(conn, org_id, event_id)
    return detail(conn, event)


@bp.patch("/orgs/<org_id>/events/<event_id>")
def patch_event(org_id, event_id):
    conn = db()
    scope, event = staff_event(conn, org_id, event_id)
    changes = event_body(conn, org_id, scope, event)
    scope, event = staff_event(conn, org_id, event_id, lock=True)
    team_id = assigned_team(conn, org_id, scope, changes, event)
    values = event_values({**event, **changes})
    require_active(event)
    row = conn.execute(f"""UPDATE events SET team_id=%s,title=%s,description=%s,timezone=%s,starts_at_local=%s,
                           ends_at_local=%s,starts_at=%s,ends_at=%s,tax_rate_bps=%s WHERE id=%s RETURNING {EVENT_FIELDS}""",
                       (team_id, *values, event_id)).fetchone()
    return {"event": event_view(row)}


@bp.post("/orgs/<org_id>/events/<event_id>/publish")
def publish(org_id, event_id):
    conn = db()
    staff_event(conn, org_id, event_id)
    no_body()
    _, event = staff_event(conn, org_id, event_id, lock=True)
    require_active(event)
    if event["status"] == "published":
        return {"event": event_view(event)}
    if not conn.execute("SELECT 1 FROM ticket_types WHERE event_id=%s LIMIT 1", (event_id,)).fetchone():
        fail(409, "no_ticket_types")
    event = conn.execute(f"UPDATE events SET status='published' WHERE id=%s RETURNING {EVENT_FIELDS}",
                         (event_id,)).fetchone()
    return {"event": event_view(event)}


@bp.post("/orgs/<org_id>/events/<event_id>/ticket-types")
def create_type(org_id, event_id):
    conn = db()
    staff_event(conn, org_id, event_id)
    data = body(TYPE_INPUTS, {"name","price_cents"})
    if ("seats" in data) == ("quantity" in data):
        fail(400)
    seated = "seats" in data
    if seated:
        seats.canonical_labels(data["seats"])
        data["quantity"] = len(data["seats"])
    values = type_values(data)
    _, event = staff_event(conn, org_id, event_id, lock=True)
    require_active(event)
    row = conn.execute(f"""INSERT INTO ticket_types(event_id,name,price_cents,quantity,max_per_order,
                           sales_start,sales_end,fee_cents,seated) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                           RETURNING {TYPE_FIELDS}""", (event_id, *values, seated)).fetchone()
    if seated:
        seats.create(conn, row["id"], data["seats"])
    return {"ticket_type": ticket_type_view(row)}, 201


@bp.patch("/orgs/<org_id>/events/<event_id>/ticket-types/<type_id>")
def patch_type(org_id, event_id, type_id):
    conn = db()
    staff_event(conn, org_id, event_id)
    visible = conn.execute("SELECT 1 FROM ticket_types WHERE id=%s AND event_id=%s", (type_id, event_id)).fetchone()
    if not visible:
        fail(404)
    changes = body(TYPE_INPUTS)
    _, event = staff_event(conn, org_id, event_id, lock=True)
    current = conn.execute(f"SELECT {TYPE_FIELDS} FROM ticket_types WHERE id=%s AND event_id=%s",
                           (type_id, event_id)).fetchone()
    if not current:
        fail(404)
    if "seats" in changes or (current["seated"] and "quantity" in changes):
        fail(400)
    values = type_values({**current, **changes})
    require_active(event)
    refresh_expirations(conn, event)
    row = conn.execute(f"""UPDATE ticket_types SET name=%s,price_cents=%s,quantity=%s,max_per_order=%s,
                           sales_start=%s,sales_end=%s,fee_cents=%s WHERE id=%s AND allocated<=%s RETURNING {TYPE_FIELDS}""",
                       (*values, type_id, values[2])).fetchone()
    if not row:
        fail(409, "quantity_below_sold")
    return {"ticket_type": ticket_type_view(row)}


@bp.get("/events")
def public_events():
    sql = f"SELECT {EVENT_FIELDS} FROM events WHERE status='published'"
    params = ()
    if "org" in request.args:
        slug = text_value(request.args["org"], 4096, empty=True)
        sql += " AND org_id=(SELECT id FROM orgs WHERE slug=%s)"
        params = (slug,)
    return page(db(), sql, params, serialize=event_view)


@bp.get("/events/<event_id>")
def public_event(event_id):
    conn = db()
    row = conn.execute(f"SELECT {EVENT_FIELDS} FROM events WHERE status='published' AND id=%s",
                       (event_id,)).fetchone()
    if not row:
        fail(404)
    return detail(conn, row, public=True)


def seat_map_event(conn, event_id, type_id, *, lock=False):
    query = """SELECT e.id,e.org_id,e.tax_rate_bps,t.created_at FROM events e JOIN ticket_types t ON t.event_id=e.id
               WHERE e.status='published' AND e.id=%s AND t.id=%s"""
    event = conn.execute(query + (" FOR NO KEY UPDATE OF e" if lock else ""), (event_id, type_id)).fetchone()
    if not event:
        fail(404)
    return event


@bp.get("/events/<event_id>/ticket-types/<type_id>/seats")
def seat_map(event_id, type_id):
    conn = db()
    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    event = seat_map_event(conn, event_id, type_id)
    bounds = pagination(conn)
    due = conn.execute("""SELECT 1 FROM orders WHERE event_id=%s AND status='pending'
                          AND expires_at<=statement_timestamp() LIMIT 1""", (event_id,)).fetchone()
    if due:
        # Expiry performs FIFO promotion. Recheck publication under the event lock
        # so a cancellation that committed since the read snapshot takes effect.
        conn.commit()
        conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED READ WRITE")
        event = seat_map_event(conn, event_id, type_id, lock=True)
        refresh_expirations(conn, event)
    return page(conn, """SELECT s.position AS id,%s::timestamptz AS created_at,s.label,
                         CASE WHEN s.order_id IS NULL THEN 'available' WHEN o.status='pending' THEN 'held'
                              ELSE 'sold' END AS status FROM reserved_seats s
                         LEFT JOIN orders o ON o.id=s.order_id WHERE s.ticket_type_id=%s""",
                (event["created_at"], type_id), bounds=bounds,
                serialize=lambda row: {"label": row["label"], "status": row["status"]})
