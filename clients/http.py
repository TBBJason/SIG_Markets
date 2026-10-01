"""Shared HTTP helper: a requests.Session with polite retry/backoff.

Both APIs rate-limit. SIG documents that 429 (RATE_LIMITED) and 503
(TX_CONFLICT / SERVICE_UNAVAILABLE) are safe to retry with exponential backoff,
so we do exactly that for GETs and give up loudly after a few tries.
"""

import random
import time

import requests

RETRY_STATUSES = {429, 500, 502, 503, 504}


class ApiError(RuntimeError):
    def __init__(self, status: int, url: str, body: str):
        super().__init__(f"HTTP {status} from {url}: {body[:500]}")
        self.status = status
        self.body = body


def get_json(session: requests.Session, url: str, params=None, *, retries: int = 5, timeout: float = 20):
    """GET url and return parsed JSON, retrying transient failures with backoff."""
    delay = 0.5
    for attempt in range(retries + 1):
        try:
            resp = session.get(url, params=params, timeout=timeout)
        except (requests.ConnectionError, requests.Timeout):
            if attempt == retries:
                raise
        else:
            if resp.status_code < 400:
                return resp.json()
            if resp.status_code not in RETRY_STATUSES or attempt == retries:
                raise ApiError(resp.status_code, resp.url, resp.text)
            # Honour Retry-After if the server sends one.
            retry_after = resp.headers.get("Retry-After")
            if retry_after and retry_after.isdigit():
                delay = max(delay, float(retry_after))
        time.sleep(delay + random.uniform(0, delay / 2))  # jitter
        delay = min(delay * 2, 30)
