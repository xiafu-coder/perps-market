# perpmarket — prediction-markets analytics terminal (Solana Perps & Prediction Markets hackathon)

Entry for the Solana Foundation «Perps & Prediction Markets» hackathon
($50k main track, deadline 2026-12-08 16:00 ET) — a **read-only analytics
terminal** for Solana prediction markets: it compares live quotes against
statistically fair probabilities, attaches the real orderbook (spread,
depth) to priced candidates, and evaluates its own past predictions
against resolved outcomes. No wallet, no orders, no transaction signing —
GET requests only.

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
  where `realized = ln(px_now / px_window_open)`. The **Down** market's
  fair is exactly `1 − P(up)` (regression-tested).
- Treats the market price as what it is: Jupiter's `buyYesPriceUsd` — the
  **quoted price to BUY the YES outcome**. The model-vs-quote difference is
  reported as a **discrepancy**, not as an executable opportunity.
- Fetches the **live orderbook** for priced candidates (budgeted at 0.5 rps):
  YES best bid, implied YES ask (100 − best NO bid), mid, spread, and
  share-size depth in explicit price bands. Missing/one-sided/malformed
  books are shown as `unavailable` — nothing is substituted.
- Ranks by `|discrepancy| × 24h event volume`. The volume is an
  **activity proxy** — it is **not** liquidity and never labeled as such;
  depth and spread live in their own columns.
- **Evaluates itself**: the `watch` log feeds `eval`, which scores past
  snapshots against post-close resolutions from the same API.

## Commands

```bash
pip install -r requirements.txt
python -m perpmarket scan   # one-shot screen -> reports/scan-<ts>.md
python -m perpmarket watch  # schema-2 snapshots -> stdout (cron appends to
                            # reports/watch_log.txt; last line WATCH_OK)
python -m perpmarket eval --resolve   # Brier/LogLoss/calibration on RESOLVED
                                      # snapshots -> markdown + optional --json
```

`watch` is the cron entry. Its last line is a JSON summary with `status:
WATCH_OK` when the cycle completed and `data_status: DATA_OK` only when at
least one usable fair value was computed — a completed run with zero fair
values is `WATCH_OK` + `DATA_DEGRADED`, never a successful prediction.

`eval` scores only **resolved** snapshots (resolution source: Jupiter
`GET /markets/{id}` → `status`/`result`, verified live on 2026-12-07).
Metrics print only when the resolved sample reaches `--min-n` (default 20);
below that the report says `insufficient sample` and withholds the numbers.
Baselines (the market quote at prediction time and a constant 0.5) are
computed on the same resolved set, next to the model. No win percentages
are produced anywhere, by design.

## Model assumptions

- 5-minute log returns are approximately i.i.d. normal within the window;
  σ and drift are estimated from the last 24h of CoinGecko 5-min candles
  (`days=1`). This ignores volatility clustering and regime shifts — when
  the market shifts regime mid-window, the model is wrong on purpose-time,
  and the evaluation is there to show it.
- Drift is included as estimated (momentum carried forward); the
  momentum-bias hypothesis below exists precisely because this choice is
  testable, not assumed.
- The window start is `closeTime − duration` (from event tags `5m`/`15m`);
  `market.openTime` is the market **creation** time (~24h ago) and is never
  used as the price-window start (a known trap, documented in D1 notes).
- Windows closing in **< 180 s** are skipped: CoinGecko's 5-minute
  granularity gives no signal in the last 3 minutes.
- **GBM model** (`fair.gbm_probability`, log-normal `P(S ≥ K)` for
  strike-style markets) exists in the codebase but is **NOT wired into this
  screener's path** — the 5m/15m Up/Down series uses the up/down window
  model only. It is a ready integration point for strike-style series, not
  a current screening path.

## Data freshness

- Every quote/snapshot is timestamped (UTC) and kept with its raw inputs.
- CoinGecko vol/drift stats are cached on disk for 30 minutes
  (`reports/cg_cache.json`, gitignored); a cached series is reused only if
  it still covers the window-open price, otherwise it is refetched.
- Spot uses `simple/price` when available and falls back to the last series
  price — the source is recorded per market in the report inputs block.
- Jupiter prices are micro-USD (850000 → $0.85) and converted on read.
- Runs during CoinGecko rate-limit windows (HTTP 429, aggressive on
  datacenter IPs) carry an explicit warning and `fair: null` rows with
  notes — the screener never invents a fair value.

## Backtest methodology

- Snapshots (schema 2) record: timestamp, eventId/marketId, outcome,
  duration, remaining seconds, closeTime, the reference quote **and its
  type**, fair value, model + model version, book state, and raw inputs.
- After close, the resolution source is Jupiter `GET /markets/{id}`
  (`status: closed`, `result: yes/no`); results are cached in
  `reports/resolutions.json` (gitignored cache, regenerable from the API).
- Scoring is Brier Score and Log Loss on the resolved set, plus 5-bin
  reliability tables **with counts**, against two baselines: the market
  quote at prediction time, and a constant 0.5. Comparing against the
  market baseline is the point — beating 0.5 alone means nothing.
- Guards: invalid probabilities are excluded (never clipped into truth);
  predictions stamped after closeTime are dropped (no look-ahead);
  unresolved markets stay unresolved — nothing is guessed.
- Sample-size gate: metrics print only at `n ≥ min_n` (default 20);
  otherwise `insufficient sample`. N counts records, not independent
  markets — repeated snapshots of one market are correlated, and the
  report says so.

## Limitations

- The discrepancy is **not** an expected return: fees, spread, slippage and
  depth-at-size are not modelled, and `buyYesPriceUsd` is a quote, not a
  fill. Execution analysis is out of scope by design.
- Resolved outcomes come from the same provider that runs the market; a
  disputed resolution would be invisible to this pipeline.
- CoinGecko datacenter rate limits make some runs degraded (explicit
  `DATA_DEGRADED`); the public endpoint fallback is used once and recorded.
- The evaluation history starts 2026-12-06; the first resolved sample
  (N=12) is below the reporting gate — see `reports/eval-2026-12-07.md`
  for the resolved-sample report; raw records live in the local resolutions cache (gitignored).
- GET-only: no orders, no wallets, no transactions, no keys required
  (CoinGecko key optional; Jupiter key optional).

## Reproducibility

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v          # 55 offline tests, no network
python -m perpmarket scan --top 6                # live screen, needs internet only
python -m perpmarket watch --limit 12            # one snapshot cycle
python -m perpmarket eval --resolve              # evaluation over your watch log
```

- Python 3.10+; the only dependency is `requests`.
- Every number in a `scan` report is attributed: per-market inputs block
  (coin, spot + its source, window-open price, realized return, σ/drift)
  and a full API-call appendix (endpoint, status, latency, timestamp).
- Evidence artifacts from the 2026-12-07 live run are committed:
  `reports/scan-20261207-031833.md` (orderbook columns, 429 warning) and
  `reports/eval-2026-12-07.md` (resolved-sample report, metrics withheld below min_n).

## D1 validation (preserved from the original build, 2026-12-04)

- SOL/DOGE/XRP 5m **Down** markets quoting 1.00: model said 0.986–0.99
  (discrepancy −0.01) — the model agrees with the market where it must.
- BTC 10:00–10:15 **Up** market quoting 0.16: fair 0.42–0.58.
- Finding carried forward as the **momentum-bias hypothesis**: fresh 5m
  windows quote Up 0.16–0.25 against fair ≈ 0.50, consistent with the market
  continuing the previous window's move at open. The `watch` snapshot log
  + `eval` pipeline exist to test this hypothesis on resolved outcomes —
  the 2026-12-06 resolved sample (N=12) is too small to report yet.

## License

MIT
