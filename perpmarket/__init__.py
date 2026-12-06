"""perpmarket — prediction-markets screener/analytics for the Solana
Foundation «Perps & Prediction Markets» hackathon (deadline 2026-12-08
16:00 ET). Rebuild v0.2: the original v1 tree (commit 832f5b2) was lost in a
sandbox recycle; this rebuild follows the documented D1/D2 design notes.

Data sources (read-only, GET only — no orders, no wallets, no keys required):
- Jupiter Prediction API https://api.jup.ag/prediction/v1 (0.5 rps without key)
- CoinGecko market charts for realized vol/drift (API key optional)

Commands:
    python -m perpmarket scan   # one-shot screener -> reports/scan-<ts>.md
    python -m perpmarket watch  # quote snapshots -> stdout (cron appends to
                                # reports/watch_log.txt; last line WATCH_OK)
"""

__version__ = "0.2.1"
