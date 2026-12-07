"""perpmarket — prediction-markets screener/analytics for the Solana
Foundation «Perps & Prediction Markets» hackathon. v0.3: orderbook is now a
real part of the pipeline (spread + depth bands on priced candidates), the
ranking weight is explicitly an event-volume activity proxy (never labeled
liquidity), and the watch log feeds an honest resolved-outcome evaluation
(Brier / Log Loss / calibration with baselines and sample-size gates).

Data sources (read-only, GET only — no orders, no wallets):
- Jupiter Prediction API https://api.jup.ag/prediction/v1 (0.5 rps without
  key): live events, per-market quote, orderbook, and post-close results
  (GET /markets/{id} -> status/result) used as the resolution source.
- CoinGecko market charts for realized vol/drift (API key optional).
Model note: the 5m/15m screener path uses the up/down window model;
`fair.gbm_probability` exists for strike-style markets and is NOT wired
into this screener (documented honestly in README).

Commands:
    python -m perpmarket scan   # one-shot screen -> reports/scan-<ts>.md
    python -m perpmarket watch  # schema-2 snapshots -> stdout (cron appends
                                # to reports/watch_log.txt; last line WATCH_OK)
    python -m perpmarket eval   # Brier/LogLoss/calibration on RESOLVED
                                # snapshots; insufficient sample stays silent
"""

__version__ = "0.3.0"
