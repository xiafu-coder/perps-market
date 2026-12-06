"""Screening: parse live prediction events, compute fair values, rank by edge.

Rules preserved from the D1 build notes:
- market.openTime is the CREATION time (~24h ago), never the price-window
  start; the window start is derived as closeTime − duration, where duration
  comes from the event tags ("5m" -> 300 s, "15m" -> 900 s).
- windows with remaining < the min_remaining threshold (default
  fair.MIN_REMAINING = 180 s) are skipped;
- edge = fair − market_yes (micro-USD prices from Jupiter);
- liquidity proxy = event volume24hr (Jupiter does not expose per-market
  liquidity on this endpoint); ranking uses |edge| × liquidity_proxy;
- every produced row keeps the raw inputs so the report can attribute each
  number to its endpoint.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Optional

from . import cg as cgmod
from . import fair
from . import jup as jupmod

DURATIONS = {"5m": 300, "15m": 900}


@dataclass
class Row:
    event_id: str
    title: str
    market_id: str
    outcome: str          # "Up" / "Down"
    duration_s: Optional[int]
    remaining_s: Optional[float]
    market_yes: Optional[float]     # dollars, from Jupiter buyYesPriceUsd
    fair_yes: Optional[float]       # model probability
    edge: Optional[float]           # fair - market
    liquidity_proxy: Optional[float]  # event volume24hr
    model: str = "updown"           # or "gbm" / "none"
    note: str = ""
    inputs: dict = field(default_factory=dict)  # attribution payload

    def as_snapshot(self) -> dict:
        return {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "kind": "snapshot",
            "marketId": self.market_id,
            "event": self.title,
            "outcome": self.outcome,
            "duration_s": self.duration_s,
            "remaining_s": round(self.remaining_s, 1) if self.remaining_s is not None else None,
            "market_yes": round(self.market_yes, 6) if self.market_yes is not None else None,
            "fair_yes": round(self.fair_yes, 6) if self.fair_yes is not None else None,
            "edge": round(self.edge, 6) if self.edge is not None else None,
            "volume24h": self.liquidity_proxy,
            "model": self.model,
            "note": self.note,
            "inputs": self.inputs,
        }


def parse_event(event: dict) -> Optional[dict]:
    """Normalize one Jupiter event -> {title, tags, duration, close, markets}."""
    md = event.get("metadata") or {}
    title = md.get("title") or ""
    tags = event.get("tags") or []
    duration = None
    for t in tags:
        if t in DURATIONS:
            duration = DURATIONS[t]
            break
    if duration is None:
        # fall back to the slug suffix convention btc-updown-5m-<ts>
        slug = md.get("slug") or ""
        for tag in ("15m", "5m"):
            if slug.endswith(f"-{tag}") or f"-{tag}-" in slug:
                duration = DURATIONS[tag]
                break
    markets = event.get("markets") or []
    if not markets:
        return None
    return {
        "event_id": event.get("eventId") or "",
        "title": title,
        "tags": list(tags),
        "duration_s": duration,
        "volume24h": event.get("volume24hr"),
        "markets": markets,
    }


def coin_name_from_title(title: str) -> str:
    """'Bitcoin Up or Down - December 6, ...' -> 'Bitcoin'."""
    if " Up or Down" in title:
        return title.split(" Up or Down", 1)[0].strip()
    return title.split(" - ", 1)[0].strip()


def screen(events: list, cgc: cgmod.CoinGeckoClient, limit: int = 12, cache: Optional[dict] = None,
           cg_deadline_s: float = 40.0,
           min_remaining: float = fair.MIN_REMAINING) -> tuple:
    """Compute rows for live events. Returns (rows, coin_cache, call_notes).

    min_remaining: windows closing in fewer seconds are skipped with an
    explicit note. Audit fix: the CLI accepted --min-remaining but silently
    ignored it, always using the fair.MIN_REMAINING constant.

    coin_cache: {coin_id: {"raw": [...], "stats": {...}, "ts": epoch}} —
    seeded from the optional on-disk cache and written back by the caller, so
    one CG market_chart call serves every event of the same coin across runs.

    cg_deadline_s: wall-clock budget for FRESH CoinGecko fetches inside one
    run. Once exceeded, remaining coins get an explicit "deferred" note
    (fair stays null — the screener never invents a value) and the next run
    picks them up as the disk cache warms. Keeps the cron entry inside its
    timeout even on cold cache + 429 backoff storms.
    """
    coin_cache: dict = cache if cache is not None else {}
    rows: list = []
    _t0 = time.monotonic()
    for ev in events[: limit * 2]:  # raw scan window; rows capped by limit
        parsed = parse_event(ev)
        if not parsed or parsed["duration_s"] is None:
            continue
        now = time.time()
        for m in parsed["markets"]:
            outcome = (m.get("title") or "").strip() or "?"
            if outcome not in ("Up", "Down"):
                continue
            close_ts = m.get("closeTime")
            try:
                remaining = float(close_ts) - now
            except (TypeError, ValueError):
                remaining = None
            market_yes = jupmod.yes_price_usd(m)
            row = Row(
                event_id=parsed["event_id"],
                title=parsed["title"],
                market_id=m.get("marketId") or "",
                outcome=outcome,
                duration_s=parsed["duration_s"],
                remaining_s=remaining,
                market_yes=market_yes,
                fair_yes=None,
                edge=None,
                liquidity_proxy=parsed["volume24h"],
            )
            # fair value only for Up/Down windows with enough time left
            if remaining is not None and remaining < min_remaining:
                row.note = (
                    f"skipped: window closes in <{int(min_remaining)}s (no CG signal)"
                )
            else:
                coin_name = coin_name_from_title(parsed["title"])
                coin_id = cgmod.coin_id_for_name(coin_name)
                if coin_id is None:
                    row.note = "no coin map for fair value"
                    row.model = "none"
                else:
                    window_start_hint = None
                    if remaining is not None and close_ts is not None:
                        window_start_hint = float(close_ts) - (parsed["duration_s"] or 0)
                    entry = coin_cache.get(coin_id)
                    if (
                        entry is not None
                        and window_start_hint is not None
                        and not cgmod.cache_usable(entry, window_start_hint)
                    ):
                        entry = None  # stale: cached series no longer covers window open
                    if entry is not None:
                        cache = {
                            "raw": entry["raw"],
                            "stats": entry["stats"],
                            "base": entry.get("base", "disk-cache"),
                        }
                    else:
                        if time.monotonic() - _t0 > cg_deadline_s:
                            cache = {"raw": [], "stats": None,
                                     "error": "deferred: cg budget exceeded (retry next run)",
                                     "ts": time.time()}
                        else:
                            try:
                                raw = cgc.five_min_series(coin_id)
                                stats = cgmod.five_min_stats(raw or [])
                                cache = {"raw": raw or [], "stats": stats, "ts": time.time()}
                            except Exception as exc:  # API error must stay visible
                                # degrade to the unauthenticated public base once
                                # before giving up (recorded in inputs)
                                if "429" in str(exc) or "502" in str(exc) or "503" in str(exc):
                                    try:
                                        pub = cgmod.CoinGeckoClient(api_key="", base_url=cgmod.PUBLIC_BASE)
                                        raw = pub.five_min_series(coin_id)
                                        stats = cgmod.five_min_stats(raw or [])
                                        cache = {"raw": raw or [], "stats": stats, "base": "public-fallback", "ts": time.time()}
                                    except Exception as exc2:
                                        cache = {"raw": [], "stats": None, "error": f"{exc} / public: {exc2}", "ts": time.time()}
                                else:
                                    cache = {"raw": [], "stats": None, "error": str(exc), "ts": time.time()}
                        coin_cache[coin_id] = cache
                    stats = cache.get("stats")
                    if cache.get("error"):
                        err = cache["error"]
                        # budget deferrals are a normal bounded-run outcome, not
                        # an API error — keep their note verbatim
                        row.note = err if err.startswith("deferred") else f"coingecko error: {err}"
                    elif stats is None:
                        row.note = "not enough CG history for vol/drift"
                    else:
                        window_start = float(close_ts) - parsed["duration_s"]
                        # spot: live simple/price first, series-last as fallback
                        # (documented approximation when the spot endpoint is
                        # rate-limited — inputs record which one was used)
                        spot, spot_src = None, "series-last"
                        if time.monotonic() - _t0 <= cg_deadline_s:
                            try:
                                spot = cgc.spot(coin_id)
                                spot_src = "simple/price"
                            except Exception as exc:
                                row.note = f"coingecko spot error ({exc}); using series-last price"
                        if spot is None:
                            spot = cgc.last_series_price(cache["raw"])
                        px_open = cgmod.price_at_or_before(cache["raw"], window_start)
                        realized = None
                        if spot and px_open and px_open > 0:
                            realized = math.log(spot / px_open)
                        p_up = fair.up_probability(
                            realized, spot, remaining, stats["std_ret"], stats["mean_ret"]
                        )
                        row.fair_yes = p_up if outcome == "Up" else (
                            1.0 - p_up if p_up is not None else None
                        )
                        row.model = "updown"
                        row.inputs = {
                            "coin_id": coin_id,
                            "spot": spot,
                            "spot_source": spot_src,
                            "px_window_open": px_open,
                            "realized": round(realized, 6) if realized is not None else None,
                            "sigma5m": round(stats["std_ret"], 6),
                            "drift5m": round(stats["mean_ret"], 6),
                            "window_start_ts": window_start,
                        }
            if row.fair_yes is not None and row.market_yes is not None:
                row.edge = row.fair_yes - row.market_yes
            rows.append(row)
            if len(rows) >= limit:
                return rows, coin_cache
    return rows, coin_cache


def rank(rows: list) -> list:
    """Sort by |edge| × liquidity proxy (None-safe), best signal first."""

    def _f(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return 0.0

    def key(r: Row):
        edge = abs(r.edge) if r.edge is not None else 0.0
        return edge * _f(r.liquidity_proxy)

    return sorted(rows, key=key, reverse=True)
