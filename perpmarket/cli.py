"""CLI: scan (one-shot screener report), watch (snapshot collector), eval
(resolved-outcome metrics).

    python -m perpmarket scan  [--top N] [--out reports] [--min-remaining S]
                               [--book-limit N] [--book-budget S]
                               [--strike-limit N]
    python -m perpmarket watch [--limit N] [--min-remaining S]
                               [--book-limit N] [--book-budget S]
                               [--strike-limit N]
    python -m perpmarket eval  [--log reports/watch_log.txt] [--resolve]
                               [--min-n N] [--json reports/eval.json]

watch prints one JSON snapshot line per market (schema 2) plus a final
summary line containing WATCH_OK — the cron job appends stdout to
reports/watch_log.txt and checks the last line for WATCH_OK. The summary
additionally carries data_status: DATA_OK only when at least one usable
fair value was computed this run; a completed cycle with zero fair values
is WATCH_OK / DATA_DEGRADED, never a successful prediction. Everything is
GET-only; no orders, no wallets, no transactions.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

from . import __version__
from . import cg as cgmod
from . import eval as ev
from . import jup as jupmod
from . import screen as scr


CACHE_PATH = os.path.join("reports", "cg_cache.json")


def _collect(limit: int, min_remaining: float, strike_limit: int = 6):
    """Fetch events (Up/Down windows + strike ladders) and market stats.

    Returns (rows, coin_cache, jc, cgc, strike_note). Vol/drift stats are
    cached on disk (reports/cg_cache.json, TTL 30 min in cg.py) so
    rate-limited CoinGecko responses do not degrade every run; one
    wall-clock budget (t0) is shared by both screener paths.

    The strike (hit-price) series is fetched by tag and priced with the
    GBM screener; when that fetch fails the run degrades with an explicit
    strike_note — the Up/Down screener is unaffected.
    """
    jc = jupmod.JupClient.from_env()
    cgc = cgmod.CoinGeckoClient.from_env()
    events = jc.live_crypto_events()
    strike_events = []
    strike_note = ""
    try:
        strike_events = jc.strike_events()
    except Exception as exc:
        strike_note = f"strike events unavailable: {exc}"
    # Audit fix: min_remaining used to be accepted and dropped on the floor —
    # screen() silently used the fair.MIN_REMAINING constant, so
    # `--min-remaining 300` changed nothing for the user.
    t0 = time.monotonic()
    rows, coin_cache = scr.screen(
        events, cgc, limit=limit, cache=cgmod.load_cache(CACHE_PATH),
        min_remaining=min_remaining, t0=t0,
    )
    if strike_events:
        srows, coin_cache = scr.screen_strike(
            strike_events, cgc, limit=strike_limit,
            cache=coin_cache, min_remaining=min_remaining, t0=t0,
        )
        rows = rows + srows
    good = {k: v for k, v in coin_cache.items() if v.get("stats") and v.get("raw")}
    cgmod.save_cache(CACHE_PATH, good)
    return rows, coin_cache, jc, cgc, strike_note


def _cg_rate_limited(cgc) -> bool:
    """True when this run saw CoinGecko 429s (directly or via fallback)."""
    return any(getattr(rec, "status", 0) == 429 for rec in cgc.log)


def _books(rows, jc, args):
    return scr.attach_orderbooks(
        rows, jc, top=args.book_limit, deadline_s=args.book_budget
    )


def do_watch(args) -> int:
    rows, coin_cache, jc, cgc, strike_note = _collect(
        args.limit, args.min_remaining, args.strike_limit)
    rows = _books(rows, jc, args)
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    for r in rows:
        # schema-2 snapshot: quote type, closeTime, book state, model version
        print(json.dumps(r.as_snapshot(), ensure_ascii=False))
    with_fair = sum(1 for r in rows if r.fair_yes is not None)
    summary = {
        "ts": ts,
        "kind": "watch_summary",
        "schema": 2,
        "status": "WATCH_OK",  # cycle completed (cron checks this)
        "data_status": "DATA_OK" if with_fair else "DATA_DEGRADED",
        "rows": len(rows),
        "with_fair": with_fair,
        "with_edge": sum(1 for r in rows if r.edge is not None),
        "deferred": sum(1 for r in rows if r.note.startswith("deferred")),
        "skipped": sum(1 for r in rows if r.note.startswith("skipped")),
        "api_errors": sum(1 for r in rows if r.note.startswith("coingecko error")),
        "books_fetched": sum(1 for r in rows if r.book is not None),
        "strike_note": strike_note,
        "gbm_rows": sum(1 for r in rows if r.model == "gbm"),
        "api_calls": len(jc.log) + len(cgc.log),
        "cg_429_seen": _cg_rate_limited(cgc),
        "version": __version__,
    }
    print(json.dumps(summary, ensure_ascii=False))
    return 0


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def do_scan(args) -> int:
    rows, coin_cache, jc, cgc, strike_note = _collect(
        args.top, args.min_remaining, args.strike_limit)
    ranked = scr.rank(rows)
    ranked = _books(ranked, jc, args)
    ts = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    out_dir = args.out
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"scan-{ts}.md")

    lines = [
        "# perpmarket scan — prediction markets model-vs-quote screen",
        "",
        f"*Run {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}. "
        f"Model: P(up)=Φ((realized+drift·T′)/(σ·√T′)), unit=5min, "
        f"windows <{args.min_remaining:.0f}s skipped. "
        f"Reference quote: Jupiter buyYesPriceUsd (price to BUY the YES "
        f"outcome). Edge = model fair − reference quote — a model-vs-quote "
        f"discrepancy, NOT an executable return (fees/spread/slippage not "
        f"modelled). Strike-ladder markets ('↑ K'/'↓ K') are priced with "
        f"terminal-crossing GBM P(S≥K), r=0 (drift not extrapolated) — their "
        f"resolution counts an intraday touch, so the model is a "
        f"conservative lower bound. "
        f"Ranked by |edge| × 24h event volume — an activity "
        f"proxy, NOT liquidity. Read-only: no orders, no wallets.*",
        "",
    ]
    if _cg_rate_limited(cgc):
        lines += [
            "> **CoinGecko rate-limit warning:** this run saw HTTP 429s; "
            "some fair values may be missing or built on the public "
            "fallback — check the per-market notes before reading edge.",
            "",
        ]
    if strike_note:
        lines += [
            f"> **Strike series warning:** {strike_note}; only the Up/Down "
            "screener produced rows this run.",
            "",
        ]
    lines += [
        "| Market | Outcome | Model | Left | Quote buyYES | Fair | Discrepancy | Book bid/ask | Spread | 24h vol (event) |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in ranked[: args.top]:
        left = f"{r.remaining_s:.0f}s" if r.remaining_s is not None else "n/a"
        my = f"{r.market_yes:.3f}" if r.market_yes is not None else "n/a"
        fy = f"{r.fair_yes:.3f}" if r.fair_yes is not None else "n/a"
        ed = f"{r.edge:+.3f}" if r.edge is not None else "n/a"
        if r.book and r.book.get("yes_bid_cents") is not None:
            bid = f"{r.book['yes_bid_cents']:.0f}c"
            ask = (f"{r.book['implied_yes_ask_cents']:.0f}c"
                   if r.book.get("implied_yes_ask_cents") is not None else "n/a")
            bb = f"{bid}/{ask}"
            sp = (f"{r.book['spread_cents']:+.0f}c"
                  if r.book.get("spread_cents") is not None else "n/a")
        else:
            bb = "unavailable"
            sp = "unavailable"
        vol = f"${_f(r.volume24h_usd):,.0f}" if r.volume24h_usd else "n/a"
        lines.append(
            f"| {r.title} | {r.outcome} | {r.model} | {left} | {my} | {fy} | {ed} | {bb} | {sp} | {vol} |"
        )
    lines += [
        "",
        "*Book bid/ask: YES best bid and the implied YES ask (100 − best NO "
        "bid) from the live orderbook, in cents; `unavailable` means the "
        "book was not fetched, was empty or one-sided this run — volume is "
        "never substituted for it. Depth by price band is in the inputs "
        "block below: band keys are price ranges in cents (0-100) and the "
        "values are the summed level sizes in **shares of that side's "
        "outcome token**, not USD notional.*",
        "",
        "## Inputs per market (attribution)",
        "",
    ]
    for r in ranked[: args.top]:
        lines.append(
            f"- `{r.market_id}` {r.outcome} [{r.model}]: {json.dumps(r.inputs, ensure_ascii=False)} — {r.note or 'ok'}"
        )
        if r.book:
            lines.append(
                f"  - book: {json.dumps(r.book, ensure_ascii=False)}{(' — ' + r.book_note) if r.book_note else ''}"
            )
        elif r.book_note:
            lines.append(f"  - book: {r.book_note}")
    lines += [
        "",
        "## Grounding appendix — every API call this run made",
        "",
    ]
    lines += [f"- {rec.as_line()}" for rec in jc.log + cgc.log]
    lines.append("")
    lines.append(
        "Data: Jupiter Prediction API (api.jup.ag/prediction/v1) & CoinGecko API. "
        "Figures as retrieved at the timestamps in the appendix."
    )
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))

    print(f"Screened rows: {len(ranked)}  with_edge: {sum(1 for r in ranked if r.edge is not None)}  "
          f"with_book: {sum(1 for r in ranked if r.book is not None)}")
    print(f"Report: {path}")
    return 0


def do_eval_cmd(args) -> int:
    return ev.do_eval(args)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="perpmarket")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan", help="one-shot model-vs-quote screen -> markdown report")
    p_scan.add_argument("--top", type=int, default=10)
    p_scan.add_argument("--out", default="reports")
    p_scan.add_argument("--min-remaining", type=float, default=180.0)
    p_scan.add_argument("--book-limit", type=int, default=6,
                        help="max orderbooks fetched per run (0.5 rps each)")
    p_scan.add_argument("--book-budget", type=float, default=20.0,
                        help="wall-clock seconds for orderbook fetches")
    p_scan.add_argument("--strike-limit", type=int, default=6,
                        help="max GBM strike rows per run")

    p_watch = sub.add_parser("watch", help="quote snapshots for the log (cron entry)")
    p_watch.add_argument("--limit", type=int, default=12)
    p_watch.add_argument("--min-remaining", type=float, default=180.0)
    p_watch.add_argument("--book-limit", type=int, default=4,
                         help="max orderbooks fetched per watch run")
    p_watch.add_argument("--book-budget", type=float, default=12.0,
                         help="wall-clock seconds for orderbook fetches")
    p_watch.add_argument("--strike-limit", type=int, default=6,
                         help="max GBM strike rows per run")

    p_eval = sub.add_parser("eval", help="Brier/LogLoss/calibration on RESOLVED snapshots only")
    p_eval.add_argument("--log", default=os.path.join("reports", "watch_log.txt"))
    p_eval.add_argument("--resolutions", default=ev.RESOLUTIONS_PATH)
    p_eval.add_argument("--resolve", action="store_true",
                        help="fetch missing market results from GET /markets/{id}")
    p_eval.add_argument("--resolve-budget", type=float, default=60.0,
                        help="wall-clock seconds for resolution fetches")
    p_eval.add_argument("--min-n", type=int, default=ev.DEFAULT_MIN_N)
    p_eval.add_argument("--json", dest="json_out", default=None,
                        help="write resolved records + report as JSON")

    args = parser.parse_args(argv)
    if args.cmd == "scan":
        return do_scan(args)
    if args.cmd == "watch":
        return do_watch(args)
    return do_eval_cmd(args)


if __name__ == "__main__":
    raise SystemExit(main())
