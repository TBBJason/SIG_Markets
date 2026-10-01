"""Read-only client for Polymarket's public Gamma API (no key needed).

Gamma (https://gamma-api.polymarket.com) is the metadata/discovery API. Each
*event* (e.g. "Which party will win the Senate in 2026?") contains one or more
binary *markets*. Each market already carries bestBid / bestAsk /
lastTradePrice for its first outcome token, which is all Phase 1 needs, so we
don't have to hit the CLOB per token.

Quirks handled here:
- `outcomes`, `outcomePrices`, `clobTokenIds` arrive as JSON-encoded *strings*.
"""

import json

import requests

from clients.http import get_json

GAMMA = "https://gamma-api.polymarket.com"


def _decode(value):
    """Gamma returns some list fields as JSON strings; normalize to Python lists."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _clean(market: dict) -> dict:
    for key in ("outcomes", "outcomePrices", "clobTokenIds"):
        market[key] = _decode(market.get(key))
    return market


class PolymarketClient:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})

    def event_markets(self, slug: str) -> list[dict]:
        """All markets in one event, tagged with the event slug."""
        events = get_json(self.session, f"{GAMMA}/events", {"slug": slug})
        out = []
        for event in events:
            for m in event.get("markets", []):
                m["_event_slug"] = event["slug"]
                out.append(_clean(m))
        return out

    def search_markets(self, query: str, max_events: int = 10) -> list[dict]:
        resp = get_json(self.session, f"{GAMMA}/public-search",
                        {"q": query, "limit_per_type": max_events, "events_status": "active"})
        out = []
        for event in resp.get("events") or []:
            for m in event.get("markets", []):
                m["_event_slug"] = event["slug"]
                out.append(_clean(m))
        return out

    def top_markets(self, n: int = 50) -> list[dict]:
        """Most-traded open markets in the last 24h."""
        out, offset = [], 0
        while len(out) < n:
            page = get_json(self.session, f"{GAMMA}/markets", {
                "active": "true", "closed": "false", "order": "volume24hr",
                "ascending": "false", "limit": min(100, n - len(out)), "offset": offset,
            })
            if not page:
                break
            out.extend(_clean(m) for m in page)
            offset += len(page)
        return out
