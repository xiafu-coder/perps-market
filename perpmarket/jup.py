"""Jupiter Prediction API reader (read-only GET client).

Base: https://api.jup.ag/prediction/v1 — 0.5 rps without a key (throttled
here to one call per 2.0 s); an optional key is honored via the JUP_API_KEY
env var (sent as x-api-key). Prices are micro-USD: buyYesPriceUsd 850000
means $0.85. Every call is logged so each number in a report can be traced
to the exact request that produced it.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any, Optional

import requests

BASE_URL = os.environ.get(
    "JUP_BASE_URL", "https://api.jup.ag/prediction/v1"
)
RETRYABLE_STATUSES = {429, 500, 502, 503, 504}

MICRO = 1_000_000  # micro-USD -> USD


@dataclass
class CallRecord:
    path: str
    status: int
    elapsed_ms: int
    fetched_at: str
    note: str = ""

    def as_line(self) -> str:
        tail = f" — {self.note}" if self.note else ""
        return (
            f"`GET {BASE_URL}{self.path}` → HTTP {self.status} "
            f"({self.elapsed_ms} ms, {self.fetched_at}){tail}"
        )


@dataclass
class JupClient:
    api_key: str = ""
    base_url: str = BASE_URL
    timeout: int = 30
    min_interval: float = 2.0  # 0.5 rps throttle without a key
    log: list = field(default_factory=list, repr=False)
    _last_call: float = 0.0

    @classmethod
    def from_env(cls) -> "JupClient":
        return cls(api_key=os.environ.get("JUP_API_KEY", ""))

    def get(self, path: str, params: Optional[dict] = None, note: str = "", retries: int = 2) -> Any:
        headers = {"accept": "application/json"}
        if self.api_key:
            headers["x-api-key"] = self.api_key
        attempt = 0
        while True:
            wait = self.min_interval - (time.monotonic() - self._last_call)
            if wait > 0:
                time.sleep(wait)
            t0 = time.monotonic()
            resp = requests.get(
                f"{self.base_url}{path}", params=params or {}, headers=headers,
                timeout=self.timeout,
            )
            self._last_call = time.monotonic()
            elapsed = int((time.monotonic() - t0) * 1000)
            full_note = note if not attempt else f"{note} (retry-{attempt})"
            self.log.append(
                CallRecord(
                    path=path, status=resp.status_code, elapsed_ms=elapsed,
                    fetched_at=time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
                    note=full_note,
                )
            )
            if resp.status_code in RETRYABLE_STATUSES and attempt < retries:
                attempt += 1
                time.sleep(2 ** attempt)
                continue
            break
        resp.raise_for_status()
        return resp.json()

    # ---- endpoints used by the screener -----------------------------------

    def live_crypto_events(self, include_markets: bool = True) -> list:
        data = self.get(
            "/events",
            params={
                "filter": "live",
                "category": "crypto",
                "includeMarkets": "true" if include_markets else "false",
            },
            note="live crypto events",
        )
        return data.get("data", []) or []

    def orderbook(self, market_id: str) -> Optional[dict]:
        """{"yes": [[price_cents, shares], ...], "no": [[price_cents, shares], ...]}"""
        try:
            return self.get(f"/orderbook/{market_id}", note="orderbook depth")
        except requests.HTTPError:
            return None

    def forecast(self, market_id: str) -> Optional[list]:
        """Provider forecast history: [{"numerical_forecast": 50, ...}]"""
        try:
            data = self.get(
                "/forecast", params={"marketId": market_id}, note="provider forecast"
            )
            return data.get("forecast_history") or []
        except requests.HTTPError:
            return None

    def search_events(self, query: str) -> list:
        data = self.get(
            "/events/search", params={"query": query}, note=f"search: {query}"
        )
        return data.get("data", []) or []


def yes_price_usd(market: dict) -> Optional[float]:
    """buyYesPriceUsd in micro-USD -> dollars (None when missing/zero-book)."""
    px = ((market.get("pricing") or {}).get("buyYesPriceUsd")) or 0
    try:
        px = float(px)
    except (TypeError, ValueError):
        return None
    if px <= 0:
        return None
    return px / MICRO


def orderbook_summary(book: Optional[dict]) -> Optional[dict]:
    """Best yes bid / implied yes ask (100 - best no bid) in cents + mid."""
    if not book:
        return None

    def best(side):
        levels = book.get(side) or []
        prices = [float(p) for p, _ in levels if p is not None]
        return max(prices) if prices else None

    yes_bid = best("yes")
    no_bid = best("no")
    if yes_bid is None:
        return None
    ask = 100.0 - no_bid if no_bid is not None else None
    mid = (yes_bid + ask) / 2 if ask is not None else None
    return {"yes_bid_cents": yes_bid, "implied_yes_ask_cents": ask, "mid_cents": mid}
