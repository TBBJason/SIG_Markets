"""Load hand-curated reference data (seeds/*.csv) into the database.

    python -m pipeline.seed

Two kinds of data, two kinds of write:
- REFERENCE data (sources, questions, mappings) describes the world. It gets
  UPSERTED: insert if new, update if it changed. Re-running is harmless.
- OBSERVATIONS (quote_snapshots) are facts about a moment. They are only ever
  APPENDED — see pipeline/ingest.py.

The CSVs are the source of truth for mappings: a mapping deleted from the CSV
is deleted from the DB on the next seed, so the DB never ingests a contract
you've decided is wrong. (Snapshots don't reference mappings, so history is safe.)
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Dict, List

SEEDS_DIR = Path(__file__).resolve().parent.parent / "seeds"


def read_csv(path: Path) -> List[Dict[str, str]]:
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


def load_mappings_from_csv(source_id: str) -> List[Dict[str, str]]:
    """Mappings joined with their race_key, straight from the CSVs (no DB).
    Used by `ingest --dry-run` so you can inspect output before any writes."""
    questions = {q["question_key"]: q for q in read_csv(SEEDS_DIR / "questions.csv")}
    rows = []
    for m in read_csv(SEEDS_DIR / "mappings" / f"{source_id}.csv"):
        rows.append(
            {
                "external_id": m["external_id"],
                "question_key": m["question_key"],
                "race_key": questions[m["question_key"]]["race_key"],
                "yes_means_yes": m["yes_means_yes"].strip().lower() == "true",
            }
        )
    return rows


def run() -> None:
    from db.connection import get_connection  # imported here so --help etc. needn't a DB

    sources = read_csv(SEEDS_DIR / "sources.csv")
    questions = read_csv(SEEDS_DIR / "questions.csv")

    with get_connection() as conn, conn.cursor() as cur:
        for s in sources:
            cur.execute(
                """
                INSERT INTO sources (source_id, name, type, url)
                VALUES (%(source_id)s, %(name)s, %(type)s, NULLIF(%(url)s, ''))
                ON CONFLICT (source_id) DO UPDATE
                   SET name = EXCLUDED.name, type = EXCLUDED.type, url = EXCLUDED.url
                """,
                s,
            )

        for q in questions:
            cur.execute(
                """
                INSERT INTO questions
                    (question_key, race_key, cycle, state, office, party, title, resolves_on)
                VALUES
                    (%(question_key)s, %(race_key)s, %(cycle)s, %(state)s, %(office)s,
                     %(party)s, %(title)s, NULLIF(%(resolves_on)s, '')::date)
                ON CONFLICT (question_key) DO UPDATE
                   SET race_key = EXCLUDED.race_key, cycle = EXCLUDED.cycle,
                       state = EXCLUDED.state, office = EXCLUDED.office,
                       party = EXCLUDED.party, title = EXCLUDED.title,
                       resolves_on = EXCLUDED.resolves_on
                """,
                q,
            )

        mapping_files = sorted((SEEDS_DIR / "mappings").glob("*.csv"))
        total_mappings = 0
        for path in mapping_files:
            source_id = path.stem  # polymarket.csv -> 'polymarket'
            rows = read_csv(path)
            for m in rows:
                cur.execute(
                    """
                    INSERT INTO source_mappings
                        (source_id, external_id, question_key, yes_means_yes, notes)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (source_id, external_id) DO UPDATE
                       SET question_key = EXCLUDED.question_key,
                           yes_means_yes = EXCLUDED.yes_means_yes,
                           notes = EXCLUDED.notes
                    """,
                    (
                        source_id,
                        m["external_id"],
                        m["question_key"],
                        m["yes_means_yes"].strip().lower() == "true",
                        m.get("notes") or None,
                    ),
                )
            # Remove mappings for this source that are no longer in the CSV.
            cur.execute(
                "DELETE FROM source_mappings WHERE source_id = %s AND NOT (external_id = ANY(%s))",
                (source_id, [m["external_id"] for m in rows]),
            )
            total_mappings += len(rows)

        conn.commit()

    print(
        f"Seeded {len(sources)} sources, {len(questions)} questions, "
        f"{total_mappings} mappings from {len(mapping_files)} mapping file(s)."
    )


if __name__ == "__main__":
    run()
