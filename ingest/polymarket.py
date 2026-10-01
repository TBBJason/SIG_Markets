"""Phase 1 ingestor: Polymarket -> normalize -> quote_snapshots.

Usage:
  python -m ingest.polymarket --event which-party-will-win-the-senate-in-2026
  python -m ingest.polymarket --search "senate 2026"
  python -m ingest.polymarket --top 50                 # default
  python -m ingest.polymarket --event <slug> --loop 300 # snapshot every 5 min
  add --dry-run to print without touching the DB

Each Polymarket market is binary. We record the FIRST outcome token's prices
(usually "Yes"; for team-vs-team markets it's a team name, kept in `option`).
external_id = conditionId, which is what you put in source_mappings.
"""

from __future__ import annotations

import argparse

from clients.polymarket import PolymarketClient
from ingest.common import Quote, _num, add_run_args, run


def to_quote(m: dict) -> Quote | None:
    # Skip placeholders ("Party A") and anything not live.
    if not m.get("active") or m.get("closed") or not m.get("conditionId"):
        return None
    outcomes = m.get("outcomes") or []
    prices = m.get("outcomePrices") or []
    tokens = m.get("clobTokenIds") or []
    last = _num(m.get("lastTradePrice"))
    if last is None and prices:
        last = _num(prices[0])
    return Quote(
        source_id="polymarket",
        external_id=m["conditionId"],
        market_id=m.get("_event_slug"),
        title=m.get("question") or m.get("slug") or m["conditionId"],
        option=outcomes[0] if outcomes else None,
        status="open",
        closes_at=m.get("endDate"),
        best_bid=_num(m.get("bestBid")),
        best_ask=_num(m.get("bestAsk")),
        last_price=last,
        volume=_num(m.get("volumeNum") or m.get("volume")),
        liquidity=_num(m.get("liquidityNum") or m.get("liquidity")),
        extra={
            "slug": m.get("slug"),
            "outcomes": outcomes,
            "outcome_prices": prices,
            "clob_token_ids": tokens,
            "volume_24h": _num(m.get("volume24hr")),
        },
    )


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--event", action="append", default=[], metavar="SLUG",
                   help="event slug from the polymarket.com URL (repeatable)")
    p.add_argument("--search", metavar="QUERY", help="text search over active events")
    p.add_argument("--top", type=int, default=50, help="N most-traded open markets (used if no --event/--search)")
    add_run_args(p)
    args = p.parse_args()
    client = PolymarketClient()

    def fetch():
        if args.event or args.search:
            raw = [m for slug in args.event for m in client.event_markets(slug)]
            if args.search:
                raw += client.search_markets(args.search)
        else:
            raw = client.top_markets(args.top)
        # De-duplicate (an event can come back from both --event and --search).
        quotes = {}
        for m in raw:
            q = to_quote(m)
            if q:
                quotes[q.external_id] = q
        return list(quotes.values())

    run(fetch, args, "polymarket")


if __name__ == "__main__":
    main()
