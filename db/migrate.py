"""A deliberately tiny, transparent migration runner.

There are heavy migration tools (Alembic, etc.), but for learning we want
zero magic. The whole idea fits in one screen:

  1. Find every .sql file in db/migrations, sorted by name.
  2. Skip any already recorded in the schema_migrations table.
  3. Run the rest, each inside a transaction, and record it.

Run it with:   python -m db.migrate
Re-running is safe: applied files are skipped (the runner is "idempotent").
"""

from pathlib import Path

import psycopg

from db.connection import get_connection

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def _already_applied(cur) -> set[str]:
    """Return the set of migration filenames already applied.

    On the very first run the schema_migrations table doesn't exist yet, so a
    missing-table error just means 'nothing applied'.
    """
    try:
        cur.execute("SELECT filename FROM schema_migrations")
        return {row[0] for row in cur.fetchall()}
    except psycopg.errors.UndefinedTable:
        cur.connection.rollback()  # clear the failed transaction state
        return set()


def run() -> None:
    files = sorted(MIGRATIONS_DIR.glob("*.sql"))
    if not files:
        print("No migration files found.")
        return

    with get_connection() as conn:
        with conn.cursor() as cur:
            applied = _already_applied(cur)

            for path in files:
                name = path.name
                if name in applied:
                    print(f"skip   {name} (already applied)")
                    continue

                print(f"apply  {name}")
                sql = path.read_text()
                # Each file runs as one transaction: it fully applies or not at all.
                cur.execute(sql)
                cur.execute(
                    "INSERT INTO schema_migrations (filename) VALUES (%s)",
                    (name,),
                )
                conn.commit()

    print("Migrations complete.")


if __name__ == "__main__":
    run()
