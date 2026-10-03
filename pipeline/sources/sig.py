"""SIG (Super Market) source: fetch (dumb I/O) + normalize (pure transformation).

Docs: https://sig.thesuper.market/api/v1/docs   (spec: .../api/v1/openapi.json)

The shape, from the docs:
- A MARKET holds one or more EXCHANGES. An exchange is the tradable contract;
  every price, order and position refers to an exchange id (our external_id).
  Binary market = 1 exchange; multi-outcome market = 1 exchange per outcome,
  each priced as "this outcome happens".
- Prices are YES prices in [0, 1].
- The competition is a TOURNAMENT with its own isolated order books. Resolve
  the slug to its UUID once and pass it as tournamentId on every price read;
  tournament prices never fall back to the public price, and latestPrice is
  null until someone trades in the tournament.
- Auth: `Authorization: Bearer <key>`; reads need the `read` scope.
- Errors: {"error": {"code", "message"}}. 429 and 503 are safe to retry.

Requests per snapshot: 1 + ceil(markets/100) + ceil(exchanges/100).
"""

from __future__ import annotations

import random
import time
from decimal import Decimal
from typing import Dict, List, Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from config import SIG_API_BASE, require_sig_api_key
from pipeline.pricing import to_decimal
from pipeline.quote import Quote, build_quote

TIMEOUT_SECONDS = 30
PRICES_BATCH = 100   # /exchanges/prices takes at most 100 ids
PAGE_SIZE = 100      # /tournaments/{slug}/markets max page size


class SigError(RuntimeError):
    """A SIG API error with its stable `code` (branch on code, not message)."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"SIG API {status} {code}: {message}")
        self.status, self.code = status, code


def _session() -> requests.Session:
    s = requests.Session()
    retry = Retry(total=4, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504),
                  allowed_methods=("GET",), respect_retry_after_header=True)
    s.mount("https://", HTTPAdapter(max_retries=retry))
    s.mount("http://", HTTPAdapter(max_retries=retry))
    return s


class SigClient:
    def __init__(self, api_key: Optional[str] = None, base_url: str = SIG_API_BASE):
        self.base = base_url.rstrip("/")
        self.http = _session()
        self.http.headers.update({
            "Authorization": f"Bearer {api_key or require_sig_api_key()}",
            "Accept": "application/json",
        })

    def _get(self, path: str, **params):
        params = {k: v for k, v in params.items() if v is not None}
        resp = self.http.get(f"{self.base}{path}", params=params, timeout=TIMEOUT_SECONDS)
        if resp.status_code >= 400:
            try:
                err = resp.json()["error"]
                raise SigError(resp.status_code, err.get("code", "?"), err.get("message", ""))
            except (ValueError, KeyError, TypeError):
                resp.raise_for_status()
        return resp.json()

    # --- discovery ------------------------------------------------------------
    def account(self) -> dict:
        return self._get("/account")

    def my_tournaments(self) -> List[dict]:
        return self._get("/tournaments", limit=100)["data"]

    def tournament(self, slug: str) -> dict:
        return self._get(f"/tournaments/{slug}")

    def tournament_markets(self, slug: str, status: str = "open") -> List[dict]:
        """Every market in the tournament (cursor-paginated)."""
        out, cursor = [], None
        while True:
            page = self._get(f"/tournaments/{slug}/markets", status=status, limit=PAGE_SIZE, cursor=cursor)
            out.extend(page["data"])
            pag = page.get("pagination") or {}
            cursor = pag.get("nextCursor")
            if not pag.get("hasMore") or not cursor:
                return out

    # --- writes (need a key with the `trade` scope) -------------------------
    def _send(self, method: str, path: str, body: Optional[dict] = None, retries: int = 4):
        """POST/DELETE with bounded retry. Only ever called with an
        idempotencyKey (or an idempotent DELETE), which is what makes a retry
        of the identical payload safe per the API docs:
          429 RATE_LIMITED, 503 TX_CONFLICT/SERVICE_UNAVAILABLE -> back off
          502 ORDER_STATUS_UNKNOWN -> the engine MAY have accepted it; retrying
              the same key replays the stored result instead of double-placing
          409 REQUEST_IN_FLIGHT -> the same key is still executing; wait
        """
        delay = 0.5
        for attempt in range(retries + 1):
            resp = self.http.request(method, f"{self.base}{path}", json=body, timeout=TIMEOUT_SECONDS)
            if resp.status_code < 400:
                return resp.json()
            try:
                err = resp.json()["error"]
                code, msg = err.get("code", "?"), err.get("message", "")
            except (ValueError, KeyError, TypeError):
                code, msg = "?", resp.text[:200]
            retryable = code in ("RATE_LIMITED", "TX_CONFLICT", "SERVICE_UNAVAILABLE",
                                 "ORDER_STATUS_UNKNOWN", "REQUEST_IN_FLIGHT")
            if not retryable or attempt == retries:
                raise SigError(resp.status_code, code, msg)
            time.sleep(delay + random.uniform(0, delay / 2))
            delay = min(delay * 2, 8)

    def place_order(self, *, idempotency_key: str, exchange_id: str, side: str, action: str,
                    quantity: int, price: float, tournament_id: str) -> dict:
        """One limit order. `price` is SIDE-RELATIVE: for side='no' it is the
        cost per NO share, not a YES price. Must be on the 0.005 tick."""
        return self._send("POST", "/orders", {
            "idempotencyKey": idempotency_key, "exchangeId": str(exchange_id),
            "side": side, "action": action, "quantity": int(quantity),
            "price": float(price), "tournamentId": tournament_id,
        })

    def list_orders(self, tournament_id: str, status: str = "open",
                    exchange_id: Optional[str] = None) -> List[dict]:
        out, cursor = [], None
        while True:
            page = self._get("/orders", status=status, tournamentId=tournament_id,
                             exchangeId=exchange_id, limit=100, cursor=cursor)
            out.extend(page["data"])
            pag = page.get("pagination") or {}
            cursor = pag.get("nextCursor")
            if not pag.get("hasMore") or not cursor:
                return out

    def cancel_order(self, order_id) -> dict:
        return self._send("DELETE", f"/orders/{order_id}")

    def cancel_all(self, tournament_id: str, exchange_id: Optional[str] = None) -> dict:
        body = {"tournamentId": tournament_id}
        if exchange_id:
            body["exchangeId"] = str(exchange_id)
        return self._send("POST", "/orders/cancel-all", body)

    def positions(self, slug: str) -> dict:
        """{"positions": [...], "summary": {...}}; quantity > 0 = YES shares, < 0 = NO."""
        return self._get(f"/tournaments/{slug}/portfolio/positions")

    def orderbook(self, exchange_id: str, tournament_id: str, depth: int = 20) -> dict:
        """{"bids": [{price, quantity}], "asks": [...]}; YES prices, bids desc, asks asc."""
        return self._get(f"/exchanges/{exchange_id}/orderbook", tournamentId=tournament_id, depth=depth)

    # --- prices ---------------------------------------------------------------
    def prices(self, exchange_ids: List[str], tournament_id: str) -> Dict[str, dict]:
        """{exchange_id: {bestBid, bestAsk, latestPrice, ...}} from the tournament book."""
        out: Dict[str, dict] = {}
        for i in range(0, len(exchange_ids), PRICES_BATCH):
            chunk = exchange_ids[i:i + PRICES_BATCH]
            resp = self._get("/exchanges/prices", ids=",".join(chunk), tournamentId=tournament_id)
            for p in resp["data"]:
                out[str(p["exchangeId"])] = p
        return out


# ---------------------------------------------------------------------------
# normalize: pure transformation
# ---------------------------------------------------------------------------

def contracts(markets: List[dict], tournament_slug: str) -> List[dict]:
    """Flatten markets -> one contract row per exchange (for source_contracts)."""
    rows = []
    for m in markets:
        for ex in m.get("exchanges", []):
            rows.append({
                "external_id": str(ex["id"]),
                "market_id": str(m["id"]),
                "title": m["title"],
                "option": ex.get("option"),
                "status": m.get("status"),
                "closes_at": m.get("settlementDate"),
                "extra": {
                    "tournament": tournament_slug,
                    "categories": m.get("categories"),
                    "is_composite": m.get("isComposite"),
                    "is_multi_outcome": m.get("isMultiOutcome"),
                    "initial_price": ex.get("initialPrice"),
                },
            })
    return rows


def normalize(price: dict, yes_means_yes: bool = True) -> Quote:
    """One /exchanges/prices row -> Quote (same display rule as other sources)."""
    bid: Optional[Decimal] = to_decimal(price.get("bestBid"))
    ask: Optional[Decimal] = to_decimal(price.get("bestAsk"))
    last: Optional[Decimal] = to_decimal(price.get("latestPrice"))
    return build_quote(bid, ask, last, yes_means_yes=yes_means_yes,
                       extra={"option": price.get("option")})
