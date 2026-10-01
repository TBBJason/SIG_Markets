"""One helper that hands out a database connection.

Why centralize this: every script needs a connection, but only this file should
know the driver, the URL, and the SSL details. If we swap drivers or add pooling
later, nothing else changes.
"""

from contextlib import contextmanager
import psycopg

from config import require_database_url


@contextmanager
def get_connection():
    """Yield a psycopg connection, guaranteed to close afterward.

    Usage:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("select 1")

    psycopg commits automatically when the `with` block exits cleanly, and
    rolls back if an exception escapes — so a half-finished write never lands.
    """
    conn = psycopg.connect(require_database_url())
    try:
        yield conn
    finally:
        conn.close()
