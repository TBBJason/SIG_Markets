"""Kalshi source: fetch (dumb I/O) + normalize (pure transformation).

API: Kalshi Trade API v2, public market-data endpoints (no key needed).
    https://api.elections.kalshi.com/trade-api/v2

Shape: an EVENT ("Wyoming Senate winner?", ticker SENATEWY-26) holds one
binary MARKET per outcome (SENATEWY-26-R, SENATEWY-26-D). Each market's YES
is "this party wins". The market ticker is our external_id.

Quirks that silently corrupt data if you miss them:
  1. An empty book is reported as yes_bid = 0 and yes_ask = 1, not null.
     Taken literally that's a 0.50 midpoint for a market nobody quotes, so
     both are turned into "no quote" (None) here.
  2. Prices are strings in dollars ("0.6200"), volume is "volume_fp".
  3. GET /markets?tickers=... accepts ~250 tickers before the URL gets too
     long (HTTP 414). We send 100 per request.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Dict, Iterator, List, Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from pipeline.pricing import to_decimal
from pipeline.quote import Quote, build_quote

KALSHI_URL = "https://api.elections.kalshi.com/trade-api/v2"
TIMEOUT_SECONDS = 30
BATCH_SIZE = 100
PAGE_SIZE = 200          # max events per /events page

ZERO, ONE = Decimal("0"), Decimal("1")


def _session() -> requests.Session:
    s = requests.Session()
    retry = Retry(total=4, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504),
                  allowed_methods=("GET",))
    s.mount("https://", HTTPAdapter(max_retries=retry))
    return s


_http = _session()


def _get(path: str, params) -> dict:
    resp = _http.get(f"{KALSHI_URL}{path}", params=params, timeout=TIMEOUT_SECONDS)
    resp.raise_for_status()
    return resp.json()


# ---------------------------------------------------------------------------
# fetch: dumb I/O
# ---------------------------------------------------------------------------

def fetch_markets(tickers: List[str]) -> Dict[str, dict]:
    """{ticker: raw_market} for every ticker Kalshi still knows about.
    Unlike Polymarket, closed/settled markets come back too (no second pass)."""
    out: Dict[str, dict] = {}
    for start in range(0, len(tickers), BATCH_SIZE):
        chunk = tickers[start:start + BATCH_SIZE]
        data = _get("/markets", {"tickers": ",".join(chunk), "limit": len(chunk)})
        for m in data.get("markets", []):
            out[m["ticker"]] = m
    return out


def iter_open_events() -> Iterator[dict]:
    """Every open event with its markets nested (~70 pages; used by the catalog)."""
    cursor = None
    while True:
        params = {"status": "open", "with_nested_markets": "true", "limit": PAGE_SIZE}
        if cursor:
            params["cursor"] = cursor
        page = _get("/events", params)
        yield from page.get("events", [])
        cursor = page.get("cursor")
        if not cursor:
            return


def fetch_election_events() -> List[dict]:
    return [e for e in iter_open_events() if e.get("category") == "Elections"]


# ---------------------------------------------------------------------------
# normalize: pure transformation
# ---------------------------------------------------------------------------

def book(raw: dict):
    """(bid, ask, last) with Kalshi's empty-book sentinels turned into None."""
    bid = to_decimal(raw.get("yes_bid_dollars"))
    ask = to_decimal(raw.get("yes_ask_dollars"))
    last = to_decimal(raw.get("last_price_dollars"))
    if bid is not None and bid <= ZERO:
        bid = None
    if ask is not None and ask >= ONE:
        ask = None
    # A last price of 0 on a market that never traded is "no trade", not 0%.
    if last is not None and last <= ZERO and to_decimal(raw.get("volume_fp") or 0) == ZERO:
        last = None
    return bid, ask, last


def normalize(raw: dict, yes_means_yes: bool = True) -> Quote:
    if raw.get("market_type") not in (None, "binary"):
        raise ValueError(f"market {raw.get('ticker')} is not binary ({raw.get('market_type')})")
    bid, ask, last = book(raw)
    return build_quote(
        bid, ask, last,
        yes_means_yes=yes_means_yes,
        volume=to_decimal(raw.get("volume_fp")),
        liquidity=to_decimal(raw.get("liquidity_dollars")),
        extra={
            "status": raw.get("status"),
            "open_interest": raw.get("open_interest_fp"),
            "result": raw.get("result") or None,
        },
    )


def is_live(raw: dict) -> bool:
    return raw.get("status") == "active"


def describe(raw: Optional[dict]) -> str:
    return "" if raw is None else f"{raw.get('ticker')} ({raw.get('yes_sub_title')})"
