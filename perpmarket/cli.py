"""CLI: scan (one-shot screener report) and watch (quote snapshot collector).

    python -m perpmarket scan  [--top N] [--out reports]
    python -m perpmarket watch [--limit N] [--min-remaining S]

watch prints one JSON snapshot line per market plus a final summary line
containing WATCH_OK — the cron job appends stdout to reports/watch_log.txt
and checks the last line for WATCH_OK. Everything is GET-only; no orders,
no wallets, no transactions.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

from . import cg as cgmod
from . import jup as jupmod
from . import screen as scr


CACHE_PATH = os.path.join("reports", "cg_cache.json")


def _collect(limit: int, min_remaining: float):
    """Fetch events + market stats. Returns (rows, coin_cache, jc, cgc).

    Vol/drift stats are cached on disk (reports/cg_cache.json, TTL 30 min in
    cg.py) so rate-limited CoinGecko responses do not degrade every run.
    """
    jc = jupmod.JupClient.from_env()
    cgc = cgmod.CoinGeckoClient.from_env()
    events = jc.live_crypto_events()
    # Audit fix: min_remaining used to be accepted and dropped on the floor —
    # screen() silently used the fair.MIN_REMAINING constant, so
    # `--min-remaining 300` changed nothing for the user.
    rows, coin_cache = scr.screen(
        events, cgc, limit=limit, cache=cgmod.load_cache(CACHE_PATH),
        min_remaining=min_remaining,
    )
    good = {k: v for k, v in coin_cache.items() if v.get("stats") and v.get("raw")}
    cgmod.save_cache(CACHE_PATH, good)
    return rows, coin_cache, jc, cgc


def do_watch(args) -> int:
    rows, coin_cache, jc, cgc = _collect(args.limit, args.min_remaining)
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    for r in rows:
        snap = r.as_snapshot()
        # keep watch_log lines compact: inputs inline is fine (JSON one line)
        print(json.dumps(snap, ensure_ascii=False))
    summary = {
        "ts": ts,
        "kind": "watch_summary",
        "status": "WATCH_OK",
        "events_scanned": len(rows),
        "with_fair": sum(1 for r in rows if r.fair_yes is not None),
        "with_edge": sum(1 for r in rows if r.edge is not None),
        "skipped": sum(1 for r in rows if r.note.startswith("skipped")),
        "api_calls": len(jc.log) + len(cgc.log),
        "version": __import__("perpmarket", fromlist=["__version__"]).__version__,
    }
    print(json.dumps(summary, ensure_ascii=False))
    return 0


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def do_scan(args) -> int:
    rows, coin_cache, jc, cgc = _collect(args.top, args.min_remaining)
    ranked = scr.rank(rows)
    ts = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    out_dir = args.out
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"scan-{ts}.md")

    lines = [
        "# perpmarket scan — prediction markets mispricing screen",
        "",
        f"*Run {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}. "
        f"Model: P(up)=Φ((realized+drift·T′)/(σ·√T′)), unit=5min, "
        f"windows <{args.min_remaining:.0f}s skipped. "
        f"Edge = fair − market_yes; ranked by |edge|×volume24h. Read-only: no orders, no wallets.*",
        "",
        "| Market | Outcome | Window left | Market yes | Fair yes | Edge | 24h vol |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in ranked[: args.top]:
        left = f"{r.remaining_s:.0f}s" if r.remaining_s is not None else "n/a"
        my = f"{r.market_yes:.3f}" if r.market_yes is not None else "n/a"
        fy = f"{r.fair_yes:.3f}" if r.fair_yes is not None else "n/a"
        ed = f"{r.edge:+.3f}" if r.edge is not None else "n/a"
        vol = f"${_f(r.liquidity_proxy):,.0f}" if r.liquidity_proxy else "n/a"
        lines.append(f"| {r.title} | {r.outcome} | {left} | {my} | {fy} | {ed} | {vol} |")
    lines += [
        "",
        "## Inputs per market (attribution)",
        "",
    ]
    for r in ranked[: args.top]:
        lines.append(
            f"- `{r.market_id}` {r.outcome}: {json.dumps(r.inputs, ensure_ascii=False)} — {r.note or 'ok'}"
        )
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

    print(f"Screened rows: {len(ranked)}  with_edge: {sum(1 for r in ranked if r.edge is not None)}")
    print(f"Report: {path}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="perpmarket")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan", help="one-shot mispricing screen -> markdown report")
    p_scan.add_argument("--top", type=int, default=10)
    p_scan.add_argument("--out", default="reports")
    p_scan.add_argument("--min-remaining", type=float, default=180.0)

    p_watch = sub.add_parser("watch", help="quote snapshots for the log (cron entry)")
    p_watch.add_argument("--limit", type=int, default=12)
    p_watch.add_argument("--min-remaining", type=float, default=180.0)

    args = parser.parse_args(argv)
    if args.cmd == "scan":
        return do_scan(args)
    return do_watch(args)


if __name__ == "__main__":
    raise SystemExit(main())
