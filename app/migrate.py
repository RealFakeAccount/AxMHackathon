from pathlib import Path

from .db import connection


def migrate():
    with connection() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(581702774)")
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations "
                     "(name text PRIMARY KEY, applied_at timestamptz DEFAULT now())")
        directory = Path(__file__).resolve().parent.parent / "db"
        for script in sorted(directory.glob("[0-9]*.sql")):
            if conn.execute("SELECT 1 FROM schema_migrations WHERE name=%s", (script.name,)).fetchone():
                continue
            conn.execute(script.read_text())
            conn.execute("INSERT INTO schema_migrations(name) VALUES (%s)", (script.name,))


if __name__ == "__main__":
    migrate()
