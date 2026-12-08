# Changelog

All notable changes. Dates are UTC. The project follows honesty-first
reporting: only changes that actually landed and passed the offline suite
are listed, and every claim links to a reproducible artifact.

## 0.4.1 — 2026-12-08 — model-family honesty + self-describing book units

- **Model-family accounting fixed in `eval.by_model`.** Pre-v0.4.0 snapshots
  carry no `model` field and were silently dropped from the by-model split;
  they were all up/down rows, so they now default to the `updown` family
  (explicit comment + regression test). An empty resolved set keeps an
  explicit `updown: no resolved records` placeholder block.
- **GBM sample stated honestly.** `reports/eval-2026-12-07.md` gains a dated
  addendum: all 12 resolved records are up/down-family (they predate the GBM
  wiring), the GBM family has **0 resolved predictions** so far, so no
  Brier/Log Loss figure for strike pricing exists and none is invented. The
  README limitation bullet says the same.
- **Orderbook depth units are self-describing.** `orderbook_summary()` now
  carries `depth_unit` ("level-size sums in shares of the side's outcome
  token; band keys are price ranges in cents") so a snapshot reader cannot
  mistake 140.0 in "25-50c" for dollars; the scan-report footnote spells out
  the same units. Schema-2 snapshots keep adding fields (backward-compatible;
  the eval pipeline ignores unknown keys).
- Local cron deployment synced to v0.4.0 code before this bump: the watch
  loop now emits `version: 0.4.0+` summaries with `gbm_rows`/`strike_note`
  (live smoke 2026-12-08 03:58 UTC: WATCH_OK/DATA_OK, 18 rows, 6 GBM rows),
  matching the committed evidence instead of the stale v0.3.0 tree.
- Tests: 82 → 83, all offline.

## 0.4.0 — 2026-12-07 — GBM strike ladders wired into the screener

- **Strike-ladder markets are now priced** (`screen.screen_strike`,
  `jup.strike_events`): the hit-price series ("What price will Bitcoin hit
  on December 6?" etc.) is fetched via
  `GET /events?category=crypto&tag=hit-price` — verified live 2026-12-07:
  the daily event is NOT returned by `filter=live`, so the Up/Down screener
  never saw it. Markets titled `↑ 48,000` / `↓ 43,000` (USD, comma-grouped)
  resolve YES iff ANY Binance 1-minute candle High (resp. Low) crosses the
  titled price during the day (per `rulesPrimary`).
- **Fair value**: terminal-crossing GBM `P(S_T ≥ K)` (resp. `1 −` that for
  ↓) with σ annualized from the same CoinGecko 5-minute stats the Up/Down
  model uses (`fair.annualize_stats`, √105,120 scaling). **r = 0** — the
  first live run (04:49 UTC) extrapolated the 24h momentum drift
  (drift5m 0.000242 → drift_annual ≈ 25.5) and priced `↓ 40,000` at 0.000
  against a 0.411 quote; the drift is now excluded from multi-day horizons
  and the exclusion is recorded in the row inputs (`r_annual: 0.0`,
  `model_basis`). After the fix: fair 0.290 vs quote 0.411.
- **Touch vs terminal, stated plainly**: the resolution counts an intraday
  TOUCH, the model prices the TERMINAL crossing — since terminal ≥ K
  implies touch ≥ K, the model probability is a conservative LOWER bound
  (recorded verbatim in `inputs.model_basis`; the eval measures it).
- Honesty guards preserved: only OPEN, unresolved markets produce rows;
  non-threshold titles are skipped (documented shape or nothing); coins
  outside COIN_MAP keep an explicit `no coin map` note; the wall-clock CG
  budget is shared by both screener paths (`t0`), and a deferred/error
  entry is no longer reused as a cache hit (it used to surface later as a
  misleading `not enough CG history` note). Strike rows are capped
  separately (`--strike-limit`, default 6) so the two series cannot crowd
  each other out.
- **Eval by-model split**: the watch log now mixes model families; the
  report adds `model fair, <model>` rows (updown / gbm) next to the
  horizon split, so a pooled Brier number is never the only view.
  Watch summaries carry `strike_note` (explicit degradation when the
  strike fetch fails) and `gbm_rows`.
- Scan report: `Model` column (`updown` / `gbm` / `none`), GBM methodology
  line in the header, explicit warning when the strike series fetch fails.
- Tests: 55 → 82, all offline (no network, no keys). Live smoke 2026-12-07
  04:51 UTC: `reports/scan-20261207-045134.md` (gbm rows with books + full
  attribution); `watch` cycle appended 4 GBM snapshots (WATCH_OK /
  DATA_OK, `gbm_rows: 4`).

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
