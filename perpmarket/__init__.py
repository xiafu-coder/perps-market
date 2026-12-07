"""perpmarket — prediction-markets screener/analytics for the Solana
Foundation «Perps & Prediction Markets» hackathon. v0.4: the GBM strike
model is wired in — the hit-price ladder series ('What price will X hit…'
markets titled '↑ K'/'↓ K') is fetched by tag, priced with
terminal-crossing GBM P(S≥K) (r=0, σ annualized from the same CoinGecko
5-min stats), and scored by the same resolved-outcome evaluation (which
now reports a by-model split). v0.3: orderbook spread/depth on priced
candidates, volume explicitly never labeled liquidity, honest Brier /
Log Loss / calibration with sample-size gates.

Data sources (read-only, GET only — no orders, no wallets):
- Jupiter Prediction API https://api.jup.ag/prediction/v1 (0.5 rps without
  key): live events, per-market quote, orderbook, and post-close results
  (GET /markets/{id} -> status/result) used as the resolution source.
  Strike ladders come from GET /events?category=crypto&tag=hit-price
  (verified live 2026-12-07: not returned by filter=live).
- CoinGecko market charts for realized vol/drift (API key optional).
Model notes: 5m/15m windows use the up/down model with 24h drift; strike
ladders use GBM with r=0 — the 24h momentum estimate is NOT extrapolated
over multi-day horizons (verified live: drift_annual ~25 turned P(S≤K)
into ~0 against quotes ~0.4). Strike markets resolve on an intraday
TOUCH; the model prices the TERMINAL crossing — a conservative lower
bound, recorded verbatim in each row's inputs.model_basis.

Commands:
    python -m perpmarket scan   # one-shot screen -> reports/scan-<ts>.md
    python -m perpmarket watch  # schema-2 snapshots -> stdout (cron appends
                                # to reports/watch_log.txt; last line WATCH_OK)
    python -m perpmarket eval   # Brier/LogLoss/calibration on RESOLVED
                                # snapshots; insufficient sample stays silent
"""

__version__ = "0.4.0"
