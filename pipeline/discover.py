"""Find candidate Polymarket contracts to map — the machine proposes, you decide.

    python -m pipeline.discover "Arizona Senate"
    python -m pipeline.discover "Georgia Governor" --show-rules

It prints every market in matching events, and flags the traps we have hit:
closed (a past cycle), placeholder (inactive/unpriced), and whether it is
already mapped. It never writes anything.

Most races are mapped automatically by `python -m pipeline.catalog`. Use this
tool for the leftovers in seeds/catalog/polymarket_review.csv: to adopt one,
add rows to seeds/questions/manual.csv and seeds/mappings/polymarket.manual.csv
by hand, then run `python -m pipeline.seed`.
"""

from __future__ import annotations

import argparse
import json

from pipeline.seed import load_mappings
from pipeline.sources import polymarket


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="Search Polymarket for mappable markets.")
    parser.add_argument("query", help='e.g. "Arizona Senate"')
    parser.add_argument("--include-closed", action="store_true", help="also show resolved events")
    parser.add_argument("--show-rules", action="store_true", help="print each market's resolution rules")
    args = parser.parse_args(argv)

    mapped = {m["external_id"] for m in load_mappings().get("polymarket", [])}

    for event in polymarket.search_events(args.query):
        if event.get("closed") and not args.include_closed:
            continue
        status = "CLOSED" if event.get("closed") else "open"
        print(f"\nEVENT {event['id']}  [{status}]  {event.get('title')}  (slug: {event.get('slug')})")
        for m in event.get("markets", []):
            if polymarket.is_placeholder(m):
                flag = "placeholder"
            elif str(m["id"]) in mapped:
                flag = "MAPPED"
            else:
                flag = "candidate"
            prices = json.loads(m["outcomePrices"]) if m.get("outcomePrices") else None
            print(
                f"  {m['id']:>8}  {flag:11}  bid={m.get('bestBid')} ask={m.get('bestAsk')} "
                f"prices={prices}  | {m.get('question')}"
            )
            if args.show_rules and flag != "placeholder":
                print("            RULES: " + (m.get("description") or "").replace("\n", " ")[:600])


if __name__ == "__main__":
    main()
