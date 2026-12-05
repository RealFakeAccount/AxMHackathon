import os
from contextlib import contextmanager
from pathlib import Path
from threading import Lock

from flask import g
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool


_pool = None
_lock = Lock()


def pool():
    global _pool
    with _lock:
        if _pool is None:
            kwargs = {"row_factory": dict_row, "application_name": "gatehouse",
                      "options": "-c timezone=UTC -c statement_timeout=20000 -c idle_in_transaction_session_timeout=30000"}
            password_file = os.environ.get("DB_PASSWORD_FILE")
            if password_file:
                kwargs["password"] = Path(password_file).read_text().strip()
            _pool = ConnectionPool(os.environ.get("DATABASE_URL", ""), kwargs=kwargs,
                                   min_size=1, max_size=int(os.getenv("DB_POOL_SIZE", "12")),
                                   timeout=8, open=True)
        return _pool


@contextmanager
def connection():
    with pool().connection() as conn:
        yield conn


def db():
    if "db_conn" not in g:
        g.db_conn = pool().getconn()
    return g.db_conn


def install_database(app):
    @app.after_request
    def finish(response):
        conn = g.get("db_conn")
        if conn is not None:
            if response.status_code < 400:
                conn.commit()
            else:
                conn.rollback()
        return response

    @app.teardown_request
    def release(error):
        conn = g.pop("db_conn", None)
        if conn is not None:
            try:
                conn.rollback()
            finally:
                pool().putconn(conn)
