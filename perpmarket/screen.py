"""Screening: parse live prediction events, compute fair values, rank by edge.

Rules preserved from the D1 build notes:
- market.openTime is the CREATION time (~24h ago), never the price-window
  start; the window start is derived as closeTime − duration, where duration
  comes from the event tags ("5m" -> 300 s, "15m" -> 900 s).
- windows with remaining < the min_remaining threshold (default
  fair.MIN_REMAINING = 180 s) are skipped;
- edge = model fair − reference quote. The reference quote is Jupiter's
  buyYesPriceUsd (the quoted price to BUY the YES outcome) — a specific
  quote field, not an orderbook mid. Positive edge is a model-vs-quote
  discrepancy, NOT an executable return: fees, spread, slippage and depth
  are not modelled here.
- ranking weight is the EVENT's 24h traded volume — an activity/attention
  proxy. It is NOT liquidity and NOT orderbook depth; the two concepts are
  kept separate everywhere (orderbook depth, when fetched, is reported in
  explicit price bands alongside, never substituted).
- every produced row keeps the raw inputs so the report can attribute each
  number to its endpoint.
"""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, field
from typing import Optional

from . import __version__ as PKG_VERSION
from . import cg as cgmod
from . import fair
from . import jup as jupmod

DURATIONS = {"5m": 300, "15m": 900}

# Strike-ladder market titles, verified live 2026-12-07 on the hit-price
# series ("What price will Bitcoin hit on December 6?"): markets are titled
# '↑ 48,000' / '↓ 43,000' (USD, comma-grouped). YES resolves iff ANY Binance
# 1-minute candle High (resp. Low) crosses the titled price that day.
STRIKE_TITLE_RE = re.compile(r"^\s*([↑↓])\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*$")
STRIKE_COIN_RE = re.compile(r"will\s+(.+?)\s+hit", re.IGNORECASE)


def parse_threshold_title(title):
    """'↑ 48,000' -> ('up', 48000.0); '↓ 43,000' -> ('down', 43000.0).

    Anything else (including 'Up'/'Down', junk, zero or negative strikes)
    returns None — the documented shape or nothing, never a guess.
    """
    if not isinstance(title, str):
        return None
    m = STRIKE_TITLE_RE.match(title)
    if not m:
        return None
    try:
        strike = float(m.group(2).replace(",", ""))
    except ValueError:
        return None
    if strike <= 0:
        return None
    return ("up" if m.group(1) == "↑" else "down"), strike


def strike_coin_name(event_title):
    """'What price will Bitcoin hit on December 6?' -> 'Bitcoin'.

    Works for the 'When will X hit $N?' phrasing too. Extraction is honest
    even when the name will not map to CoinGecko (the map decides later,
    with an explicit note).
    """
    if not isinstance(event_title, str):
        return None
    m = STRIKE_COIN_RE.search(event_title)
    return m.group(1).strip() if m else None

# The quote every edge number is measured against. Kept as an explicit
# constant so snapshots and reports can carry it (attribution rule).
REFERENCE_QUOTE = "buyYesPriceUsd (Jupiter YES buy quote, micro-USD -> USD)"


@dataclass
class Row:
    event_id: str
    title: str
    market_id: str
    outcome: str          # the market's YES side: "Up"/"Down" or a strike title like "↑ 48,000"
    duration_s: Optional[int]
    remaining_s: Optional[float]
    close_ts: Optional[float]
    market_yes: Optional[float]     # reference quote, dollars (buyYesPriceUsd)
    fair_yes: Optional[float]       # model probability of this outcome winning
    edge: Optional[float]           # fair − reference quote (discrepancy)
    volume24h_usd: Optional[float]  # EVENT 24h volume — activity proxy, NOT liquidity
    model: str = "updown"           # or "gbm" / "none"
    note: str = ""
    inputs: dict = field(default_factory=dict)  # attribution payload
    reference_quote: str = REFERENCE_QUOTE
    book: Optional[dict] = None     # orderbook summary (bid/ask/mid/spread/depth bands)
    book_note: str = ""             # why a book is missing, when it is

    def as_snapshot(self) -> dict:
        """Schema v2 snapshot record (the input of the evaluation pipeline)."""
        return {
            "schema": 2,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "kind": "snapshot",
            "eventId": self.event_id,
            "marketId": self.market_id,
            "event": self.title,
            "outcome": self.outcome,
            "duration_s": self.duration_s,
            "remaining_s": round(self.remaining_s, 1) if self.remaining_s is not None else None,
            "closeTime": self.close_ts,
            "reference_quote": self.reference_quote,
            "market_yes": round(self.market_yes, 6) if self.market_yes is not None else None,
            "fair_yes": round(self.fair_yes, 6) if self.fair_yes is not None else None,
            "edge": round(self.edge, 6) if self.edge is not None else None,
            "volume24h": self.volume24h_usd,
            "model": self.model,
            "model_version": PKG_VERSION,
            "note": self.note,
            "book": self.book,
            "book_note": self.book_note,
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


def _load_series(coin_id, cgc, coin_cache, cg_deadline_s, t0,
                 window_start_hint=None):
    """Cached-or-fresh 5-min series + stats for one coin.

    Reuses the in-run/disk cache when it is fresh and (for the Up/Down
    window model) still covers the window-open price; otherwise fetches
    within the wall-clock budget, degrading to the unauthenticated public
    base once on 429/502/503. Deferrals and API errors are returned as
    explicit cache entries — never silently swallowed.
    """
    entry = coin_cache.get(coin_id)
    if entry is not None and entry.get("error"):
        # a deferred/failed fetch is NOT a cache — re-run the budget decision
        # so the row keeps its honest "deferred" note instead of being
        # mislabeled "not enough CG history" by a poisoned cache entry
        entry = None
    if (
        entry is not None
        and window_start_hint is not None
        and not cgmod.cache_usable(entry, window_start_hint)
    ):
        entry = None  # stale: cached series no longer covers window open
    if entry is not None:
        return {
            "raw": entry["raw"],
            "stats": entry["stats"],
            "base": entry.get("base", "disk-cache"),
        }
    cache = None
    if time.monotonic() - t0 > cg_deadline_s:
        cache = {"raw": [], "stats": None,
                 "error": "deferred: cg budget exceeded (retry next run)",
                 "ts": time.time()}
    else:
        try:
            raw = cgc.five_min_series(coin_id)
            stats = cgmod.five_min_stats(raw or [])
            cache = {"raw": raw or [], "stats": stats, "ts": time.time()}
        except Exception as exc:  # API error must stay visible
            # degrade to the unauthenticated public base once before giving
            # up (recorded in inputs via the error note)
            if "429" in str(exc) or "502" in str(exc) or "503" in str(exc):
                try:
                    pub = cgmod.CoinGeckoClient(api_key="", base_url=cgmod.PUBLIC_BASE)
                    raw = pub.five_min_series(coin_id)
                    stats = cgmod.five_min_stats(raw or [])
                    cache = {"raw": raw or [], "stats": stats,
                             "base": "public-fallback", "ts": time.time()}
                except Exception as exc2:
                    cache = {"raw": [], "stats": None,
                             "error": f"{exc} / public: {exc2}", "ts": time.time()}
            else:
                cache = {"raw": [], "stats": None, "error": str(exc), "ts": time.time()}
    coin_cache[coin_id] = cache
    return cache


def _spot_for(coin_id, cgc, raw, cg_deadline_s, t0):
    """Live spot via simple/price within budget; series-last as the
    documented fallback (the source is returned so inputs record it)."""
    spot, src, note = None, "series-last", ""
    if time.monotonic() - t0 <= cg_deadline_s:
        try:
            spot = cgc.spot(coin_id)
            src = "simple/price"
        except Exception as exc:
            note = f"coingecko spot error ({exc}); using series-last price"
    if spot is None:
        spot = cgc.last_series_price(raw)
    return spot, src, note


def screen(events: list, cgc: cgmod.CoinGeckoClient, limit: int = 12, cache: Optional[dict] = None,
           cg_deadline_s: float = 40.0,
           min_remaining: float = fair.MIN_REMAINING,
           t0: Optional[float] = None) -> tuple:
    """Compute rows for live Up/Down window events. Returns (rows, coin_cache).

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

    t0: shared budget origin — the caller (cli._collect) passes one
    time.monotonic() value so the Up/Down and strike screeners split ONE
    run budget instead of each getting a fresh one.
    """
    coin_cache: dict = cache if cache is not None else {}
    rows: list = []
    _t0 = t0 if t0 is not None else time.monotonic()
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
                close_ts=float(close_ts) if close_ts is not None else None,
                market_yes=market_yes,
                fair_yes=None,
                edge=None,
                volume24h_usd=parsed["volume24h"],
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
                    cache = _load_series(
                        coin_id, cgc, coin_cache, cg_deadline_s, _t0,
                        window_start_hint=window_start_hint,
                    )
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
                        spot, spot_src, spot_note = _spot_for(
                            coin_id, cgc, cache["raw"], cg_deadline_s, _t0
                        )
                        if spot_note:
                            row.note = spot_note
                        px_open = cgmod.price_at_or_before(cache["raw"], window_start)
                        realized = None
                        if spot and px_open and px_open > 0:
                            realized = math.log(spot / px_open)
                        p_up = fair.up_probability(
                            realized, spot, remaining, stats["std_ret"], stats["mean_ret"]
                        )
                        # Down is the complementary outcome of the same window:
                        # its fair probability is exactly 1 − P(up) (regression-
                        # tested — never an independent draw).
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


def screen_strike(events: list, cgc: cgmod.CoinGeckoClient, limit: int = 6,
                  cache: Optional[dict] = None,
                  cg_deadline_s: float = 40.0,
                  min_remaining: float = fair.MIN_REMAINING,
                  t0: Optional[float] = None) -> tuple:
    """GBM strike-ladder screener (Model 2, wired in v0.4.0).

    Input events come from the hit-price series (jup.strike_events —
    GET /events?category=crypto&tag=hit-price): markets titled like
    '↑ 48,000' / '↓ 43,000' resolve YES iff ANY Binance 1-minute candle
    High (resp. Low) crosses the titled USD price during the event day.

    Fair value: terminal-crossing GBM P(S_T ≥ K) (resp. 1 − that for ↓)
    with σ annualized from the SAME CoinGecko 5-minute stats the Up/Down
    model uses (fair.annualize_stats). r = 0: the 5-min drift is a 24h
    momentum estimate; annualized and carried over multi-day horizons it
    explodes (verified live 2026-12-07: drift_annual ~25 => P(S<=K) ~ 0
    against quotes ~0.4) — GBM rows are priced drift-free (risk-neutral
    convention) and the exclusion is recorded in the inputs. Because a
    terminal crossing implies a touch, the model probability is also a
    conservative LOWER bound on the touch probability the resolution rule
    pays on — recorded verbatim in inputs.model_basis.

    Honesty rules preserved from screen(): only OPEN, unresolved markets
    produce rows; non-threshold titles are skipped (the documented shape
    or nothing); coins outside COIN_MAP keep an explicit 'no coin map'
    note; the wall-clock budget defers fresh fetches instead of hanging
    the run; `limit` caps strike rows SEPARATELY from the Up/Down
    screener so the two series cannot crowd each other out.
    """
    coin_cache: dict = cache if cache is not None else {}
    rows: list = []
    _t0 = t0 if t0 is not None else time.monotonic()
    for ev_ in events:
        parsed = parse_event(ev_)
        if not parsed:
            continue
        now = time.time()
        for m in parsed["markets"]:
            if len(rows) >= limit:
                return rows, coin_cache
            thr = parse_threshold_title(m.get("title"))
            if thr is None:
                continue  # documented shape: threshold titles only
            direction, strike = thr
            status = m.get("status")
            if status is not None and status != "open":
                continue  # settled ladders are history, not predictions
            if m.get("result") in ("yes", "no"):
                continue
            close_ts = m.get("closeTime")
            try:
                remaining = float(close_ts) - now
            except (TypeError, ValueError):
                remaining = None
            row = Row(
                event_id=parsed["event_id"],
                title=parsed["title"],
                market_id=m.get("marketId") or "",
                outcome=(m.get("title") or "").strip(),
                duration_s=None,
                remaining_s=remaining,
                close_ts=float(close_ts) if close_ts is not None else None,
                market_yes=jupmod.yes_price_usd(m),
                fair_yes=None,
                edge=None,
                volume24h_usd=parsed["volume24h"],
                model="gbm",
            )
            if remaining is None:
                row.note = "no usable closeTime — cannot price"
            elif remaining < min_remaining:
                row.note = (
                    f"skipped: window closes in <{int(min_remaining)}s (no CG signal)"
                )
            else:
                coin_name = strike_coin_name(parsed["title"])
                coin_id = cgmod.coin_id_for_name(coin_name) if coin_name else None
                if coin_id is None:
                    row.note = "no coin map for fair value"
                    row.model = "none"
                else:
                    cache = _load_series(
                        coin_id, cgc, coin_cache, cg_deadline_s, _t0,
                        window_start_hint=None,
                    )
                    stats = cache.get("stats")
                    if cache.get("error"):
                        err = cache["error"]
                        # budget deferrals are a normal bounded-run outcome, not
                        # an API error — keep their note verbatim
                        row.note = err if err.startswith("deferred") else f"coingecko error: {err}"
                    elif stats is None:
                        row.note = "not enough CG history for vol/drift"
                    else:
                        ann = fair.annualize_stats(stats["std_ret"], stats["mean_ret"])
                        if ann is None:
                            row.note = "zero realized volatility — no GBM fair value"
                        else:
                            sigma_a, drift_a = ann
                            spot, spot_src, spot_note = _spot_for(
                                coin_id, cgc, cache["raw"], cg_deadline_s, _t0
                            )
                            if spot_note:
                                row.note = spot_note
                            years = fair.years_from_seconds(remaining)
                            p_term = fair.gbm_probability(
                                spot, strike, years, sigma_a, r=0.0
                            )
                            if p_term is None:
                                if not row.note:
                                    row.note = "GBM inputs incomplete — no fair value"
                            elif direction == "up":
                                row.fair_yes = p_term
                            else:
                                # continuous distribution: P(S_T <= K) = 1 − P(S_T >= K)
                                row.fair_yes = 1.0 - p_term
                            row.inputs = {
                                "coin_id": coin_id,
                                "spot": spot,
                                "spot_source": spot_src,
                                "strike": strike,
                                "direction": direction,
                                "sigma_annual": round(sigma_a, 6),
                                "r_annual": 0.0,
                                "drift5m_source": round(stats["mean_ret"], 6),
                                "years": round(years, 9) if years is not None else None,
                                "sigma5m": round(stats["std_ret"], 6),
                                "drift5m": round(stats["mean_ret"], 6),
                                "model_basis": (
                                    "terminal-crossing P(S>=K) at closeTime with r=0 "
                                    "(the 24h momentum estimate is NOT extrapolated "
                                    "over multi-day horizons); resolution counts "
                                    "intraday touch of the strike — model is a "
                                    "conservative lower bound"
                                ),
                            }
            if row.fair_yes is not None and row.market_yes is not None:
                row.edge = row.fair_yes - row.market_yes
            rows.append(row)
    return rows, coin_cache


def attach_orderbooks(rows: list, jc, top: int = 6, deadline_s: float = 20.0) -> list:
    """Fetch live orderbooks for the top priced candidates, within a budget.

    Books are fetched only for rows that already carry a fair value AND a
    reference quote — a book cannot add information to a row we could not
    price. The 0.5 rps throttle and the wall-clock deadline bound the cost;
    rows past the limit/deadline keep an explicit deferred note. Any failure
    degrades to an explicit unavailable note — levels are never invented.
    """
    t0 = time.monotonic()
    fetched = 0
    for r in rows:
        if r.fair_yes is None or r.market_yes is None or not r.market_id:
            continue  # nothing to compare the book against; leave untouched
        if fetched >= top or time.monotonic() - t0 > deadline_s:
            if not r.book_note:
                r.book_note = "book deferred: candidate limit/wall-clock budget"
            continue
        try:
            raw = jc.orderbook(r.market_id)
        except Exception as exc:
            r.book_note = f"book unavailable: {exc}"
            continue
        fetched += 1
        if raw is None:
            # jup.orderbook() returns None on an HTTP error — no book exists
            r.book_note = "book unavailable: no response (HTTP error)"
            continue
        summary = jupmod.orderbook_summary(raw)
        if summary is None:
            r.book_note = "book unavailable: empty or malformed book"
            continue
        r.book = summary
        if summary.get("one_sided"):
            r.book_note = "book one-sided: missing side reported as null"
    return rows


def rank(rows: list) -> list:
    """Sort by |edge| × 24h event volume (None-safe), best signal first.

    The volume here is the EVENT's 24h traded volume — an activity proxy
    used to surface discrepancies on markets people actually trade. It is
    explicitly NOT liquidity and NOT orderbook depth; the fetched orderbook
    (spread + depth bands) is reported per row instead of being folded into
    this ranking.
    """

    def _f(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return 0.0

    def key(r: Row):
        edge = abs(r.edge) if r.edge is not None else 0.0
        return edge * _f(r.volume24h_usd)

    return sorted(rows, key=key, reverse=True)
