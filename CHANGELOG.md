# Changelog

All notable changes. Dates are UTC. The project follows honesty-first
reporting: only changes that actually landed and passed the offline suite
are listed, and every claim links to a reproducible artifact.

## 0.3.0 — 2026-12-07 — orderbook, quote semantics, outcome evaluation

Engineering upgrade before the hackathon submission deadline. No product
pivot: still a read-only screener/analytics terminal.

- **Orderbook is now part of the pipeline** (`screen.attach_orderbooks`):
  priced candidates get the live book — YES best bid, implied YES ask
  (100 − best NO bid), mid, spread, and share-size depth in explicit price
  bands (0-10/10-25/25-50/50-75/75-100c). Empty / one-sided / malformed
  books degrade to explicit `unavailable` notes; levels are never invented.
  Rate-limit (0.5 rps) and wall-clock budget bound the fetches.
- **Volume is no longer labeled liquidity.** The ranking weight is the
  EVENT's 24h volume and is documented as an activity proxy; the data model
  has no `liquidity*` field at all (regression-tested). Orderbook depth is
  reported next to it, never substituted.
- **Quote semantics made explicit.** `buyYesPriceUsd` is documented as the
  quoted price to BUY the YES outcome (a quote, not a mid); every edge is
  reported as a model-vs-quote discrepancy, not an executable return.
- **Honest outcome evaluation** (`perpmarket eval`, new):
  - watch snapshots carry schema v2 (schema version, model version,
    eventId, closeTime, reference quote, book state);
  - resolutions come from the same API post-close
    (`GET /markets/{id}` → `status`/`result`; verified live 2026-12-07,
    38 markets resolved into `reports/resolutions.json` cache);
  - Brier Score, Log Loss and reliability bins on RESOLVED snapshots only,
    with market-quote and constant-0.5 baselines on the same set;
  - metrics are printed only when the resolved sample reaches `--min-n`
    (default 20) — below that the report says `insufficient sample` and
    withholds numbers; no win percentages anywhere;
  - look-ahead guard: prediction timestamp must precede closeTime;
    invalid probabilities are excluded, never clipped.
- **WATCH_OK / DATA_OK split**: a completed cycle with zero usable fair
  values is `WATCH_OK` + `DATA_DEGRADED`, never a successful prediction.
  CoinGecko 429s surface as an explicit warning in reports.
- **Down = 1 − P(up)** regression-tested at the screen level.
- Tests: 21 → 55, all offline (no network, no keys).
- Live smoke (2026-12-07, public endpoints, no key): `scan` produced
  `reports/scan-20261207-031833.md` (orderbook columns + 429 warning +
  grounding appendix); `eval --resolve` resolved the 2026-12-06 snapshot
  history into `reports/eval-2026-12-07.md` (N=12 → insufficient sample
  reported honestly; calibration bins shown with counts).

## 0.2.1 — 2026-12-07 — external audit fixes

- `cg.CallRecord` gained the missing `base_url` field; the report appendix
  crashed with AttributeError exactly when real CoinGecko calls succeeded.
- `--min-remaining` actually reaches `screen()` now (it was accepted and
  silently dropped; the constant 180 s always won).

## 0.2.0 — 2026-12-06 — faithful rebuild

Rebuild of the lost v1 tree (commit 832f5b2, 2026-12-04) from the preserved
D1/D2 design notes: same data sources, same model family, same validation
targets. See the rebuild note in README.
