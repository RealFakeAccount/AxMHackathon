import hashlib
import re
import secrets

from flask import Blueprint, request
from werkzeug.security import check_password_hash, generate_password_hash

from .common import APIError, auth, body, fail, lock_org, member, no_body, owner, page, text_value, token_digest
from .db import db


bp = Blueprint("identity", __name__)
DUMMY_HASH = generate_password_hash(secrets.token_urlsafe(32), method="scrypt")


QUOTED_LOCAL = r'"(?:[^"\\\x00-\x1f\x7f]|\\[\x20-\x7e])*"'


def email_value(value):
    email = text_value(value, 254).strip().lower()
    # The delivery address and the recipient's sign-in must use the same identity,
    # including a quoted local part containing a space or an @ character.
    if not re.fullmatch(rf"(?:[^@\s]+|{QUOTED_LOCAL})@[^@\s]+", email) or len(email.encode()) > 254:
        fail(400)
    return email


def public_user(row):
    return {key: row[key] for key in ("id", "email", "name")}


def issue_token(conn, user_id):
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    conn.execute("""INSERT INTO sessions(token_hash, user_id, expires_at)
                    VALUES (%s,%s,clock_timestamp() + interval '24 hours')""", (digest, user_id))
    return token


@bp.post("/auth/register")
def register():
    data = body({"email", "password", "name"}, {"email", "password", "name"})
    email = email_value(data["email"])
    name = text_value(data["name"], 512)
    password = text_value(data["password"], 1024, empty=True)
    if len(password) < 10:
        fail(400)
    password_hash = generate_password_hash(password, method="scrypt")
    conn = db()
    user = conn.execute("""INSERT INTO users(email,name,password_hash) VALUES (%s,%s,%s)
                           ON CONFLICT DO NOTHING RETURNING id,email,name""",
                        (email, name, password_hash)).fetchone()
    if not user:
        fail(409, "email_taken")
    # The organizer confirmed registration issues a session without a mailbox challenge.
    return {"user": user, "token": issue_token(conn, user["id"])}, 201


@bp.post("/auth/login")
def login():
    data = body({"email", "password"}, {"email", "password"})
    email = email_value(data["email"])
    password = text_value(data["password"], 1024, empty=True)
    conn = db()
    # The contract counts failures per normalized email. Hashes for different
    # addresses and registrations can run concurrently.
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 18721))", (email,))
    conn.execute("""DELETE FROM login_failures WHERE email=%s
                    AND created_at <= clock_timestamp() - interval '60 seconds'""", (email,))
    failures = conn.execute("SELECT count(*) AS n FROM login_failures WHERE email=%s",
                            (email,)).fetchone()["n"]
    if failures > 10:
        fail(429)
    user = conn.execute("SELECT id,email,name,password_hash FROM users WHERE email=%s",
                        (email,)).fetchone()
    correct = check_password_hash(user["password_hash"] if user else DUMMY_HASH, password)
    if not user or not correct:
        conn.execute("INSERT INTO login_failures(email) VALUES (%s)", (email,))
        conn.commit()  # An unsuccessful login still counts toward the rolling window.
        fail(429 if failures >= 10 else 401)
    return {"user": public_user(user), "token": issue_token(conn, user["id"])}


@bp.post("/auth/logout")
def logout():
    conn = db()
    auth(conn)
    no_body()
    conn.execute("DELETE FROM sessions WHERE token_hash=%s", (token_digest(),))
    return "", 204


@bp.get("/me")
def me():
    return {"user": auth(db())}


@bp.post("/orgs")
def create_org():
    conn = db()
    auth(conn)
    data = body({"name", "slug"}, {"name", "slug"})
    name = text_value(data["name"], 512)
    slug = text_value(data["slug"], 40)
    if not re.fullmatch("[a-z0-9-]{3,40}", slug):
        fail(400)
    user = auth(conn, lock_session=True)
    org = conn.execute("""INSERT INTO orgs(name,slug) VALUES (%s,%s) ON CONFLICT DO NOTHING
                          RETURNING id,name,slug""", (name, slug)).fetchone()
    if not org:
        fail(409, "slug_taken")
    conn.execute("INSERT INTO memberships(org_id,user_id,role) VALUES (%s,%s,'owner')",
                 (org["id"], user["id"]))
    return {"org": org}, 201


@bp.get("/orgs")
def my_orgs():
    conn = db()
    user = auth(conn)
    return page(conn, """SELECT o.id,o.name,o.slug,o.created_at,m.role
                         FROM orgs o JOIN memberships m ON o.id=m.org_id WHERE m.user_id=%s""",
                (user["id"],), serialize=lambda row: {k: row[k] for k in ("id","name","slug","role")})


@bp.get("/orgs/<org_id>")
def get_org(org_id):
    conn = db()
    user = auth(conn)
    member(conn, org_id, user["id"])
    return {"org": conn.execute("SELECT id,name,slug FROM orgs WHERE id=%s", (org_id,)).fetchone()}


@bp.get("/orgs/<org_id>/members")
def list_members(org_id):
    conn = db()
    user = auth(conn)
    member(conn, org_id, user["id"])
    return page(conn, """SELECT u.id,u.email,u.name,m.role,m.created_at
                         FROM memberships m JOIN users u ON u.id=m.user_id WHERE m.org_id=%s""",
                (org_id,), serialize=lambda row: {"user": public_user(row), "role": row["role"]})


def validate_role(value):
    if value not in ("owner", "staff"):
        fail(400)
    return value


@bp.post("/orgs/<org_id>/members")
def add_member(org_id):
    conn = db()
    user = auth(conn)
    role = member(conn, org_id, user["id"])
    # A supplied account that does not exist takes precedence over role and body errors.
    try:
        submitted = request.get_json(silent=True)
        email = email_value(submitted.get("email") if isinstance(submitted, dict) else None)
    except (APIError, RecursionError, ValueError):
        owner(role)
        fail(400)
    target = conn.execute("SELECT id,email,name FROM users WHERE email=%s", (email,)).fetchone()
    if not target:
        fail(404)
    owner(role)
    data = body({"email","role"}, {"email","role"})
    new_role = validate_role(data["role"])
    lock_org(conn, org_id)
    owner(member(conn, org_id, auth(conn, lock_session=True)["id"]))
    # Teams rules 1 and 3 grant new staff org-wide event access here. If the
    # separate first-team assignment fails, that access stays in effect.
    added = conn.execute("""INSERT INTO memberships(org_id,user_id,role) VALUES (%s,%s,%s)
                            ON CONFLICT DO NOTHING RETURNING role""",
                         (org_id, target["id"], new_role)).fetchone()
    if not added:
        fail(409, "already_member")
    return {"user": target, "role": new_role}, 201


@bp.route("/orgs/<org_id>/members/<user_id>", methods=["PATCH", "DELETE"])
def change_member(org_id, user_id):
    conn = db()
    caller = auth(conn)
    caller_role = member(conn, org_id, caller["id"])
    member(conn, org_id, user_id)
    owner(caller_role)
    if request.method == "PATCH":
        data = body({"role"}, {"role"})
        new_role = validate_role(data["role"])
    else:
        no_body()
        new_role = None
    lock_org(conn, org_id)
    caller = auth(conn, lock_session=True)
    target = conn.execute("""SELECT u.id,u.email,u.name,m.role FROM memberships m
                             JOIN users u ON u.id=m.user_id WHERE m.org_id=%s AND u.id=%s""",
                          (org_id, user_id)).fetchone()
    if not target:
        fail(404)
    current_role = member(conn, org_id, caller["id"])
    if target["role"] == "owner" and new_role != "owner":
        other = conn.execute("""SELECT 1 FROM memberships WHERE org_id=%s
                                AND role='owner' AND user_id<>%s LIMIT 1""",
                             (org_id, user_id)).fetchone()
        if not other:
            # Both owners can pass the initial check. The losing demotion
            # must report last_owner once it acquires the organization lock.
            fail(409, "last_owner")
    owner(current_role)
    if new_role is None:
        conn.execute("DELETE FROM memberships WHERE org_id=%s AND user_id=%s", (org_id, user_id))
        return "", 204
    conn.execute("UPDATE memberships SET role=%s WHERE org_id=%s AND user_id=%s",
                 (new_role, org_id, user_id))
    return {"user": public_user(target), "role": new_role}
