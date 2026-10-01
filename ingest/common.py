"""The source-independent half of every ingestor.

Each source-specific ingestor turns API JSON into a list of `Quote` records.
Everything after that — de-vigging, writing contracts and snapshots, printing —
happens here, identically for every source. That's what keeps SIG "just
another source" (see docs/concepts/phase0.md §5).

From order book to probability
------------------------------
All prices here are YES prices in [0, 1].
  * Cost to buy YES  = best ask                -> raw_yes
  * Cost to buy NO   = 1 - best bid (YES bid)  -> raw_no
raw_yes + raw_no = 1 + spread, i.e. the spread *is* the overround, so the
Phase 0 de-vig formula  raw_yes / (raw_yes + raw_no)  applies unchanged.
If one side of the book is empty we fall back to the last trade price, and if
there's nothing at all, implied_prob is NULL (no fake numbers).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone


@dataclass
class Quote:
    source_id: str
    external_id: str
    title: str
    market_id: str | None = None
    option: str | None = None
    status: str | None = None
    closes_at: str | None = None
    best_bid: float | None = None
    best_ask: float | None = None
    last_price: float | None = None
    volume: float | None = None
    liquidity: float | None = None
    extra: dict = field(default_factory=dict)

    @property
    def raw_yes(self):
        return self.best_ask

    @property
    def raw_no(self):
        return None if self.best_bid is None else round(1 - self.best_bid, 6)

    @property
    def implied_prob(self):
        return implied_prob(self.best_bid, self.best_ask, self.last_price)

    @property
    def spread(self):
        if self.best_bid is None or self.best_ask is None:
            return None
        return round(self.best_ask - self.best_bid, 6)


def _num(x):
    """Coerce API numbers (sometimes strings, sometimes null) to float/None."""
    if x is None or x == "":
        return None
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def implied_prob(best_bid, best_ask, last_price):
    bid, ask, last = _num(best_bid), _num(best_ask), _num(last_price)
    if bid is not None and ask is not None and ask >= bid:
        raw_yes, raw_no = ask, 1 - bid
        return round(raw_yes / (raw_yes + raw_no), 6)
    return last


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------
UPSERT_CONTRACT = """
INSERT INTO source_contracts
    (source_id, external_id, market_id, title, option, status, closes_at, extra_json, last_seen_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (source_id, external_id) DO UPDATE SET
    market_id    = EXCLUDED.market_id,
    title        = EXCLUDED.title,
    option       = EXCLUDED.option,
    status       = EXCLUDED.status,
    closes_at    = EXCLUDED.closes_at,
    extra_json   = EXCLUDED.extra_json,
    last_seen_at = EXCLUDED.last_seen_at
"""

# question_key is looked up from the hand-built mapping table at insert time;
# it's NULL until someone maps the contract (and that's fine).
INSERT_SNAPSHOT = """
INSERT INTO quote_snapshots
    (source_id, external_id, question_key, captured_at,
     raw_yes, raw_no, implied_prob, best_bid, best_ask, last_price,
     volume, liquidity, extra_json)
VALUES (%s, %s,
        (SELECT question_key FROM source_mappings m
          WHERE m.source_id = %s AND m.external_id = %s),
        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""


def store(quotes: list[Quote]) -> int:
    """Upsert contracts and append one snapshot per quote, in one transaction.

    Every snapshot in a run shares one captured_at, so a run is a consistent
    cross-section you can query as a unit.
    """
    from psycopg.types.json import Jsonb  # imported lazily: --dry-run needs no DB deps

    from db.connection import get_connection

    now = datetime.now(timezone.utc)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.executemany(UPSERT_CONTRACT, [
                (q.source_id, q.external_id, q.market_id, q.title, q.option, q.status,
                 q.closes_at, Jsonb(q.extra), now)
                for q in quotes
            ])
            cur.executemany(INSERT_SNAPSHOT, [
                (q.source_id, q.external_id, q.source_id, q.external_id, now,
                 q.raw_yes, q.raw_no, q.implied_prob, q.best_bid, q.best_ask, q.last_price,
                 q.volume, q.liquidity, Jsonb({"spread": q.spread}))
                for q in quotes
            ])
        conn.commit()
    return len(quotes)


# ---------------------------------------------------------------------------
# Human output
# ---------------------------------------------------------------------------
def _fmt(x):
    return "   -  " if x is None else f"{x:6.3f}"


def print_table(quotes: list[Quote], limit: int | None = None) -> None:
    print(f"{'prob':>6} {'bid':>6} {'ask':>6} {'last':>6}  option / title")
    for q in quotes[:limit]:
        label = f"[{q.option}] " if q.option and q.option.upper() not in ("YES",) else ""
        print(f"{_fmt(q.implied_prob)} {_fmt(q.best_bid)} {_fmt(q.best_ask)} {_fmt(q.last_price)}  "
              f"{label}{q.title[:90]}")
    if limit and len(quotes) > limit:
        print(f"... and {len(quotes) - limit} more")


def dump_json(quotes: list[Quote]) -> str:
    return json.dumps([{**q.__dict__, "implied_prob": q.implied_prob, "spread": q.spread}
                       for q in quotes], indent=2, default=str)



# ---------------------------------------------------------------------------
# Shared CLI loop
# ---------------------------------------------------------------------------
def add_run_args(parser) -> None:
    parser.add_argument("--dry-run", action="store_true",
                        help="fetch and print, don't touch the database")
    parser.add_argument("--json", action="store_true", help="with --dry-run, print JSON instead of a table")
    parser.add_argument("--loop", type=int, metavar="SECONDS",
                        help="repeat every SECONDS until Ctrl-C (one snapshot per run)")


def run(fetch, args, source_name: str) -> None:
    """Call fetch() -> list[Quote], then print or store; optionally forever."""
    import time

    while True:
        started = time.monotonic()
        try:
            quotes = fetch()
            if args.dry_run:
                if args.json:
                    print(dump_json(quotes))
                else:
                    print_table(quotes, limit=60)
                print(f"{source_name}: fetched {len(quotes)} contracts (dry run, nothing stored)")
            else:
                n = store(quotes)
                print(f"{datetime.now(timezone.utc):%H:%M:%S} {source_name}: stored {n} snapshots")
        except Exception as exc:  # in --loop mode, one bad poll shouldn't kill the collector
            if not args.loop:
                raise
            print(f"{source_name}: poll failed, will retry: {exc}")
        if not args.loop:
            return
        time.sleep(max(0, args.loop - (time.monotonic() - started)))
