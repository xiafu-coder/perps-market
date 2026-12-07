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
Wired since v0.4.0 (screen.screen_strike) against the Jupiter hit-price
ladder series; σ there is annualized from the same 5-minute CG stats the
Up/Down model uses (annualize_stats), and r is fixed at 0 — the 24h
momentum estimate is NOT extrapolated over multi-day horizons (verified
live 2026-12-07: drift_annual ≈ 25 priced a ↓-strike at 0.000 against a
0.411 quote). Note: those markets resolve on an intraday TOUCH of the
strike, this model prices the TERMINAL crossing — the model probability
is a conservative lower bound (recorded verbatim in each row's
inputs.model_basis).
"""

from __future__ import annotations

import math
from typing import Optional

UNIT_SECONDS = 300.0  # 5-minute model unit
MIN_REMAINING = 180.0  # skip windows closing in under 3 minutes
SECONDS_PER_YEAR = 365.0 * 86400.0  # GBM time unit
UNITS_PER_YEAR = SECONDS_PER_YEAR / UNIT_SECONDS  # 105,120 five-min units


def annualize_stats(sigma_unit: Optional[float], drift_unit: Optional[float]):
    """(σ_annual, drift_annual) from 5-minute unit stats.

    σ scales with √time (diffusion), drift with time. None on missing or
    non-positive σ — the same honesty rule the pricing functions apply.
    """
    if sigma_unit is None or sigma_unit <= 0:
        return None
    drift = drift_unit if drift_unit is not None else 0.0
    return (sigma_unit * math.sqrt(UNITS_PER_YEAR), drift * UNITS_PER_YEAR)


def years_from_seconds(seconds) -> Optional[float]:
    """Fractional years for the GBM time input (None on non-positive/junk)."""
    try:
        s = float(seconds)
    except (TypeError, ValueError):
        return None
    if s <= 0:
        return None
    return s / SECONDS_PER_YEAR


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
