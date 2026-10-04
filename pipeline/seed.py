"""Load reference data (seeds/) into the database.

    python -m pipeline.seed

Two kinds of data, two kinds of write:
- REFERENCE data (sources, questions, mappings) describes the world. It gets
  UPSERTED: insert if new, update if it changed. Re-running is harmless.
- OBSERVATIONS (quote_snapshots) are facts about a moment. They are only ever
  APPENDED — see pipeline/ingest.py.

Layout (hand-written and generated files are kept apart, so a generator can
never overwrite a human decision):
    seeds/sources.csv
    seeds/questions/*.csv                 every file is loaded
    seeds/mappings/<source>[.<part>].csv  e.g. polymarket.manual.csv, polymarket.catalog.csv

The mapping files are the source of truth: a mapping removed from every file
for a source is deleted from the DB on the next seed. History is safe, because
snapshots reference question_key, not the mapping row.
"""

from __future__ import annotations

import csv
from collections import defaultdict
from pathlib import Path
from typing import Dict, List

SEEDS_DIR = Path(__file__).resolve().parent.parent / "seeds"

# Put this in a mapping's `notes` when the source settles the contract on a
# materially DIFFERENT event from our question (see docs/concepts/phase2.md §2).
# The contract stays mapped, so it's still snapshotted and still shows up in
# `compare` for monitoring, but `size` refuses to put money on it.
RULES_DIFFER = "RULES-DIFFER"


def read_csv(path: Path) -> List[Dict[str, str]]:
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


def _truthy(value: str) -> bool:
    return value.strip().lower() == "true"


def load_questions() -> List[Dict[str, str]]:
    """Every questions/*.csv, with a duplicate-key check across files."""
    rows, origin = [], {}
    for path in sorted((SEEDS_DIR / "questions").glob("*.csv")):
        for q in read_csv(path):
            key = q["question_key"]
            if key in origin:
                raise ValueError(f"question {key} defined in both {origin[key]} and {path.name}")
            origin[key] = path.name
            q.setdefault("district", "")
            rows.append(q)
    return rows


def load_mappings() -> Dict[str, List[Dict[str, str]]]:
    """{source_id: [mapping rows]} from mappings/<source>[.<part>].csv.

    Two checks, because a question fed by two contracts of the same source (or
    one contract mapped twice) would double-count it in every average later:
      - an external_id may appear only once per source
      - a question_key may be mapped only once per source
    """
    by_source: Dict[str, List[Dict[str, str]]] = defaultdict(list)
    for path in sorted((SEEDS_DIR / "mappings").glob("*.csv")):
        source_id = path.name.split(".")[0]      # polymarket.catalog.csv -> polymarket
        for m in read_csv(path):
            by_source[source_id].append({**m, "_file": path.name})
    for source_id, rows in by_source.items():
        for field in ("external_id", "question_key"):
            seen: Dict[str, str] = {}
            for m in rows:
                if m[field] in seen:
                    raise ValueError(
                        f"{source_id}: {field} {m[field]} appears in both {seen[m[field]]} and {m['_file']}"
                    )
                seen[m[field]] = m["_file"]
    return by_source


def load_mappings_from_csv(source_id: str) -> List[Dict]:
    """Mappings joined with their race_key, straight from the CSVs (no DB).
    Used by `ingest --dry-run` so you can inspect output before any writes."""
    race_of = {q["question_key"]: q["race_key"] for q in load_questions()}
    return [
        {
            "external_id": m["external_id"],
            "question_key": m["question_key"],
            "race_key": race_of[m["question_key"]],
            "yes_means_yes": _truthy(m["yes_means_yes"]),
            "notes": m.get("notes") or "",
        }
        for m in load_mappings().get(source_id, [])
    ]


def run() -> None:
    from db.ledger import record

    # seed is reference data: one ledger row per run makes "when was the
    # mapping set last applied, and how many rows did it carry?" answerable
    # from SQL — useful precisely because seed can also DELETE mappings.
    with record("seed") as run_row:
        _seed(run_row)


def _seed(run_row) -> None:
    from db.connection import get_connection  # imported here so --dry-run paths needn't a DB

    sources = read_csv(SEEDS_DIR / "sources.csv")
    questions = load_questions()
    mappings = load_mappings()

    # Validate references BEFORE writing anything: a mapping to an unknown
    # question would otherwise fail halfway through with a FK error.
    known = {q["question_key"] for q in questions}
    for source_id, rows in mappings.items():
        missing = sorted({m["question_key"] for m in rows} - known)
        if missing:
            raise ValueError(f"{source_id} mappings reference unknown questions: {missing[:5]}")

    with get_connection() as conn, conn.cursor() as cur:
        # executemany sends all rows in one pipelined batch instead of one
        # network round trip per row (~2,000 rows to Neon: seconds, not minutes).
        cur.executemany(
            """
            INSERT INTO sources (source_id, name, type, url)
            VALUES (%(source_id)s, %(name)s, %(type)s, NULLIF(%(url)s, ''))
            ON CONFLICT (source_id) DO UPDATE
               SET name = EXCLUDED.name, type = EXCLUDED.type, url = EXCLUDED.url
            """,
            sources,
        )
        cur.executemany(
            """
            INSERT INTO questions
                (question_key, race_key, cycle, state, office, district, party, title, resolves_on)
            VALUES
                (%(question_key)s, %(race_key)s, %(cycle)s, %(state)s, %(office)s,
                 NULLIF(%(district)s, ''), %(party)s, %(title)s, NULLIF(%(resolves_on)s, '')::date)
            ON CONFLICT (question_key) DO UPDATE
               SET race_key = EXCLUDED.race_key, cycle = EXCLUDED.cycle,
                   state = EXCLUDED.state, office = EXCLUDED.office,
                   district = EXCLUDED.district, party = EXCLUDED.party,
                   title = EXCLUDED.title, resolves_on = EXCLUDED.resolves_on
            """,
            questions,
        )
        total = 0
        for source_id, rows in sorted(mappings.items()):
            cur.executemany(
                """
                INSERT INTO source_mappings
                    (source_id, external_id, question_key, yes_means_yes, notes)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (source_id, external_id) DO UPDATE
                   SET question_key = EXCLUDED.question_key,
                       yes_means_yes = EXCLUDED.yes_means_yes,
                       notes = EXCLUDED.notes
                """,
                [
                    (source_id, m["external_id"], m["question_key"],
                     _truthy(m["yes_means_yes"]), m.get("notes") or None)
                    for m in rows
                ],
            )
            # Remove mappings for this source that are no longer in any file.
            cur.execute(
                "DELETE FROM source_mappings WHERE source_id = %s AND NOT (external_id = ANY(%s))",
                (source_id, [m["external_id"] for m in rows]),
            )
            total += len(rows)
        conn.commit()

    run_row.rows = total
    run_row.note(f"{len(sources)} sources, {len(questions)} questions, {total} mappings")
    print(f"Seeded {len(sources)} sources, {len(questions)} questions, "
          f"{total} mappings across {len(mappings)} source(s).")


if __name__ == "__main__":
    run()
