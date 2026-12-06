# perpmarket — prediction-markets screener (Solana Perps & Prediction Markets hackathon)

Entry for the Solana Foundation «Perps & Prediction Markets» hackathon
($50k main track, deadline 2026-12-08 16:00 ET) — a read-only screener that
compares live prediction-market quotes against statistically fair
probabilities and ranks mispricings by edge × liquidity.

> **Rebuild note (honesty first).** The v1 tree (git commit 832f5b2, built
> 2026-12-04) was lost when a sandbox recycle wiped the working directory and
> the only full backup copy was later overwritten on its host. v0.2 is a
> faithful rebuild from the preserved D1/D2 design notes: same data sources,
> same model family, same validation targets. Nothing in the model logic was
> invented after the fact — where the notes were ambiguous, the code says so
> in comments.

## What it does

- Reads **live crypto prediction markets** from the Jupiter Prediction API
  (`https://api.jup.ag/prediction/v1`, 0.5 rps without a key) — the Polymarket
  5m/15m «Up or Down» series for BTC/ETH/SOL/DOGE/XRP/HYPE and others.
- Pulls **realized volatility and drift** from CoinGecko market charts
  (5-minute log returns, days=1) and the **fresh spot price**.
- Computes the fair probability that the window closes up:
  `P(up) = Φ((realized + drift·T′) / (σ·√T′))`, unit = 5 minutes,
  where `realized = ln(px_now / px_window_open)`.
  A second model (`fair.gbm_probability`) handles strike-style markets.
- Compares fair vs the market's YES price (micro-USD → dollars), computes
  `edge = fair − market`, ranks by `|edge| × volume24h`.

## Commands

```bash
pip install -r requirements.txt
python -m perpmarket scan   # one-shot screen -> reports/scan-<ts>.md
python -m perpmarket watch  # quote snapshots -> stdout (JSON lines)
```

`watch` is the cron entry: its stdout is appended to `reports/watch_log.txt`
(half-hourly snapshots feed the momentum-bias backtest below); the last line
is a JSON summary containing `WATCH_OK` when the run completed.

## Rules encoded in the screener (from the D1 validation notes)

- `market.openTime` is the market **creation** time (~24h ago), never the
  price-window start. The window start is `closeTime − duration` (duration
  from event tags: `5m` → 300 s, `15m` → 900 s). Jupiter's `closeTime` epoch
  is the source of truth even when it disagrees with the title.
- Windows closing in **< 180 s** are skipped: CoinGecko's 5-minute
  granularity gives no signal in the last 3 minutes.
- Every number in a report is attributed: `scan` reports carry a
  per-market inputs block (coin, spot + its source, window-open price,
  realized return, σ/drift) and a full API-call appendix.

## D1 validation (preserved from the original build, 2026-12-04)

- SOL/DOGE/XRP 5m **Down** markets quoting 1.00: model said 0.986–0.99
  (edge −0.01) — the model agrees with the market where it must.
- BTC 10:00–10:15 **Up** market quoting 0.16: fair 0.42–0.58.
- Finding carried forward as the **momentum-bias hypothesis**: fresh 5m
  windows quote Up 0.16–0.25 against fair ≈ 0.50, consistent with the market
  continuing the previous window's move at open. The `watch` snapshot log
  exists to backtest this hypothesis over days.

## Known limitations

- CoinGecko rate-limits datacenter IPs aggressively (429 even with a key);
  vol/drift stats are cached on disk for 30 minutes and the unauthenticated
  public API is tried once as a fallback. Runs during rate-limit windows
  produce snapshots with `fair: null` and an explicit note — the screener
  never invents a fair value.
- Real `closeTime`s are staggered and do not always match the window in the
  title; snapshots near close are legitimately skipped.
- GET-only: no orders, no wallets, no transactions, no keys required.

## Tests

```bash
python -m unittest discover -s tests -v
```

Offline suite (13 tests): normal-CDF model sanity, GBM monotonicity, the
<180 s rule, micro-USD parsing, orderbook mid computation, CoinGecko series
statistics and ts lookups, coin mapping, and the bounded-run budget (a
wall-clock deadline defers fresh CoinGecko fetches with explicit
`deferred` notes instead of hanging — fair stays null, nothing invented).

## License

MIT
