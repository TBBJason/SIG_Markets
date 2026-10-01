"""SIG ingestor: every open contract in the competition -> quote_snapshots.

Usage:
  python -m ingest.sig --whoami                    # check key, list your tournaments + slugs
  python -m ingest.sig --tournament <slug> --dry-run
  python -m ingest.sig --tournament <slug>         # one snapshot of every open exchange
  python -m ingest.sig --loop 60                   # every minute (slug from SIG_TOURNAMENT)

Flow (2 + ceil(exchanges/100) requests per run, well inside rate limits):
  1. GET /tournaments/{slug}            -> tournament UUID
  2. GET /tournaments/{slug}/markets    -> markets and their exchanges (paginated)
  3. GET /exchanges/prices?ids=...      -> best bid / ask / last, tournament book

Every exchange becomes one contract (external_id = exchange id). Multi-outcome
markets give one row per outcome sharing market_id; their implied probs should
sum to ~1 — a quick in-SIG mispricing check needing no outside data.
"""

from __future__ import annotations

import argparse
import json
import sys

from clients.http import ApiError
from clients.sig import SigClient
from config import SIG_TOURNAMENT
from ingest.common import Quote, _num, add_run_args, run


def to_quotes(markets: list[dict], prices: list[dict], tournament_slug: str) -> list[Quote]:
    by_exchange = {p["exchangeId"]: p for p in prices}
    quotes = []
    for m in markets:
        for ex in m.get("exchanges", []):
            px = by_exchange.get(ex["id"], {})
            quotes.append(Quote(
                source_id="sig",
                external_id=str(ex["id"]),
                market_id=str(m["id"]),
                title=m["title"],
                option=ex.get("option"),
                status=m.get("status"),
                closes_at=m.get("settlementDate"),
                best_bid=_num(px.get("bestBid")),
                best_ask=_num(px.get("bestAsk")),
                # Tournament latestPrice is null until a tournament trade happens.
                last_price=_num(px.get("latestPrice", ex.get("latestPrice"))),
                extra={
                    "tournament": tournament_slug,
                    "categories": m.get("categories"),
                    "is_composite": m.get("isComposite"),
                    "is_multi_outcome": m.get("isMultiOutcome"),
                    "initial_price": ex.get("initialPrice"),
                },
            ))
    return quotes


def whoami(client: SigClient) -> None:
    acct = client.account()
    print(f"key OK — user {acct.get('username')!r}, balance {acct.get('balance')}")
    tournaments = client.my_tournaments()
    if not tournaments:
        print("No tournaments visible to this key yet.")
    for t in tournaments:
        print(f"  slug={t.get('slug'):<30} status={t.get('status')!s:<10} "
              f"markets={t.get('marketCount')!s:<4} {t.get('name')}")


def main() -> None:
    try:
        _main()
    except ApiError as exc:
        # SIG errors look like {"error": {"code": "...", "message": "..."}}; show the stable code.
        try:
            err = json.loads(exc.body)["error"]
            sys.exit(f"SIG API error {exc.status} {err['code']}: {err['message']}")
        except (ValueError, KeyError, TypeError):
            sys.exit(str(exc))


def _main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--tournament", default=SIG_TOURNAMENT, metavar="SLUG",
                   help="tournament slug (default: SIG_TOURNAMENT from .env)")
    p.add_argument("--status", default="open", choices=["open", "closed", "settled", "any"])
    p.add_argument("--whoami", action="store_true", help="verify the API key and list tournaments")
    add_run_args(p)
    args = p.parse_args()
    client = SigClient()

    if args.whoami:
        whoami(client)
        return
    if not args.tournament:
        sys.exit("No tournament. Pass --tournament SLUG or set SIG_TOURNAMENT (see --whoami).")

    tournament = client.tournament(args.tournament)
    tid = tournament["id"]
    print(f"SIG tournament {tournament['name']!r} ({tournament['status']}), id {tid}, "
          f"balance {tournament.get('myBalance')} {tournament.get('currencyName')}")

    def fetch():
        markets = client.tournament_markets(args.tournament, status=args.status)
        ids = [str(ex["id"]) for m in markets for ex in m.get("exchanges", [])]
        prices = client.prices(ids, tournament_id=tid) if ids else []
        return to_quotes(markets, prices, args.tournament)

    run(fetch, args, "sig")


if __name__ == "__main__":
    main()
