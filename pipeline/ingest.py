"""Pull current prices for every mapped question from one source and append snapshots.

    python -m pipeline.ingest                    # Polymarket (default)
    python -m pipeline.ingest --source kalshi    # Kalshi
    python -m pipeline.ingest --source all       # every mapped source, one run each
    python -m pipeline.ingest --dry-run          # fetch + print only; reads mappings
                                                 # from seeds/ CSVs, needs no database

SIG is different (we snapshot every contract, mapped or not), so it has its
own command: python -m pipeline.ingest_sig

Every run shares ONE captured_at timestamp, so all quotes from a run describe
the same instant and can be compared (or summed across a race) fairly.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from typing import Dict, List, Tuple

from db.ledger import record
from pipeline.quote import Quote
from pipeline.sources import kalshi, polymarket

# Every source ingested from a mapping table. Each module provides
# fetch_markets(ids) -> {id: raw} and normalize(raw, yes_means_yes) -> Quote.
SOURCES = {"polymarket": polymarket, "kalshi": kalshi}


def load_mappings_from_db(cur, source_id: str) -> List[Dict]:
    cur.execute(
        """
        SELECT m.external_id, m.question_key, q.race_key, m.yes_means_yes
          FROM source_mappings m
          JOIN questions q USING (question_key)
         WHERE m.source_id = %s
         ORDER BY q.race_key, m.question_key
        """,
        (source_id,),
    )
    cols = ["external_id", "question_key", "race_key", "yes_means_yes"]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def collect(source_id: str, mappings: List[Dict]) -> Tuple[List[Tuple[Dict, Quote]], List[str]]:
    """Fetch + normalize. One bad market is reported, not fatal to the run."""
    source = SOURCES[source_id]
    raw_by_id = source.fetch_markets([m["external_id"] for m in mappings])
    good, errors = [], []
    for m in mappings:
        raw = raw_by_id.get(m["external_id"])
        if raw is None:
            errors.append(f"{m['question_key']}: market {m['external_id']} not returned by API")
            continue
        try:
            good.append((m, source.normalize(raw, m["yes_means_yes"])))
        except ValueError as exc:
            errors.append(f"{m['question_key']}: {exc}")
    return good, errors


def insert_snapshots(cur, source_id: str, rows: List[Tuple[Dict, Quote]], captured_at: datetime) -> None:
    cur.executemany(
        """
        INSERT INTO quote_snapshots
            (source_id, external_id, question_key, captured_at, raw_yes, raw_no, implied_prob,
             best_bid, best_ask, last_trade, volume, liquidity, extra_json)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
        """,
        [
            (
                source_id, m.get("external_id"), m["question_key"], captured_at,
                q.raw_yes, q.raw_no, q.implied_prob,
                q.best_bid, q.best_ask, q.last_trade,
                q.volume, q.liquidity, json.dumps(q.extra),
            )
            for m, q in rows
        ],
    )


def _fmt(x) -> str:
    return "   -  " if x is None else f"{x:.4f}"


def _spread(q: Quote):
    return (q.best_ask - q.best_bid) if q.best_bid is not None and q.best_ask is not None else None


def _quantile(sorted_vals: List[Decimal], p: float) -> Decimal:
    return sorted_vals[min(len(sorted_vals) - 1, int(p * len(sorted_vals)))]


def report(rows: List[Tuple[Dict, Quote]], verbose: bool = False, top: int = 10) -> None:
    if verbose:
        print(f"\n{'question':28} {'prob':>7} {'bid':>7} {'ask':>7} {'spread':>7}  rule")
        for m, q in rows:
            print(f"{m['question_key']:28} {_fmt(q.implied_prob):>7} {_fmt(q.best_bid):>7} "
                  f"{_fmt(q.best_ask):>7} {_fmt(_spread(q)):>7}  {q.extra['price_rule']}")

    # 1. Which rule produced each probability? Lots of last_trade = thin markets.
    rules = Counter(q.extra["price_rule"] for _, q in rows)
    print("\nprice rule used:", ", ".join(f"{r}={n}" for r, n in rules.most_common()))

    # 2. Spread distribution: the per-quote trust signal, summarized.
    spreads = sorted(s for s in (_spread(q) for _, q in rows) if s is not None)
    if spreads:
        wide = sum(s > Decimal("0.10") for s in spreads)
        print(f"spread: median {_quantile(spreads, 0.5):.3f} | p90 {_quantile(spreads, 0.9):.3f} "
              f"| max {spreads[-1]:.3f} | {wide} of {len(spreads)} wider than $0.10")

    # 3. Race sums (preview of Phase 3): mutually exclusive outcomes should
    # sum to ~1. A big gap = noisy midpoints, a thin book, or a missing
    # outcome (see seeds/catalog/polymarket_review.csv for partly mapped races).
    sums: Dict[str, Decimal] = defaultdict(Decimal)
    counts: Dict[str, int] = defaultdict(int)
    for m, q in rows:
        if q.implied_prob is not None:
            sums[m["race_key"]] += q.implied_prob
            counts[m["race_key"]] += 1
    worst = sorted(sums, key=lambda r: abs(sums[r] - 1), reverse=True)
    print(f"\n{len(sums)} races; the {min(top, len(worst))} whose outcomes sum furthest from 1:")
    print(f"{'race':26} {'outcomes':>8} {'sum':>7} {'overround':>10}")
    for race in worst[:top]:
        print(f"{race:26} {counts[race]:>8} {sums[race]:>7.4f} {sums[race] - 1:>+10.4f}")


def run_source(source_id: str, dry_run: bool, verbose: bool) -> int:
    captured_at = datetime.now(timezone.utc)
    print(f"\n=== {source_id} ===")

    # One ledger row per source per run, so "did Kalshi ingest succeed?" is a
    # SQL question. --dry-run writes nothing and needs no DB, so it is not
    # recorded: the ledger must only ever describe real writes.
    with record(f"ingest:{source_id}", enabled=not dry_run) as run:
        if dry_run:
            from pipeline.seed import load_mappings_from_csv

            rows, errors = collect(source_id, load_mappings_from_csv(source_id))
            report(rows, verbose=verbose)
            print(f"\nDRY RUN at {captured_at.isoformat()}: {len(rows)} quotes, nothing written.")
        else:
            from db.connection import get_connection

            with get_connection() as conn, conn.cursor() as cur:
                mappings = load_mappings_from_db(cur, source_id)
                if not mappings:
                    print(f"No {source_id} mappings in the DB. Run `python -m pipeline.seed` first.")
                    run.rows = 0
                    run.partial("no mappings in the DB; run pipeline.seed")
                    return 1
                rows, errors = collect(source_id, mappings)
                insert_snapshots(cur, source_id, rows, captured_at)
                conn.commit()  # all rows from this run land together, or none do
            report(rows, verbose=verbose)
            print(f"\nWrote {len(rows)} {source_id} snapshots at {captured_at.isoformat()}.")

        run.rows = len(rows)
        if errors:
            # 'partial' exists for exactly this case: the good rows are already
            # committed, so the snapshot is fresh AND incomplete. Recording it
            # as plain success would hide that from every freshness check.
            run.partial(f"{len(rows)} quotes written, {len(errors)} markets errored")

    for e in errors:
        print(f"  ERROR {e}", file=sys.stderr)
    return 1 if errors else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", default="polymarket", choices=[*SOURCES, "all"])
    parser.add_argument("--dry-run", action="store_true", help="print only; no DB needed")
    parser.add_argument("--verbose", action="store_true", help="print every quote, not just the summary")
    args = parser.parse_args(argv)

    sources = list(SOURCES) if args.source == "all" else [args.source]
    # One source failing (API down) must not stop the others from being recorded.
    status = 0
    for source_id in sources:
        try:
            status = max(status, run_source(source_id, args.dry_run, args.verbose))
        except Exception as exc:
            if len(sources) == 1:
                raise
            print(f"  ERROR {source_id} run failed: {exc}", file=sys.stderr)
            status = 1
    return status


if __name__ == "__main__":
    sys.exit(main())
