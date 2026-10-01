"""Polymarket source: fetch (dumb I/O) + normalize (pure transformation).

The split matters:
- fetch_* functions only talk HTTP and return the raw JSON untouched.
- normalize() only transforms a raw dict into our canonical Quote shape.
If Polymarket changes its API, the damage is contained to this one file.

API used: the Gamma API (public, no key, no auth). It is Polymarket's
indexed *metadata* layer; it carries bestBid/bestAsk/lastTradePrice copied
from the CLOB (the actual order-book engine). For sub-second accuracy you'd
read the CLOB directly — for research snapshots, Gamma is plenty.

Two API behaviours that silently lose data if you don't know them
(both found when scaling from 11 markets to ~1,000):
  1. /markets returns at most 20 rows unless you pass `limit`, even when you
     asked for 50 ids. No error, just fewer rows.
  2. /markets hides closed markets unless you pass closed=true. After the
     election every mapped market closes, so a naive fetch returns nothing.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Dict, Iterator, List, Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from pipeline.pricing import complement, displayed_price, flip_side, to_decimal

GAMMA_URL = "https://gamma-api.polymarket.com"
TIMEOUT_SECONDS = 30
BATCH_SIZE = 100   # ids per /markets request (200 gets HTTP 422)
PAGE_SIZE = 100    # events per /events page

# Gamma tag ids (found via GET /events/{id} -> tags). `midterms` is the broad
# umbrella; the sub-tags are included because one event (California Governor)
# is tagged only with the sub-tag. Union + de-dupe by event id.
MIDTERM_TAG_IDS = (102289, 104093, 104094)  # midterms, senate-midterms, governor-midterms


def _session() -> requests.Session:
    """One HTTP session: reuses TCP connections, and retries transient
    failures (429 rate-limit, 5xx) with exponential backoff: 1s, 2s, 4s, 8s."""
    s = requests.Session()
    retry = Retry(
        total=4,
        backoff_factor=1,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET",),
    )
    s.mount("https://", HTTPAdapter(max_retries=retry))
    return s


_http = _session()


def _get(path: str, params) -> object:
    resp = _http.get(f"{GAMMA_URL}{path}", params=params, timeout=TIMEOUT_SECONDS)
    resp.raise_for_status()  # fail loudly on 4xx/5xx; never store an error page
    return resp.json()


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

    Per batch of ids: ask for open markets first, then ask again with
    closed=true for any ids that didn't come back (resolved markets).
    `limit` is always set explicitly — the default of 20 would truncate.
    Ids still missing after both passes are simply absent from the result;
    the caller reports them.
    """
    results: Dict[str, dict] = {}
    for start in range(0, len(market_ids), BATCH_SIZE):
        chunk = market_ids[start : start + BATCH_SIZE]
        for closed in ("false", "true"):
            wanted = [mid for mid in chunk if mid not in results]
            if not wanted:
                break
            params = [("id", mid) for mid in wanted]
            params += [("limit", len(wanted)), ("closed", closed)]
            for market in _get("/markets", params):
                results[str(market["id"])] = market
    return results


def iter_events(tag_id: int, closed: bool = False) -> Iterator[dict]:
    """Page through every event with a tag. Each event embeds its markets."""
    offset = 0
    while True:
        page = _get(
            "/events",
            {"tag_id": tag_id, "closed": str(closed).lower(), "limit": PAGE_SIZE, "offset": offset},
        )
        if not page:
            return
        yield from page
        offset += PAGE_SIZE


def fetch_midterm_events() -> List[dict]:
    """All open events under the midterm tags, de-duplicated by event id."""
    seen: Dict[str, dict] = {}
    for tag_id in MIDTERM_TAG_IDS:
        for event in iter_events(tag_id):
            seen.setdefault(str(event["id"]), event)
    return list(seen.values())


def search_events(query: str, limit: int = 10) -> List[dict]:
    """Full-text search over events (used by the discover tool)."""
    return _get("/public-search", {"q": query, "limit_per_type": limit}).get("events", [])


# ---------------------------------------------------------------------------
# normalize: pure transformation
# ---------------------------------------------------------------------------

def _parse_json_list(value) -> Optional[list]:
    """Gamma returns some arrays as JSON-encoded *strings*: '["Yes", "No"]'."""
    if value is None:
        return None
    return json.loads(value) if isinstance(value, str) else value


def is_placeholder(raw: dict) -> bool:
    """Polymarket pre-creates dummy outcomes ('Person A', 'Party B') that must
    never be mapped or ingested.

    Missing prices is NOT a sufficient test: some placeholders show a fake
    0.5 / 0.5 price with an empty book (e.g. GA Lt Gov 'Person A'). The
    reliable signal is active == False. Resolved real markets keep
    active == True (closed == True instead), so this doesn't drop them.
    """
    return not raw.get("outcomePrices") or raw.get("active") is False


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
        raise ValueError(f"market {raw.get('id')} is a placeholder (inactive or unpriced)")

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

    # Only things that CHANGE over time belong in a time-series row. Static
    # attributes (slug, condition id, rules text) live once, in the mapping
    # notes — repeating them on every snapshot would multiply storage for
    # zero information.
    extra = {
        "price_rule": rule,
        "source_updated_at": raw.get("updatedAt"),  # when THEY last changed it
        "closed": raw.get("closed"),
        "accepting_orders": raw.get("acceptingOrders"),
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
