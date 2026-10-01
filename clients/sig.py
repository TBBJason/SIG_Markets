"""Read-only client for the SIG / Super Market API (v1).

Docs: https://sig.thesuper.market/api/v1/docs   (spec: .../api/v1/openapi.json)

Key facts from the docs that shape this client:
- Auth: `Authorization: Bearer <key>`; ingestion only needs the `read` scope.
- A Market contains one or more Exchanges; an Exchange is the tradable contract
  and the thing every price/order refers to. Multi-outcome markets have one
  exchange per outcome; each exchange's price is that outcome's YES price.
- All prices are YES-normalized in [0, 1].
- Tournament trading is isolated: resolve the slug to its UUID once and pass it
  as `tournamentId` everywhere so prices come from the competition's own book
  (tournament prices never fall back to global prices).
- List endpoints paginate with `pagination.hasMore` + `pagination.nextCursor`.
"""

from __future__ import annotations

import requests

from clients.http import get_json
from config import SIG_API_BASE, require_sig_api_key

PRICES_BATCH = 100  # /exchanges/prices accepts at most 100 ids per call


class SigClient:
    def __init__(self, api_key: str | None = None, base_url: str = SIG_API_BASE):
        self.base = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {api_key or require_sig_api_key()}",
            "Accept": "application/json",
        })

    def _get(self, path: str, **params):
        params = {k: v for k, v in params.items() if v is not None}
        return get_json(self.session, f"{self.base}{path}", params)

    def _paginate(self, path: str, **params):
        """Yield every item across all pages of a cursor-paginated endpoint."""
        cursor = None
        while True:
            page = self._get(path, cursor=cursor, **params)
            yield from page["data"]
            pag = page.get("pagination") or {}
            cursor = pag.get("nextCursor")
            if not pag.get("hasMore") or not cursor:
                return

    # --- identity / discovery -------------------------------------------------
    def account(self) -> dict:
        return self._get("/account")

    def my_tournaments(self) -> list[dict]:
        # Offset-paginated (not cursor); one page of 100 is plenty for "mine".
        return self._get("/tournaments", limit=100)["data"]

    def tournament(self, slug: str) -> dict:
        return self._get(f"/tournaments/{slug}")

    # --- markets & prices -----------------------------------------------------
    def tournament_markets(self, slug: str, status: str = "open"):
        return list(self._paginate(f"/tournaments/{slug}/markets", status=status, limit=100))

    def prices(self, exchange_ids: list[str], tournament_id: str | None = None) -> list[dict]:
        """Bulk best bid / best ask / last price, chunked to the 100-id limit."""
        out = []
        for i in range(0, len(exchange_ids), PRICES_BATCH):
            chunk = exchange_ids[i:i + PRICES_BATCH]
            resp = self._get("/exchanges/prices", ids=",".join(chunk), tournamentId=tournament_id)
            out.extend(resp["data"])
        return out

    def orderbook(self, exchange_id: str, tournament_id: str | None = None, depth: int = 20) -> dict:
        return self._get(f"/exchanges/{exchange_id}/orderbook", tournamentId=tournament_id, depth=depth)
