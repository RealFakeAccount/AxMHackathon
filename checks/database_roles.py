"""Rehearse the database privilege boundary and transition from the original release."""
import json
import secrets
import subprocess
import tempfile
from pathlib import Path

if __package__:
    from .client import Client
else:
    from client import Client


LEGACY_REVISION = "89e84d05faa9240921955d55c75bf6cc80e5a8dc"
LEGACY_DB = "postgres@sha256:93d55776e04376e19adb2733e3ccebb4392ee7dd86d8ff238503b30fe719c84f"
OWNER = "gatehouse_migrator"
RUNTIME = "gatehouse_app"

RUNTIME_QUERY = """
SELECT current_user AS role, inet_client_addr() IS NOT NULL AS tcp,
       current_setting('server_version_num')::int AS version,
       pg_get_userbyid(c.relowner) AS owner,
       has_table_privilege(c.oid, 'SELECT') AND has_table_privilege(c.oid, 'INSERT') AS can_post,
       has_table_privilege(c.oid, 'UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
           OR has_any_column_privilege(c.oid, 'UPDATE, REFERENCES') AS can_rewrite,
       pg_has_role(current_user, c.relowner, 'SET') OR pg_has_role(current_user, 'postgres', 'SET') AS can_assume_owner,
       has_schema_privilege('public', 'CREATE') OR has_database_privilege(current_database(), 'CREATE,TEMP') AS can_create,
       has_table_privilege('schema_migrations', 'INSERT, UPDATE, DELETE, TRUNCATE') AS can_change_history,
       has_column_privilege('sessions', 'created_at', 'UPDATE') AS can_lock_sessions,
       has_column_privilege('sessions', 'token_hash', 'UPDATE')
           OR has_column_privilege('sessions', 'user_id', 'UPDATE')
           OR has_column_privilege('sessions', 'expires_at', 'UPDATE') AS can_update_session_credentials,
       rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls AS elevated
FROM pg_class c JOIN pg_roles ON rolname=current_user WHERE c.oid='public.ledger'::regclass
"""


def verify_runtime(command, compose):
    query = ("import json\nfrom app.db import connection\nwith connection() as c:\n"
             f" print(json.dumps(c.execute({RUNTIME_QUERY!r}).fetchone()))")
    expected = dict(role=RUNTIME, tcp=True, owner=OWNER, can_post=True, can_rewrite=False,
                    can_assume_owner=False, can_create=False, can_change_history=False,
                    can_lock_sessions=True, can_update_session_credentials=False, elevated=False)
    mounts = {}
    for service in ("api", "worker", "migrate", "db"):
        cid = command([*compose, "ps", "-aq", service], capture=True).stdout.strip()
        contents = command(["docker", "inspect", "--format", "{{json .Mounts}}", cid], capture=True).stdout
        mounts[service] = {m["Destination"]: m["Source"] for m in json.loads(contents)}
        if service in ("api", "worker"):
            result = json.loads(command([*compose, "exec", "-T", service, "python", "-c", query],
                                        capture=True).stdout)
            version = result.pop("version")
            assert 160016 <= version < 170000, f"Expected patched PostgreSQL 16, found {version}"
            assert result == expected, f"{service} runtime permission mismatch: {result}"
    socket = mounts["migrate"]["/var/run/postgresql"]
    assert mounts["db"]["/var/run/postgresql"] == socket
    data = mounts["db"]["/var/lib/postgresql/data"]
    for service in ("api", "worker"):
        assert {socket, data}.isdisjoint(mounts[service].values()), f"Privileged database mount on {service}"
    auth_policy = """
        SELECT (SELECT rolpassword IS NULL FROM pg_authid WHERE rolname='gatehouse_migrator')
           AND NOT EXISTS (SELECT 1 FROM pg_hba_file_rules
                           WHERE error IS NOT NULL OR (
                               type LIKE 'host%' AND auth_method <> 'reject' AND
                               (user_name <> ARRAY['gatehouse_app'] OR auth_method <> 'scram-sha-256')))
    """
    auth = command([*compose, "exec", "-T", "db", "psql", "-XAt", "-U", "postgres",
                    "-d", "gatehouse", "-c", auth_policy], capture=True)
    assert auth.stdout.strip() == "t", "Unexpected owner credential or network authentication rule"
    print(f"PostgreSQL 16.{version - 160000}: API and worker use restricted TCP role; "
          "migration socket isolated and ledger read/append grants verified.", flush=True)


def migration_history(command, compose):
    sql = "SELECT name, applied_at::text FROM schema_migrations ORDER BY name"
    result = command([*compose, "exec", "-T", "db", "psql", "-XAt", "-U", "postgres", "-d", "gatehouse",
                      "-c", sql], capture=True)
    return set(result.stdout.splitlines())


def create_legacy_sale(checkout, project, command):
    """Boot the actual historical app in this rehearsal's empty, unpublished database."""
    with tempfile.TemporaryDirectory(prefix="gatehouse-legacy-") as temporary:
        old = Path(temporary) / "checkout"
        subprocess.run(["git", "clone", "--quiet", "--local", "--no-checkout", str(checkout), str(old)],
                       check=True, timeout=30)
        subprocess.run(["git", "-C", str(old), "checkout", "--quiet", "--detach", LEGACY_REVISION],
                       check=True, timeout=30)
        pin = Path(temporary) / "legacy.json"
        pin.write_text(json.dumps({"services": {"db": {"image": LEGACY_DB}}}))
        compose = ["docker", "compose", "-p", project, "-f", str(old / "docker-compose.yml"), "-f", str(pin)]
        try:
            command([*compose, "up", "-d", "--build", "--wait", "api"])
            info = command([*compose, "exec", "-T", "db", "psql", "-XAt", "-U", "postgres", "-d", "gatehouse",
                            "-c", "SELECT current_setting('server_version_num'),pg_get_userbyid(relowner) "
                            "FROM pg_class WHERE oid='public.ledger'::regclass"], capture=True).stdout.strip()
            assert info == f"160013|{RUNTIME}", f"Wrong legacy fixture: {info}"
            port = command([*compose, "port", "api", "8080"], capture=True).stdout.strip().rsplit(":", 1)[-1]
            client = Client(f"http://127.0.0.1:{port}")
            token = client.user("Upgrade fixture")["token"]
            org = client.org(token)["id"]
            event = client.event(org, token)["id"]
            kind = client.ticket_type(org, event, token)["id"]
            free = client.ticket_type(org, event, token, name="Complimentary", price_cents=0, quantity=4)["id"]
            client.publish(org, event, token)
            path = f"/api/events/{event}/orders"
            receipts = []
            for ticket_type, quantity in ((kind, 1), (free, 4)):
                body = {"items": [{"ticket_type_id": ticket_type, "quantity": quantity}]}
                headers = {"Idempotency-Key": secrets.token_hex(16)}
                original = client.expect(201, "POST", path, body, token, headers)
                receipts.append((body, headers, original))
            reserved, complimentary = [original for _, _, original in receipts]
            # The next release stored a pointer and sorted issued tickets by (created_at,id).
            # Keep both historical encodings in the same upgrade fixture.
            compact = []
            for body, headers, original in receipts:
                compact_key = secrets.token_hex(16)
                command([*compose, "exec", "-T", "db", "psql", "-Xq", "-U", "postgres", "-d", "gatehouse",
                         "-v", "ON_ERROR_STOP=1", "-v", f"key={headers['Idempotency-Key']}", "-v", f"copy={compact_key}"],
                        stdin_text="""INSERT INTO idempotency(user_id,operation,key,fingerprint,response)
                                      SELECT user_id,operation,:'copy',fingerprint,
                                             jsonb_build_object('order_receipt_v1',response->'order'->>'id')
                                      FROM idempotency WHERE operation='order' AND key=:'key';""")
                tickets = sorted(original['tickets'], key=lambda t: (t['created_at'], t['id']))
                compact.append((body, {"Idempotency-Key": compact_key}, dict(original, tickets=tickets)))
            receipts.extend(compact)
            order = reserved["order"]["id"]
            paid = client.expect(200, "POST", f"/api/orders/{order}/pay",
                                 {"card_number": "4242424242424242"}, token)
            client.expect(200, "POST", f"/api/orgs/{org}/events/{event}/check-in",
                          {"code": complimentary["tickets"][0]["code"]}, token)
            hook_id = command([*compose, "exec", "-T", "db", "psql", "-XqAt", "-U", "postgres",
                               "-d", "gatehouse", "-v", "ON_ERROR_STOP=1", "-v", f"org={org}"],
                              stdin_text="""INSERT INTO webhooks(org_id,url,events,secret)
                                            VALUES (:'org','https://legacy.example.invalid',
                                                    ARRAY['event.cancelled'],gen_random_uuid()::text) RETURNING id;""",
                              capture=True).stdout.strip()
            return token, org, order, paid, path, receipts, hook_id, migration_history(command, compose)
        finally:
            command([*compose, "down"], check=True)


def verify_upgraded_sale(client, fixture, command, compose):
    token, org, order, paid, path, receipts, hook_id, history = fixture
    assert history and history <= migration_history(command, compose), "A legacy migration was lost or reapplied"
    saved = client.expect(200, "GET", f"/api/orders/{order}", token=token)
    expected_order = dict(paid["order"], subtotal_cents=2500, discount_cents=0, fees_cents=0, tax_cents=0)
    expected_tickets = [dict(t, price_paid_cents=t["price_cents"], fee_cents=0, tax_cents=0,
                             refunded_cents=0, transfer_count=0, seat=None) for t in paid["tickets"]]
    assert saved == {"order": expected_order, "tickets": expected_tickets}, "Historical paid sale changed"
    event_id = saved["order"]["event_id"]
    assert client.expect(200, "GET", f"/api/orgs/{org}/events/{event_id}", token=token)["event"]["team_id"] is None
    hooks = client.expect(200, "GET", f"/api/orgs/{org}/webhooks", token=token)
    assert [hook["id"] for hook in hooks["items"]] == [hook_id]
    legacy_owner = command([*compose, "exec", "-T", "db", "psql", "-XqAt", "-U", "postgres",
                            "-d", "gatehouse", "-v", f"hook={hook_id}"],
                           stdin_text="SELECT lead_user_id IS NULL FROM webhooks WHERE id=:'hook';",
                           capture=True).stdout.strip()
    assert legacy_owner == "t", "A legacy organization-wide webhook lost its scope"
    for body, headers, original in receipts:
        assert client.expect(201, "POST", path, body, token, headers) == original, "Legacy order receipt changed"
    ledger = f"/api/orgs/{org}/ledger"
    assert client.expect(200, "GET", ledger, token=token)["summary"]["net_cents"] == 2500
    client.expect(201, "POST", f"/api/orgs/{org}/orders/{order}/refunds",
                  {"ticket_ids": [paid["tickets"][0]["id"]]}, token, {"Idempotency-Key": secrets.token_hex(16)})
    assert client.expect(200, "GET", ledger, token=token)["summary"] == {
        "fees_cents": 0, "tax_cents": 0, "gross_cents": 2500, "refunded_cents": 2500, "net_cents": 0}
    print("Upgraded the 16.13 single-role volume: migration history, session, paid order and ticket survived; "
          "runtime appended the refund.", flush=True)
