"""Fair-value models. Every function returns plain floats — no black boxes;
each call site prints the inputs next to the output (attribution rule).

Model 1 — Up/Down windows (the Polymarket 5m/15m series on Jupiter):
    P(up) = Φ((realized + drift·T′) / (σ·√T′))
where
    realized = ln(px_now / px_window_open) — the return since the price
               window opened (NOT market.openTime, which is the market
               creation time ~24h ago — a known trap, see D1 notes);
    T′       = remaining seconds / 300 (in 5-minute units);
    σ, drift = std and mean of 5-minute log returns from CoinGecko
               market_chart (days=1).
Windows with < MIN_REMAINING seconds left are skipped: CoinGecko's 5-minute
granularity gives no signal in the last 3 minutes.

Model 2 — GBM log-normal P(S ≥ K by date) for strike-style markets:
    P = Φ((ln(S/K) + (r − σ²/2)·T) / (σ·√T)), r = 0.
"""

from __future__ import annotations

import math
from typing import Optional

UNIT_SECONDS = 300.0  # 5-minute model unit
MIN_REMAINING = 180.0  # skip windows closing in under 3 minutes


def _phi(x: float) -> float:
    """Standard normal CDF via math.erf (stdlib, no numpy)."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def up_probability(
    realized: Optional[float],
    px_now: Optional[float],
    remaining_s: float,
    sigma_unit: Optional[float],
    drift_unit: Optional[float] = 0.0,
) -> Optional[float]:
    """Model 1: probability the window closes above its open price."""
    if realized is None or px_now is None or sigma_unit is None:
        return None
    if remaining_s < MIN_REMAINING or remaining_s <= 0:
        return None
    t = remaining_s / UNIT_SECONDS
    sigma_t = sigma_unit * math.sqrt(t)
    if sigma_t <= 0:
        return None
    drift_t = (drift_unit or 0.0) * t
    return _phi((realized + drift_t) / sigma_t)


def gbm_probability(
    spot: Optional[float],
    strike: Optional[float],
    years: Optional[float],
    sigma_annual: Optional[float],
    r: float = 0.0,
) -> Optional[float]:
    """Model 2: P(S_T >= K) under GBM with zero drift default (r only)."""
    if None in (spot, strike, years, sigma_annual) or spot <= 0 or strike <= 0:
        return None
    if years <= 0 or sigma_annual <= 0:
        return None
    return _phi(
        (math.log(spot / strike) + (r - sigma_annual ** 2 / 2) * years)
        / (sigma_annual * math.sqrt(years))
    )
