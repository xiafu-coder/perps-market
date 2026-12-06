"""CoinGecko reader for realized volatility/drift and fresh spot prices.

Works without a key on api.coingecko.com (throttled to 1 rps); when
CG_API_KEY is available (loaded from .secrets/cg.env by the CLI, never
printed) requests go to pro-api.coingecko.com with the x-cg-pro-api-key
header. 429/5xx are retried with backoff and never silently turned into
"no data" — errors propagate to the caller, which marks the market
INCOMPLETE instead of inventing a fair value.
"""

from __future__ import annotations

import math
import os
import time
from dataclasses import dataclass, field
from typing import Any, Optional

import requests

PUBLIC_BASE = "https://api.coingecko.com/api/v3"
PRO_BASE = "https://pro-api.coingecko.com/api/v3"
RETRYABLE_STATUSES = {429, 500, 502, 503, 504}

# Polymarket series coin names -> CoinGecko ids (majors only; anything else
# is reported as "no coin map" rather than guessed).
COIN_MAP = {
    "bitcoin": "bitcoin",
    "ethereum": "ethereum",
    "solana": "solana",
    "dogecoin": "dogecoin",
    "xrp": "ripple",
    "hyperliquid": "hyperliquid",
    "cardano": "cardano",
    "avalanche": "avalanche-2",
    "chainlink": "chainlink",
    "litecoin": "litecoin",
}


@dataclass
class CallRecord:
    path: str
    status: int
    elapsed_ms: int
    fetched_at: str
    note: str = ""
    # Audit fix: as_line() referenced self.base_url, but the field did not
    # exist — the report appendix raised AttributeError exactly when a real
    # CoinGecko call had succeeded (the better the fetches worked, the more
    # certain the report was to crash).
    base_url: str = ""

    def as_line(self) -> str:
        tail = f" — {self.note}" if self.note else ""
        return (
            f"`GET {self.base_url}{self.path}` → HTTP {self.status} "
            f"({self.elapsed_ms} ms, {self.fetched_at}){tail}"
        )


@dataclass
class CoinGeckoClient:
    api_key: str = ""
    base_url: str = PUBLIC_BASE
    timeout: int = 30
    min_interval: float = 2.5
    log: list = field(default_factory=list, repr=False)
    _last_call: float = 0.0

    @classmethod
    def from_env(cls, env_path: str = ".secrets/cg.env") -> "CoinGeckoClient":
        """Load CG_API_KEY from env var or .secrets/cg.env (never printed)."""
        key = os.environ.get("CG_API_KEY", "")
        if not key:
            try:
                with open(env_path, "r", encoding="utf-8") as fh:
                    for line in fh:
                        if line.startswith("CG_API_KEY="):
                            key = line.split("=", 1)[1].strip()
                            break
            except OSError:
                key = ""
        return cls(api_key=key, base_url=PRO_BASE if key else PUBLIC_BASE)

    def get(self, path: str, params: Optional[dict] = None, note: str = "", retries: int = 3) -> Any:
        headers = {"accept": "application/json"}
        if self.api_key:
            headers["x-cg-pro-api-key"] = self.api_key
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
                    base_url=self.base_url,
                )
            )
            if resp.status_code in RETRYABLE_STATUSES and attempt < retries:
                attempt += 1
                # backoff capped at 4 s: with retries=2 the worst-case sleep per
                # call is ~6 s instead of the previous 2+4+8 chain, so a 429
                # storm on many coins cannot blow the cron timeout alone
                time.sleep(min(2 ** attempt, 4.0))
                continue
            break
        resp.raise_for_status()
        return resp.json()

    # ---- analytics inputs ---------------------------------------------------

    def spot(self, coin_id: str) -> Optional[float]:
        data = self.get(
            "/simple/price",
            params={"ids": coin_id, "vs_currencies": "usd"},
            note=f"spot {coin_id}",
        )
        return (data.get(coin_id) or {}).get("usd")

    def five_min_series(self, coin_id: str, days: int = 1) -> Optional[list]:
        """[[ts_ms, price], ...] at ~5-min granularity for days=1."""
        data = self.get(
            f"/coins/{coin_id}/market_chart",
            params={"vs_currency": "usd", "days": days},
            note=f"market_chart {coin_id} days={days}",
        )
        return data.get("prices") or []

    def last_series_price(self, series: list) -> Optional[float]:
        """Most recent price in a market_chart series (spot fallback)."""
        try:
            return float(series[-1][1])
        except (IndexError, TypeError, ValueError):
            return None


def price_at_or_before(series: list, ts_seconds: float) -> Optional[float]:
    """Last price in a [[ts_ms, px], ...] series at or before ts_seconds."""
    best = None
    for ts_ms, px in series:
        try:
            if float(ts_ms) / 1000.0 <= ts_seconds:
                best = float(px)
        except (TypeError, ValueError):
            continue
    return best


def five_min_stats(series: list) -> Optional[dict]:
    """Mean/std of 5-min log returns from a price series (vol + drift)."""
    rets = []
    prev = None
    for _, px in series:
        try:
            px = float(px)
        except (TypeError, ValueError):
            continue
        if px <= 0:
            continue
        if prev is not None and prev > 0:
            rets.append(math.log(px / prev))
        prev = px
    n = len(rets)
    if n < 10:
        return None
    mean = sum(rets) / n
    var = sum((r - mean) ** 2 for r in rets) / (n - 1)
    return {"mean_ret": mean, "std_ret": math.sqrt(max(var, 0.0)), "n": n}


def coin_id_for_name(name: str) -> Optional[str]:
    return COIN_MAP.get(name.strip().lower())


# ---- on-disk cache for vol/drift stats ------------------------------------
# CoinGecko rate limits from datacenter IPs are tight, so 5-min series and
# their σ/drift are cached per coin for CACHE_TTL seconds. A cached series is
# only reused when it actually covers the window open time; otherwise the
# coin is refetched (so px_window_open is never approximated silently).
CACHE_TTL = 1800.0


def load_cache(path: str) -> dict:
    try:
        import json

        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_cache(path: str, cache: dict) -> None:
    try:
        import json

        with open(path, "w", encoding="utf-8") as fh:
            json.dump(cache, fh)
    except OSError:
        pass


def cache_usable(entry: Optional[dict], window_start_ts: float) -> bool:
    if not entry or "stats" not in entry or entry.get("stats") is None:
        return False
    if time.time() - float(entry.get("ts", 0)) > CACHE_TTL:
        return False
    raw = entry.get("raw") or []
    if not raw:
        return False
    try:
        last_ts = float(raw[-1][0]) / 1000.0
    except (IndexError, TypeError, ValueError):
        return False
    return last_ts >= window_start_ts
