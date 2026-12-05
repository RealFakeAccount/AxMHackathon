"""Ticket holder access and atomic admission-code rotation."""
from flask import Blueprint

from . import inventory, webhooks
from .common import auth, body, fail
from .db import db
from .identity import email_value

bp = Blueprint("transfers", __name__)


def held_ticket(conn, ticket_id, email, *, lock=False):
    sql = "SELECT * FROM tickets WHERE id=%s AND lower(holder_email)=lower(%s)"
    ticket = conn.execute(sql + (" FOR UPDATE" if lock else ""), (ticket_id, email)).fetchone()
    if not ticket:
        fail(404)
    return ticket


@bp.get("/tickets/<ticket_id>")
def get_ticket(ticket_id):
    conn = db()
    user = auth(conn)
    ticket = held_ticket(conn, ticket_id, user["email"])
    return {"ticket": inventory.ticket_json(ticket)}


@bp.post("/tickets/<ticket_id>/transfer")
def transfer(ticket_id):
    conn = db()
    user = auth(conn)
    ticket = held_ticket(conn, ticket_id, user["email"])
    recipient = email_value(body({"to_email"}, {"to_email"})["to_email"])
    if recipient == user["email"].lower():
        fail(400)

    # Check-in and refund lock the event exclusively. Other transfers share
    # this event lock and serialize only on the ticket being transferred.
    auth(conn, lock_session=True)
    event = conn.execute("SELECT id,org_id,status,starts_at FROM events WHERE id=%s FOR SHARE",
                         (ticket["event_id"],)).fetchone()
    ticket = held_ticket(conn, ticket_id, user["email"], lock=True)
    if ticket["status"] == "void":
        fail(409, "ticket_void")
    if ticket["status"] == "checked_in":
        fail(409, "ticket_checked_in")
    now = conn.execute("SELECT clock_timestamp() AS instant").fetchone()["instant"]
    if event["status"] != "published" or event["starts_at"] <= now:
        fail(409, "transfer_closed")
    if ticket["transfer_count"] >= 3:
        fail(409, "transfer_limit_reached")
    updated = conn.execute("""
        UPDATE tickets SET holder_email=%(email)s,
            holder_name=COALESCE((SELECT name FROM users WHERE email=%(email)s), %(email)s),
            code=DEFAULT, transfer_count=transfer_count+1
        WHERE id=%(id)s RETURNING *
    """, {"id": ticket_id, "email": recipient}).fetchone()
    # The caller has just surrendered this ticket. Only the recipient's
    # authenticated holder view and authorized event staff can read the new code.
    result = {"ticket": inventory.ticket_json(updated, show_code=False)}
    webhooks.emit(conn, event["org_id"], event["id"], "ticket.transferred",
                  {**result, "from_email": ticket["holder_email"], "to_email": recipient})
    return result
