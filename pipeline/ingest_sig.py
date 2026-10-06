"""Snapshot EVERY open contract in the SIG competition, mapped or not.

    python -m pipeline.ingest_sig --whoami        # check the key, list tournament slugs
    python -m pipeline.ingest_sig --dry-run       # fetch + print, needs no database
    python -m pipeline.ingest_sig                 # one snapshot of every open exchange
    python -m pipeline.ingest_sig --loop 300       # ... every 300 s until Ctrl-C
    python -m pipeline.ingest_sig --tournament <slug>   # instead of SIG_TOURNAMENT

Unlike Polymarket/Kalshi, we don't start from a mapping table: SIG is the
market we trade and we want its full history from minute one. So every run
  1. upserts each exchange into source_contracts (the catalogue), and
  2. appends one quote_snapshots row per exchange; question_key is filled in
     from seeds/mappings/sig.manual.csv when the exchange is mapped, else NULL.

To map a SIG contract: find its exchange id in the --dry-run table, add a row to
seeds/mappings/sig.manual.csv (and the question to seeds/questions/manual.csv
if it's new), then `python -m pipeline.seed`. Mapped contracts show up in
`python -m pipeline.compare`.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from typing import Dict, List, Tuple

from config import SIG_TOURNAMENT
from db.ledger import record
from pipeline.quote import Quote
from pipeline.sources import sig

SOURCE_ID = "sig"


def load_sig_mappings(use_db: bool) -> Dict[str, Dict]:
    """{exchange_id: {question_key, yes_means_yes, notes}} from the DB or the seed CSVs."""
    if use_db:
        from db.connection import get_connection

        with get_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT external_id, question_key, yes_means_yes, COALESCE(notes, '') "
                        "FROM source_mappings WHERE source_id = %s", (SOURCE_ID,))
            return {r[0]: {"question_key": r[1], "yes_means_yes": r[2], "notes": r[3]}
                    for r in cur.fetchall()}
    from pipeline.seed import load_mappings_from_csv

    return {m["external_id"]: m for m in load_mappings_from_csv(SOURCE_ID)}


def collect(client: sig.SigClient, slug: str, tid: str, status: str, mappings: Dict[str, Dict]):
    markets = client.tournament_markets(slug, status=status)
    rows = sig.contracts(markets, slug)
    prices = client.prices([r["external_id"] for r in rows], tid) if rows else {}
    out: List[Tuple[Dict, Quote]] = []
    for r in rows:
        m = mappings.get(r["external_id"], {})
        q = sig.normalize(prices.get(r["external_id"], {}), m.get("yes_means_yes", True))
        out.append(({**r, "question_key": m.get("question_key")}, q))
    return out


def store(rows: List[Tuple[Dict, Quote]], captured_at: datetime) -> None:
    from db.connection import get_connection

    with get_connection() as conn, conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO source_contracts
                (source_id, external_id, market_id, title, option, status, closes_at,
                 extra_json, last_seen_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
            ON CONFLICT (source_id, external_id) DO UPDATE SET
                market_id = EXCLUDED.market_id, title = EXCLUDED.title,
                option = EXCLUDED.option, status = EXCLUDED.status,
                closes_at = EXCLUDED.closes_at, extra_json = EXCLUDED.extra_json,
                last_seen_at = EXCLUDED.last_seen_at
            """,
            [(SOURCE_ID, c["external_id"], c["market_id"], c["title"], c["option"], c["status"],
              c["closes_at"], json.dumps(c["extra"]), captured_at) for c, _ in rows],
        )
        cur.executemany(
            """
            INSERT INTO quote_snapshots
                (source_id, external_id, question_key, captured_at, raw_yes, raw_no,
                 implied_prob, best_bid, best_ask, last_trade, volume, liquidity, extra_json)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            """,
            [(SOURCE_ID, c["external_id"], c["question_key"], captured_at, q.raw_yes, q.raw_no,
              q.implied_prob, q.best_bid, q.best_ask, q.last_trade, q.volume, q.liquidity,
              json.dumps({**q.extra, "market_id": c["market_id"]})) for c, q in rows],
        )
        conn.commit()


def _fmt(x) -> str:
    return "   -  " if x is None else f"{x:6.3f}"


def report(rows: List[Tuple[Dict, Quote]], limit: int = 80) -> None:
    print(f"\n{'exchange':>9} {'prob':>6} {'bid':>6} {'ask':>6} {'last':>6}  {'mapped to':24} option / title")
    for c, q in rows[:limit]:
        opt = "" if (c["option"] or "").upper() in ("", "YES") else f"[{c['option']}] "
        print(f"{c['external_id']:>9} {_fmt(q.implied_prob)} {_fmt(q.best_bid)} {_fmt(q.best_ask)} "
              f"{_fmt(q.last_trade)}  {(c['question_key'] or '-'):24} {opt}{c['title'][:80]}")
    if len(rows) > limit:
        print(f"... and {len(rows) - limit} more")

    # Free in-SIG check: outcomes of one multi-outcome market should sum to ~1.
    sums: Dict[str, List] = defaultdict(lambda: [Decimal(0), 0, 0, ""])
    for c, q in rows:
        if c["extra"].get("is_multi_outcome"):
            s = sums[c["market_id"]]
            s[2] += 1
            s[3] = c["title"]
            if q.implied_prob is not None:
                s[0] += q.implied_prob
                s[1] += 1
    if sums:
        print("\nmulti-outcome markets (priced outcomes should sum to ~1):")
        for mid, (total, priced, n, title) in sorted(sums.items(), key=lambda kv: -abs(kv[1][0] - 1)):
            print(f"  market {mid:>6}: sum {total:6.3f} over {priced}/{n} priced outcomes  {title[:70]}")
    mapped = sum(1 for c, _ in rows if c["question_key"])
    no_book = sum(1 for _, q in rows if q.best_bid is None and q.best_ask is None)
    print(f"\n{len(rows)} contracts, {mapped} mapped to questions, {no_book} with an empty book.")


def whoami(client: sig.SigClient) -> None:
    acct = client.account()
    print(f"key OK: user {acct.get('username')!r}, balance {acct.get('balance')}")
    ts = client.my_tournaments()
    if not ts:
        print("No tournaments visible to this key yet.")
    for t in ts:
        print(f"  slug={t.get('slug')!s:32} status={t.get('status')!s:10} "
              f"markets={t.get('marketCount')!s:5} {t.get('name')}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tournament", default=SIG_TOURNAMENT, metavar="SLUG",
                        help="tournament slug (default: SIG_TOURNAMENT from .env)")
    parser.add_argument("--status", default="open", choices=["open", "closed", "settled", "any"])
    parser.add_argument("--whoami", action="store_true", help="verify the key and list tournaments")
    parser.add_argument("--dry-run", action="store_true", help="print only; no DB needed")
    parser.add_argument("--loop", type=int, metavar="SECONDS", help="repeat every SECONDS until Ctrl-C")
    args = parser.parse_args(argv)

    try:
        client = sig.SigClient()
        if args.whoami:
            whoami(client)
            return 0
        if not args.tournament:
            print("No tournament: pass --tournament SLUG or set SIG_TOURNAMENT (see --whoami).",
                  file=sys.stderr)
            return 1
        t = client.tournament(args.tournament)
        print(f"SIG tournament {t['name']!r} ({t['status']}), id {t['id']}, "
              f"balance {t.get('myBalance')} {t.get('currencyName')}")
    except (sig.SigError, RuntimeError) as exc:
        print(exc, file=sys.stderr)
        return 1

    while True:
        started = time.monotonic()
        captured_at = datetime.now(timezone.utc)
        try:
            # `record` sits INSIDE the try on purpose: a failed poll marks its
            # own ledger row 'failed' and re-raises, and the except below then
            # keeps the collector alive. Without the ledger row, a poll that
            # fails every time for hours is invisible until you read stderr.
            with record("ingest_sig", enabled=not args.dry_run) as run:
                mappings = load_sig_mappings(use_db=not args.dry_run)
                rows = collect(client, args.tournament, t["id"], args.status, mappings)
                if args.dry_run:
                    report(rows)
                    print(f"DRY RUN at {captured_at.isoformat()}: nothing written.")
                else:
                    store(rows, captured_at)
                    mapped = sum(1 for c, _ in rows if c["question_key"])
                    run.rows = len(rows)
                    run.note(f"{mapped} of {len(rows)} contracts mapped")
                    print(f"{captured_at:%H:%M:%S} wrote {len(rows)} SIG snapshots ({mapped} mapped)")
        except Exception as exc:  # in --loop mode one bad poll must not kill the collector
            if not args.loop:
                raise
            print(f"{captured_at:%H:%M:%S} poll failed, retrying next interval: {exc}", file=sys.stderr)
        if not args.loop:
            return 0
        time.sleep(max(0.0, args.loop - (time.monotonic() - started)))


if __name__ == "__main__":
    sys.exit(main())
