"""Bootstrap trusted database roles, then run schema changes as their dedicated owner."""
import time
from pathlib import Path

import psycopg
from psycopg import sql


SOCKET = "/var/run/postgresql"
MIGRATIONS = Path(__file__).resolve().parent.parent / "db"


def admin_connection():
    # A Compose restart may start the migration job before PostgreSQL accepts connections.
    deadline = time.monotonic() + 40
    while True:
        try:
            return psycopg.connect(host=SOCKET, dbname="gatehouse", user="postgres",
                                   options="-c search_path=pg_catalog", connect_timeout=2)
        except psycopg.OperationalError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.25)


def bootstrap_roles():
    with admin_connection() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(581702774)")
        if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname='gatehouse_app'").fetchone():
            password = Path("/run/gatehouse/db-password").read_bytes().strip()
            verifier = conn.pgconn.encrypt_password(password, b"gatehouse_app", b"scram-sha-256").decode("ascii")
            conn.execute(sql.SQL("CREATE ROLE gatehouse_app LOGIN PASSWORD {}").format(sql.Literal(verifier)))
        if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname='gatehouse_migrator'").fetchone():
            conn.execute("CREATE ROLE gatehouse_migrator LOGIN PASSWORD NULL")
        conn.execute("REVOKE ALL ON DATABASE gatehouse FROM PUBLIC")
        conn.execute("GRANT CONNECT ON DATABASE gatehouse TO gatehouse_app, gatehouse_migrator")
        conn.execute("REVOKE CREATE, TEMPORARY ON DATABASE gatehouse FROM gatehouse_app")
        conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC, gatehouse_app")
        conn.execute("GRANT USAGE ON SCHEMA public TO gatehouse_app")
        conn.execute("GRANT USAGE, CREATE ON SCHEMA public TO gatehouse_migrator")
        # Earlier releases ran migrations as gatehouse_app and implicitly owned their tables.
        conn.execute("REASSIGN OWNED BY gatehouse_app TO gatehouse_migrator")


def migrate():
    bootstrap_roles()
    with psycopg.connect(host=SOCKET, dbname="gatehouse", user="gatehouse_migrator",
                         options="-c search_path=public") as conn:
        conn.execute("SELECT pg_advisory_xact_lock(581702774)")
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations "
                     "(name text PRIMARY KEY, applied_at timestamptz DEFAULT now())")
        for script in sorted(MIGRATIONS.glob("[0-9]*.sql")):
            if conn.execute("SELECT 1 FROM schema_migrations WHERE name=%s", (script.name,)).fetchone():
                continue
            conn.execute(script.read_text())
            conn.execute("INSERT INTO schema_migrations(name) VALUES (%s)", (script.name,))


if __name__ == "__main__":
    migrate()
