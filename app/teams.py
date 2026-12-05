"""Organization team hierarchy and delegated membership management."""
import json
from itertools import chain

from flask import Blueprint, Response, request

from .common import (RESOURCE_ID, auth, body, fail, lock_org, member, no_body,
                     owner, page, text_value)
from .db import connection, db
from .identity import public_user


bp = Blueprint("teams", __name__)
MAX_TEAM_NAME = 512


def caller(conn, org_id, *, write=False):
    user_id = auth(conn)["id"]
    role = member(conn, org_id, user_id)
    if write:
        # Finish reading the request before taking the hierarchy/membership lock.
        request.get_data()
        lock_org(conn, org_id)
        user_id = auth(conn, lock_session=True)["id"]
        role = member(conn, org_id, user_id)
    return user_id, role


def supplied_id(key):
    # Check supplied resource IDs before rejecting other fields (404 precedes 403/400).
    try:
        data = request.get_json(silent=True)
    except (RecursionError, ValueError):
        return None
    value = data.get(key) if isinstance(data, dict) else None
    if isinstance(value, str):
        if not RESOURCE_ID.fullmatch(value):
            fail(404)
        return value
    return None


def team(conn, org_id, team_id):
    row = conn.execute("SELECT id, name, parent_team_id FROM teams WHERE org_id=%s AND id=%s",
                       (org_id, team_id)).fetchone()
    if not row:
        fail(404)
    return row


def governing_teams(conn, org_id, user_id, team_id):
    # Keep the individual lead roots: one root must cover both the destination
    # and an existing team of the user being added.
    rows = conn.execute("""
        SELECT m.team_id FROM team_ancestry a
        JOIN team_memberships m ON m.org_id=a.org_id AND m.team_id=a.ancestor_id
        WHERE a.org_id=%s AND a.descendant_id=%s AND m.user_id=%s AND m.role='lead'
    """, (org_id, team_id, user_id)).fetchall()
    return [r["team_id"] for r in rows]


def valid_parent(conn, org_id, team_id, parent_id):
    if parent_id is None:
        return
    row = conn.execute("""
        SELECT max(depth)+1 AS parent_level, bool_or(ancestor_id=%s) AS cycle
        FROM team_ancestry WHERE org_id=%s AND descendant_id=%s
    """, (team_id, org_id, parent_id)).fetchone()
    if row["cycle"]:
        fail(400, "team_cycle")
    height = 1
    if team_id is not None:
        height = conn.execute("""
            SELECT max(depth)+1 AS height FROM team_ancestry WHERE org_id=%s AND ancestor_id=%s
        """, (org_id, team_id)).fetchone()["height"]
    if row["parent_level"] + height > 5:
        fail(400, "team_too_deep")


def team_fields(required=()):
    data = body({"name", "parent_team_id"}, required)
    if not data:
        fail(400)
    if "name" in data:
        # The addendum leaves name length open. Use the same limit as organizations.
        text_value(data["name"], MAX_TEAM_NAME)
    if data.get("parent_team_id") is not None and not isinstance(data["parent_team_id"], str):
        fail(400)
    return data


def _team_page(org_id):
    with connection() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        caller(conn, org_id)
        # Four UTF-8 bytes per character covers every new name. Older names can
        # be much larger, so fetch those individually from the same snapshot.
        result = page(conn, """SELECT id, parent_team_id, created_at,
                               CASE WHEN octet_length(name)<=%s THEN name END AS name
                               FROM teams WHERE org_id=%s""", (4 * MAX_TEAM_NAME, org_id),
                      serialize=lambda r: {k: r[k] for k in ("id", "name", "parent_team_id")})
        if any(item["name"] is None for item in result["items"]):
            yield '{"items":['
            for index, item in enumerate(result["items"]):
                if item["name"] is None:
                    row = conn.execute("SELECT name FROM teams WHERE org_id=%s AND id=%s",
                                       (org_id, item["id"])).fetchone()
                    item = {**item, "name": row["name"]}
                if index:
                    yield ","
                yield json.dumps(item, ensure_ascii=False)
            yield '],"next_cursor":' + json.dumps(result["next_cursor"]) + '}'
            return
    yield json.dumps(result, ensure_ascii=False)


@bp.get("/orgs/<org_id>/teams")
def list_teams(org_id):
    chunks = _team_page(org_id)
    # Resolve authorization and cursor errors before sending the first byte.
    first = next(chunks)
    response = Response(chain((first,), chunks), mimetype="application/json")
    response.call_on_close(chunks.close)
    return response


@bp.post("/orgs/<org_id>/teams")
def create_team(org_id):
    conn = db()
    user_id, role = caller(conn, org_id, write=True)
    parent_id = supplied_id("parent_team_id")
    if parent_id is not None:
        team(conn, org_id, parent_id)
    if role != "owner" and (parent_id is None or not governing_teams(conn, org_id, user_id, parent_id)):
        fail(403)
    data = team_fields({"name"})
    valid_parent(conn, org_id, None, parent_id)
    row = conn.execute("""INSERT INTO teams(org_id, name, parent_team_id) VALUES (%s,%s,%s)
                          RETURNING id, name, parent_team_id""", (org_id, data["name"], parent_id)).fetchone()
    return {"team": row}, 201


@bp.patch("/orgs/<org_id>/teams/<team_id>")
def edit_team(org_id, team_id):
    conn = db()
    _, role = caller(conn, org_id, write=True)
    current = team(conn, org_id, team_id)
    parent_id = supplied_id("parent_team_id")
    if parent_id is not None:
        team(conn, org_id, parent_id)
    owner(role)
    data = team_fields()
    parent_id = data.get("parent_team_id", current["parent_team_id"])
    if parent_id != current["parent_team_id"]:
        valid_parent(conn, org_id, team_id, parent_id)
    result = conn.execute("""UPDATE teams SET parent_team_id=%s, name=%s WHERE org_id=%s AND id=%s
                             RETURNING id, name, parent_team_id""",
                          (parent_id, data.get("name", current["name"]), org_id, team_id)).fetchone()
    return {"team": result}


@bp.delete("/orgs/<org_id>/teams/<team_id>")
def delete_team(org_id, team_id):
    conn = db()
    _, role = caller(conn, org_id, write=True)
    team(conn, org_id, team_id)
    owner(role)
    no_body()
    occupied = conn.execute("""
        SELECT EXISTS (SELECT 1 FROM teams WHERE org_id=%s AND parent_team_id=%s)
            OR EXISTS (SELECT 1 FROM events WHERE org_id=%s AND team_id=%s) AS occupied
    """, (org_id, team_id, org_id, team_id)).fetchone()["occupied"]
    if occupied:
        fail(409, "team_not_empty")
    conn.execute("DELETE FROM teams WHERE org_id=%s AND id=%s", (org_id, team_id))
    return "", 204


@bp.get("/orgs/<org_id>/teams/<team_id>/members")
def list_members(org_id, team_id):
    conn = db()
    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    caller(conn, org_id)
    team(conn, org_id, team_id)
    return page(conn, """SELECT u.id, u.email, u.name, m.role, m.created_at
                         FROM team_memberships m JOIN users u ON u.id=m.user_id
                         WHERE m.org_id=%s AND m.team_id=%s""", (org_id, team_id),
                serialize=lambda row: {"user": public_user(row), "role": row["role"]})


@bp.post("/orgs/<org_id>/teams/<team_id>/members")
def add_member(org_id, team_id):
    conn = db()
    caller_id, role = caller(conn, org_id, write=True)
    team(conn, org_id, team_id)
    user_id = supplied_id("user_id")
    if user_id is not None:
        member(conn, org_id, user_id)
    if role != "owner":
        roots = governing_teams(conn, org_id, caller_id, team_id)
        if not roots:
            fail(403)
        if user_id and not conn.execute("""
            SELECT 1 FROM team_memberships m JOIN team_ancestry a
                ON a.org_id=m.org_id AND a.descendant_id=m.team_id
            WHERE m.org_id=%s AND m.user_id=%s AND a.ancestor_id=ANY(%s) LIMIT 1
        """, (org_id, user_id, roots)).fetchone():
            fail(403)
    data = body({"user_id", "role"}, {"user_id", "role"})
    if user_id is None or data["role"] not in ("lead", "member"):
        fail(400)
    added = conn.execute("""
        WITH added AS (
            INSERT INTO team_memberships(org_id, team_id, user_id, role) VALUES (%s,%s,%s,%s)
            ON CONFLICT DO NOTHING RETURNING team_id, user_id, role
        )
        SELECT a.team_id, a.role, u.id, u.email, u.name FROM added a JOIN users u ON u.id=a.user_id
    """, (org_id, team_id, user_id, data["role"])).fetchone()
    if not added:
        fail(409, "already_member")
    return {"team_id": added["team_id"], "user": public_user(added), "role": added["role"]}, 201


@bp.delete("/orgs/<org_id>/teams/<team_id>/members/<user_id>")
def remove_member(org_id, team_id, user_id):
    conn = db()
    caller_id, role = caller(conn, org_id, write=True)
    team(conn, org_id, team_id)
    target = conn.execute("SELECT 1 FROM team_memberships WHERE org_id=%s AND team_id=%s AND user_id=%s",
                          (org_id, team_id, user_id)).fetchone()
    if not target:
        fail(404)
    if role != "owner":
        if not governing_teams(conn, org_id, caller_id, team_id):
            fail(403)
        if not conn.execute("SELECT 1 FROM team_memberships WHERE org_id=%s AND user_id=%s AND team_id<>%s LIMIT 1",
                            (org_id, user_id, team_id)).fetchone():
            fail(403)
    no_body()
    conn.execute("DELETE FROM team_memberships WHERE org_id=%s AND team_id=%s AND user_id=%s",
                 (org_id, team_id, user_id))
    return "", 204
