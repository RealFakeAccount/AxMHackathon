"""Door operations, complimentary admissions, and public cover images."""
import csv
import io
import re
import secrets
import struct
from collections import Counter
from itertools import chain

from flask import Blueprint, Response, request
from PIL import Image, UnidentifiedImageError

from .catalog import staff_event
from .common import APIError, body, fail, page, utc
from .db import connection, db
from .identity import email_value
from . import webhooks

bp = Blueprint("attendees", __name__)
CSV_BYTES = 1_048_576
COVER_BYTES = 5_242_880
CSV_ROWS = 1000
csv.field_size_limit(CSV_BYTES)


def _file(limit):
    if request.mimetype != "multipart/form-data":
        fail(400, message="Expected a multipart file.")
    files = request.files
    if set(files) != {"file"} or len(files.getlist("file")) != 1 or request.form:
        fail(400, message="Expected a single file field.")
    raw = files["file"].stream.read(limit + 1)
    if len(raw) > limit:
        fail(413, "payload_too_large")
    return raw


@bp.post("/orgs/<org_id>/events/<event_id>/check-in")
def check_in(org_id, event_id):
    from .inventory import ticket_json
    conn = db()
    staff_event(conn, org_id, event_id)
    code = body({"code"}, {"code"})["code"]
    if not isinstance(code, str) or not code or "\x00" in code:
        fail(400)
    staff_event(conn, org_id, event_id, lock=True)
    ticket = conn.execute("SELECT * FROM tickets WHERE event_id=%s AND code=%s",
                          (event_id, code)).fetchone()
    if not ticket:
        fail(404, "not_found")
    if ticket["status"] == "void":
        fail(409, "ticket_void")
    if ticket["status"] == "checked_in":
        fail(409, "already_checked_in")
    updated = conn.execute("""UPDATE tickets SET status='checked_in',checked_in_at=clock_timestamp()
                              WHERE id=%s RETURNING *""", (ticket["id"],)).fetchone()
    result = {"ticket": ticket_json(updated)}
    webhooks.emit(conn, org_id, event_id, "ticket.checked_in", result)
    return result


@bp.get("/orgs/<org_id>/events/<event_id>/attendees")
def attendees(org_id, event_id):
    from .inventory import ticket_json
    conn = db()
    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    staff_event(conn, org_id, event_id)
    query = request.args.get("q", "")
    if "\x00" in query:
        fail(400)
    sql = "SELECT * FROM tickets WHERE event_id=%s"
    params = [event_id]
    if query:
        sql += " AND (strpos(lower(holder_name),lower(%s))>0 OR strpos(lower(holder_email),lower(%s))>0)"
        params.extend([query, query])
    return page(conn, sql, tuple(params), serialize=ticket_json)


def _read_rows(raw):
    try:
        reader = csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
        fields = next(reader, [])
        if sorted(fields) != ["email", "name", "ticket_type"]:
            fail(400, message="Expected the email, name, and ticket_type CSV columns.")
        rows = []
        while True:
            try:
                row = next(reader)
            except StopIteration:
                return rows
            except csv.Error:
                row = []
            if len(rows) == CSV_ROWS:
                fail(413, "payload_too_large")
            rows.append(dict(zip(fields, row)) if len(row) == len(fields) else None)
    except (UnicodeDecodeError, csv.Error):
        fail(400, message="Invalid UTF-8 CSV file.")


def _valid_row(row, types):
    if row is None:
        return "Invalid CSV row."
    if any("\x00" in entry for entry in row.values()):
        return "Invalid text."
    try:
        row["email"] = email_value(row["email"])
    except APIError:
        return "Invalid email."
    if not row["name"].strip():
        return "Missing name."
    if row["ticket_type"] not in types:
        return "Unknown or ambiguous ticket type."
    if types[row["ticket_type"]]["seated"]:
        return "A seated ticket requires a seat selection."
    return None


@bp.post("/orgs/<org_id>/events/<event_id>/attendees/import")
def import_csv(org_id, event_id):
    from .inventory import expire_event
    conn = db()
    staff_event(conn, org_id, event_id)
    rows = _read_rows(_file(CSV_BYTES))
    _, event = staff_event(conn, org_id, event_id, lock=True)
    if event["status"] == "cancelled":
        fail(409, "event_cancelled")
    expire_event(conn, event)
    types = {}
    for row in conn.execute("SELECT id,name,seated,quantity-allocated AS remaining FROM ticket_types WHERE event_id=%s",
                            (event_id,)):
        # The import format names a type; a duplicate name cannot identify which allocation to debit.
        types[row["name"]] = row if row["name"] not in types else None
    types = {name: info for name, info in types.items() if info}
    errors = []
    counts = Counter()
    tickets = []
    for index, row in enumerate(rows, 1):
        reason = _valid_row(row, types)
        if reason:
            errors.append({"row": index, "reason": reason})
            continue
        info = types[row["ticket_type"]]
        counts[row["ticket_type"]] += 1
        tickets.append((event_id, info["id"], row["email"], row["name"], secrets.token_urlsafe(24)))
    for name, count in counts.items():
        if count > types[name]["remaining"]:
            fail(409, "sold_out")
    if tickets:
        with conn.cursor() as cur:
            cur.executemany("""UPDATE ticket_types SET allocated=allocated+%s WHERE id=%s""",
                            [(n, types[name]["id"]) for name, n in counts.items()])
            cur.executemany("""INSERT INTO tickets
                            (event_id,ticket_type_id,holder_email,holder_name,code,price_cents)
                            VALUES(%s,%s,%s,%s,%s,0)""", tickets)
    return {"imported": len(tickets), "errors": errors}


def _spreadsheet_text(value):
    # Spreadsheet programs may treat a quoted CSV value as a formula after stripping whitespace.
    if value and (value[0] in "\t\r\n" or re.match(r"^[\s\ufeff]*[=+@＝＋－＠-]", value)):
        return "'" + value
    return value


def _export_rows(org_id, event_id):
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(("ticket_id", "email", "name", "ticket_type", "seat", "status", "checked_in_at"))
    with connection() as conn, conn.cursor(name="attendee_csv") as cur:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        staff_event(conn, org_id, event_id)
        cur.execute("""SELECT t.id,t.holder_email,t.holder_name,tt.name,t.seat,t.status,t.checked_in_at
                       FROM tickets t JOIN ticket_types tt ON tt.id=t.ticket_type_id
                       WHERE t.event_id=%s ORDER BY t.created_at,t.id""", (event_id,))
        yield output.getvalue()
        while rows := cur.fetchmany(256):
            output.seek(0)
            output.truncate(0)
            for row in rows:
                writer.writerow([_spreadsheet_text(row[key]) for key in
                                 ("id", "holder_email", "holder_name", "name", "seat", "status")]
                                + [utc(row["checked_in_at"]) if row["checked_in_at"] else ""])
            yield output.getvalue()


@bp.get("/orgs/<org_id>/events/<event_id>/attendees.csv")
def export_csv(org_id, event_id):
    rows = _export_rows(org_id, event_id)
    # Authorize before sending headers and stream from the same database snapshot.
    header = next(rows)
    response = Response(chain((header,), rows), content_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="attendees.csv"'})
    response.call_on_close(rows.close)
    return response


def _media_type(raw):
    try:
        with Image.open(io.BytesIO(raw), formats=("PNG", "JPEG")) as picture:
            kind = picture.format
            picture.verify()
            if kind == "JPEG" and b"\xff\xd9" not in raw:
                fail(400, "unsupported_media_type")
            return {"PNG": "image/png", "JPEG": "image/jpeg"}[kind]
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, IndexError, struct.error, Image.DecompressionBombError):
        fail(400, "unsupported_media_type")


@bp.put("/orgs/<org_id>/events/<event_id>/cover")
def upload_cover(org_id, event_id):
    conn = db()
    staff_event(conn, org_id, event_id)
    raw = _file(COVER_BYTES)
    media_type = _media_type(raw)
    _, event = staff_event(conn, org_id, event_id, lock=True)
    if event["status"] == "cancelled":
        fail(409, "event_cancelled")
    conn.execute("UPDATE events SET cover_data=%s,cover_type=%s WHERE id=%s", (raw, media_type, event_id))
    return {"cover_url": f"/api/events/{event_id}/cover"}


@bp.get("/events/<event_id>/cover")
def public_cover(event_id):
    row = db().execute("""SELECT cover_data,cover_type FROM events WHERE id=%s
                           AND status='published' AND cover_type IS NOT NULL""", (event_id,)).fetchone()
    if not row:
        fail(404, "not_found")
    return Response(bytes(row["cover_data"]), mimetype=row["cover_type"],
                    headers={"X-Content-Type-Options": "nosniff"})
