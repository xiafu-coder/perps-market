"""Jupiter Prediction API reader (read-only GET client).

Base: https://api.jup.ag/prediction/v1 — 0.5 rps without a key (throttled
here to one call per 2.0 s); an optional key is honored via the JUP_API_KEY
env var (sent as x-api-key). Prices are micro-USD: buyYesPriceUsd 850000
means $0.85. Every call is logged so each number in a report can be traced
to the exact request that produced it.

Verified against the live API on 2026-12-07 (see reports/ and CHANGELOG):
- GET /events?filter=live&category=crypto&includeMarkets=true is the only
  filter combination the Up/Down screener relies on; other filter values
  return 400.
- GET /events?category=crypto&tag=hit-price returns the strike-ladder
  (hit-price) series — the daily event is NOT returned by filter=live
  (verified live 2026-12-07), so the GBM screener fetches it by tag.
- GET /markets/{marketId} returns a market even after it closed, including
  `status` ("open"/"closed") and `result` ("yes"/"no"/null) — this is the
  resolution source for the outcome evaluation (eval.py). `result` stays
  null until the provider settles; only "yes"/"no" counts as resolved.
- GET /orderbook/{marketId} returns {"yes": [[price_cents, shares], ...],
  "no": [...], "yes_dollars": [[price_str, shares], ...], "no_dollars":
  [...]} with 1-cent price levels sorted ascending. Best bid = highest
  price, not the first row.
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

# YES-side price bands (in cents) used for depth reporting. The orderbook
# endpoint exposes per-price-level share sizes, so depth within explicit
# bands is computable from the documented structure. NO-side levels live in
# their own (NO) price space and are banded by their own price.
PRICE_BANDS = ((0, 10), (10, 25), (25, 50), (50, 75), (75, 100))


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

    def strike_events(self) -> list:
        """Strike-style (hit-price) crypto events with threshold ladders.

        Verified live 2026-12-07: the daily/weekly/monthly/yearly
        'What price will X hit ...' series is NOT returned by filter=live
        (the daily event is not flagged live), so the screener fetches it
        by tag instead. Markets carry threshold titles like '↑ 48,000' /
        '↓ 43,000' (parsed by screen.parse_threshold_title).
        """
        data = self.get(
            "/events",
            params={"category": "crypto", "tag": "hit-price"},
            note="hit-price (strike ladder) events",
        )
        return data.get("data", []) or []

    def market(self, market_id: str) -> Optional[dict]:
        """One market by id — also works for closed markets, where `result`
        ("yes"/"no"/null) carries the settled outcome. None on HTTP error."""
        try:
            return self.get(f"/markets/{market_id}", note="market detail/resolution")
        except requests.HTTPError:
            return None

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
    """buyYesPriceUsd in micro-USD -> dollars (None when missing/zero-book).

    Semantics note (verified 2026-12-07): this is Jupiter's quoted price to
    BUY the YES outcome — a quote, not an orderbook mid. The screener labels
    every use of it as the reference quote; the orderbook bid/ask/mid are
    reported separately and never merged into this number.
    """
    px = ((market.get("pricing") or {}).get("buyYesPriceUsd")) or 0
    try:
        px = float(px)
    except (TypeError, ValueError):
        return None
    if px <= 0:
        return None
    return px / MICRO


def _clean_levels(levels) -> list:
    """[(price_cents, shares)] with non-numeric/junk entries dropped."""
    out = []
    if not isinstance(levels, list):
        return out
    for lv in levels:
        if not isinstance(lv, (list, tuple)) or len(lv) < 2:
            continue
        try:
            p, s = float(lv[0]), float(lv[1])
        except (TypeError, ValueError):
            continue
        if p < 0 or p > 100 or s < 0:
            continue
        out.append((p, s))
    return out


def depth_by_band(levels, bands=PRICE_BANDS) -> dict:
    """Share-size sum per explicit price band (cents). Empty band -> 0.0."""
    out = {f"{lo}-{hi}c": 0.0 for lo, hi in bands}
    for p, s in _clean_levels(levels):
        for lo, hi in bands:
            if lo <= p < hi:
                out[f"{lo}-{hi}c"] += s
                break
    return out


def orderbook_summary(book) -> Optional[dict]:
    """Best YES bid / implied YES ask / mid / spread in cents + depth bands.

    One-sided and malformed books are reported honestly: each side without
    clean levels yields None for every value that depends on it, and
    `one_sided` is True. An implied YES ask (100 − best NO bid) and the
    quoted buyYesPriceUsd are different mechanisms — they are never merged
    here. A negative spread means the book is crossed; the raw value is
    reported as-is, not silently fixed.
    """
    if not isinstance(book, dict):
        return None
    yes = _clean_levels(book.get("yes"))
    no = _clean_levels(book.get("no"))
    if not yes and not no:
        return None
    yes_bid = max((p for p, _ in yes), default=None)
    no_bid = max((p for p, _ in no), default=None)
    ask = 100.0 - no_bid if no_bid is not None else None
    mid = (yes_bid + ask) / 2 if (yes_bid is not None and ask is not None) else None
    spread = (ask - yes_bid) if (yes_bid is not None and ask is not None) else None
    return {
        "yes_bid_cents": yes_bid,
        "implied_yes_ask_cents": ask,
        "mid_cents": mid,
        "spread_cents": spread,
        "one_sided": not (yes and no),
        "yes_depth_by_band": depth_by_band(yes),
        "no_depth_by_band": depth_by_band(no),
        # self-describing units: the API exposes per-level sizes in shares of
        # the side's outcome token (not USD notional) — without this label a
        # reader cannot tell 140.0 in "25-50c" from dollars or lots
        "depth_unit": "level-size sums in shares of the side's outcome token; "
                      "band keys are price ranges in cents",
    }
