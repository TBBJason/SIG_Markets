"""Polymarket source: fetch (dumb I/O) + normalize (pure transformation).

The split matters:
- fetch_* functions only talk HTTP and return the raw JSON untouched.
- normalize() only transforms a raw dict into our canonical Quote shape.
If Polymarket changes its API, the damage is contained to this one file.

API used: the Gamma API (public, no key, no auth). It is Polymarket's
indexed *metadata* layer; it carries bestBid/bestAsk/lastTradePrice copied
from the CLOB (the actual order-book engine). For sub-second accuracy you'd
read the CLOB directly — for hourly research snapshots, Gamma is plenty.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Dict, List, Optional

import requests

from pipeline.pricing import complement, displayed_price, flip_side, to_decimal

GAMMA_URL = "https://gamma-api.polymarket.com"
TIMEOUT_SECONDS = 20
BATCH_SIZE = 50  # keep query strings a sane length


@dataclass
class Quote:
    """One normalized observation, oriented to OUR question's YES side."""

    raw_yes: Optional[Decimal]
    raw_no: Optional[Decimal]
    implied_prob: Optional[Decimal]
    best_bid: Optional[Decimal]
    best_ask: Optional[Decimal]
    last_trade: Optional[Decimal]
    volume: Optional[Decimal]
    liquidity: Optional[Decimal]
    extra: Dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# fetch: dumb I/O
# ---------------------------------------------------------------------------

def fetch_markets(market_ids: List[str]) -> Dict[str, dict]:
    """Fetch many markets by Gamma id. Returns {market_id: raw_market_dict}.

    One batched request per BATCH_SIZE ids (GET /markets?id=1&id=2...) instead
    of one request per market — fewer round trips, kinder to rate limits.
    """
    results: Dict[str, dict] = {}
    for start in range(0, len(market_ids), BATCH_SIZE):
        chunk = market_ids[start : start + BATCH_SIZE]
        resp = requests.get(
            f"{GAMMA_URL}/markets",
            params=[("id", mid) for mid in chunk],
            timeout=TIMEOUT_SECONDS,
        )
        resp.raise_for_status()  # fail loudly on 4xx/5xx; never store an error page
        for market in resp.json():
            results[str(market["id"])] = market
    return results


def search_events(query: str, limit: int = 10) -> List[dict]:
    """Full-text search over events (used by the discover tool)."""
    resp = requests.get(
        f"{GAMMA_URL}/public-search",
        params={"q": query, "limit_per_type": limit},
        timeout=TIMEOUT_SECONDS,
    )
    resp.raise_for_status()
    return resp.json().get("events", [])


# ---------------------------------------------------------------------------
# normalize: pure transformation
# ---------------------------------------------------------------------------

def _parse_json_list(value) -> Optional[list]:
    """Gamma returns some arrays as JSON-encoded *strings*: '["Yes", "No"]'."""
    if value is None:
        return None
    return json.loads(value) if isinstance(value, str) else value


def is_placeholder(raw: dict) -> bool:
    """Polymarket pre-creates dummy outcomes ('Person A', 'Party B') with no
    prices and a 0/1 book. They must never be mapped or ingested."""
    return not raw.get("outcomePrices")


def normalize(raw: dict, yes_means_yes: bool = True) -> Quote:
    """Turn one raw Gamma market into a Quote for our canonical question.

    Steps:
      1. Locate the YES outcome by NAME, never by assuming index 0.
      2. Read the YES token's book (bestBid/bestAsk/lastTradePrice all refer
         to the first outcome token, which we assert is 'Yes').
      3. Choose implied_prob via Polymarket's display rule.
      4. If the mapping says the source's YES is our NO, flip everything.
    """
    if is_placeholder(raw):
        raise ValueError(f"market {raw.get('id')} is a placeholder with no prices")

    outcomes = _parse_json_list(raw.get("outcomes"))
    prices = _parse_json_list(raw.get("outcomePrices"))
    if outcomes is None or [o.lower() for o in outcomes] != ["yes", "no"]:
        # Refuse to guess. A non-Yes/No market means the mapping is wrong.
        raise ValueError(f"market {raw.get('id')} has unexpected outcomes {outcomes}")

    yes_idx = [o.lower() for o in outcomes].index("yes")
    no_idx = 1 - yes_idx
    raw_yes = to_decimal(prices[yes_idx])
    raw_no = to_decimal(prices[no_idx])

    bid = to_decimal(raw.get("bestBid"))
    ask = to_decimal(raw.get("bestAsk"))
    last = to_decimal(raw.get("lastTradePrice"))

    prob, rule = displayed_price(bid, ask, last, fallback=raw_yes)

    if not yes_means_yes:
        raw_yes, raw_no = raw_no, raw_yes
        bid, ask = flip_side(bid, ask)
        last = complement(last)
        prob = complement(prob)
        rule += "+flipped"

    extra = {
        "price_rule": rule,
        "source_updated_at": raw.get("updatedAt"),  # when THEY last changed it
        "closed": raw.get("closed"),
        "accepting_orders": raw.get("acceptingOrders"),
        "condition_id": raw.get("conditionId"),
        "slug": raw.get("slug"),
    }

    return Quote(
        raw_yes=raw_yes,
        raw_no=raw_no,
        implied_prob=prob,
        best_bid=bid,
        best_ask=ask,
        last_trade=last,
        volume=to_decimal(raw.get("volume")),
        liquidity=to_decimal(raw.get("liquidity")),
        extra=extra,
    )
