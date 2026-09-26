"""Pull current Polymarket prices for every mapped question and append snapshots.

    python -m pipeline.ingest              # fetch + write to the database
    python -m pipeline.ingest --dry-run    # fetch + print only; reads mappings
                                           # from seeds/ CSVs, needs no database

Every run shares ONE captured_at timestamp, so all quotes from a run describe
the same instant and can be compared (or summed across a race) fairly.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from typing import Dict, List, Tuple

from pipeline.sources import polymarket
from pipeline.sources.polymarket import Quote

SOURCE_ID = "polymarket"


def load_mappings_from_db(cur) -> List[Dict]:
    cur.execute(
        """
        SELECT m.external_id, m.question_key, q.race_key, m.yes_means_yes
          FROM source_mappings m
          JOIN questions q USING (question_key)
         WHERE m.source_id = %s
         ORDER BY q.race_key, m.question_key
        """,
        (SOURCE_ID,),
    )
    cols = ["external_id", "question_key", "race_key", "yes_means_yes"]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def collect(mappings: List[Dict]) -> Tuple[List[Tuple[Dict, Quote]], List[str]]:
    """Fetch + normalize. One bad market is reported, not fatal to the run."""
    raw_by_id = polymarket.fetch_markets([m["external_id"] for m in mappings])
    good, errors = [], []
    for m in mappings:
        raw = raw_by_id.get(m["external_id"])
        if raw is None:
            errors.append(f"{m['question_key']}: market {m['external_id']} not returned by API")
            continue
        try:
            good.append((m, polymarket.normalize(raw, m["yes_means_yes"])))
        except ValueError as exc:
            errors.append(f"{m['question_key']}: {exc}")
    return good, errors


def insert_snapshots(cur, rows: List[Tuple[Dict, Quote]], captured_at: datetime) -> None:
    cur.executemany(
        """
        INSERT INTO quote_snapshots
            (source_id, question_key, captured_at, raw_yes, raw_no, implied_prob,
             best_bid, best_ask, last_trade, volume, liquidity, extra_json)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
        """,
        [
            (
                SOURCE_ID, m["question_key"], captured_at,
                q.raw_yes, q.raw_no, q.implied_prob,
                q.best_bid, q.best_ask, q.last_trade,
                q.volume, q.liquidity, json.dumps(q.extra),
            )
            for m, q in rows
        ],
    )


def _fmt(x) -> str:
    return "   -  " if x is None else f"{x:.4f}"


def report(rows: List[Tuple[Dict, Quote]]) -> None:
    print(f"\n{'question':18} {'prob':>7} {'bid':>7} {'ask':>7} {'spread':>7}  rule")
    for m, q in rows:
        spr = (q.best_ask - q.best_bid) if q.best_bid is not None and q.best_ask is not None else None
        print(
            f"{m['question_key']:18} {_fmt(q.implied_prob):>7} {_fmt(q.best_bid):>7} "
            f"{_fmt(q.best_ask):>7} {_fmt(spr):>7}  {q.extra['price_rule']}"
        )

    # Preview of Phase 3: mutually exclusive outcomes of one race should sum
    # to ~1. The gap is the race-level overround (or a missing outcome).
    sums: Dict[str, Decimal] = defaultdict(Decimal)
    counts: Dict[str, int] = defaultdict(int)
    for m, q in rows:
        if q.implied_prob is not None:
            sums[m["race_key"]] += q.implied_prob
            counts[m["race_key"]] += 1
    print(f"\n{'race':14} {'outcomes':>8} {'sum':>7} {'overround':>10}")
    for race, total in sums.items():
        print(f"{race:14} {counts[race]:>8} {total:>7.4f} {total - 1:>+10.4f}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="print only; no DB needed")
    args = parser.parse_args(argv)

    captured_at = datetime.now(timezone.utc)

    if args.dry_run:
        from pipeline.seed import load_mappings_from_csv

        rows, errors = collect(load_mappings_from_csv(SOURCE_ID))
        report(rows)
        print(f"\nDRY RUN at {captured_at.isoformat()}: {len(rows)} quotes, nothing written.")
    else:
        from db.connection import get_connection

        with get_connection() as conn, conn.cursor() as cur:
            mappings = load_mappings_from_db(cur)
            if not mappings:
                print("No polymarket mappings in the DB. Run `python -m pipeline.seed` first.")
                return 1
            rows, errors = collect(mappings)
            insert_snapshots(cur, rows, captured_at)
            conn.commit()  # all rows from this run land together, or none do
        report(rows)
        print(f"\nWrote {len(rows)} snapshots at {captured_at.isoformat()}.")

    for e in errors:
        print(f"  ERROR {e}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
