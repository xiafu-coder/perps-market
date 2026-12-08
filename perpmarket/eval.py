"""Honest outcome-based evaluation of the watch snapshot log.

A watch log is a collection of predictions; it proves nothing by itself.
This module turns RESOLVED snapshots into Brier Score / Log Loss /
calibration numbers, under strict rules:

- A snapshot counts only if its market's result was retrieved from the same
  Jupiter API AFTER close (GET /markets/{marketId} -> `result`). `result`
  values "yes"/"no" map to y=1/y=0 for the snapshot's outcome (each
  snapshot's outcome IS the market's YES side). Anything else — null,
  unknown status, HTTP error — keeps the snapshot unresolved, and
  unresolved snapshots are never scored.
- The prediction input p is the snapshot's `fair_yes`; the market-implied
  baseline is the snapshot's `market_yes` (the buyYesPriceUsd quote at
  prediction time). Both are scored on the SAME resolved set, next to a
  constant-0.5 baseline, so the model's added value is measurable.
- Metrics are printed only when the resolved sample reaches --min-n.
  Below that the report says `insufficient sample` and prints no rates —
  no win percentages, ever.
- No look-ahead: every scored number was available at the snapshot
  timestamp; outcomes only arrive after closeTime.

Usage:
    python -m perpmarket eval                       # report from cached resolutions
    python -m perpmarket eval --resolve             # fetch results for unresolved markets
    python -m perpmarket eval --json reports/eval-<ts>.json
"""

from __future__ import annotations

import json
import math
import os
import time
from datetime import datetime, timezone
from typing import Optional

RESOLUTIONS_PATH = os.path.join("reports", "resolutions.json")
EPS = 1e-6
DEFAULT_MIN_N = 20
RESOLVED_RESULTS = ("yes", "no")


def parse_ts(ts: str) -> Optional[float]:
    """'2026-12-06T17:50:09Z' -> epoch seconds (None on junk)."""
    try:
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        ).timestamp()
    except (TypeError, ValueError):
        return None


def load_snapshots(path: str) -> list:
    """Parse the watch log: every JSON line with kind=='snapshot'.

    Both schema versions are accepted: schema 2 carries `closeTime`, schema 1
    only `remaining_s`, from which closeTime is derived as ts + remaining_s.
    Non-JSON lines (cron error notes) are skipped without failing the run.
    """
    out = []
    if not os.path.exists(path):
        return out
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict) or rec.get("kind") != "snapshot":
                continue
            out.append(rec)
    return out


def close_time_of(rec: dict) -> Optional[float]:
    ct = rec.get("closeTime")
    if isinstance(ct, (int, float)):
        return float(ct)
    ts = parse_ts(rec.get("ts"))
    rem = rec.get("remaining_s")
    if ts is not None and isinstance(rem, (int, float)):
        return ts + float(rem)
    return None


def load_resolutions(path: str = RESOLUTIONS_PATH) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_resolutions(cache: dict, path: str = RESOLUTIONS_PATH) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(cache, fh, ensure_ascii=False, indent=1, sort_keys=True)


def resolve_market(jc, market_id: str) -> Optional[dict]:
    """Resolution record for one market via GET /markets/{id} (or None)."""
    data = jc.market(market_id)
    if not isinstance(data, dict):
        return None
    return {
        "marketId": market_id,
        "status": data.get("status"),
        "result": data.get("result"),
        "source": f"GET /markets/{market_id}",
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def resolve_all(jc, market_ids, cache, budget_s: float = 60.0,
                path: str = RESOLUTIONS_PATH) -> dict:
    """Fill the resolution cache for markets not yet resolved, within budget."""
    t0 = time.monotonic()
    for mid in market_ids:
        if time.monotonic() - t0 > budget_s:
            break
        if mid in cache:
            continue
        rec = resolve_market(jc, mid)
        if rec is not None:
            cache[mid] = rec
    save_resolutions(cache, path)
    return cache


def y_of(rec: dict, resolutions: dict) -> Optional[int]:
    """y=1 when the snapshot's outcome market settled YES, 0 on NO, else None."""
    r = resolutions.get(rec.get("marketId") or "")
    if not isinstance(r, dict):
        return None
    result = r.get("result")
    if result == "yes":
        return 1
    if result == "no":
        return 0
    return None  # null / cancelled / unknown — never guessed


def build_records(snapshots: list, resolutions: dict) -> dict:
    """Split snapshots into scored / pending records.

    A record is scoreable when it has a probability in [0,1], a resolution
    with result in ("yes","no"), and a derivable close time in the past.
    Records missing the reference quote are still scored for the model but
    excluded from the quote baseline (counted separately).
    """
    scored, pending, no_quote = [], 0, 0
    for rec in snapshots:
        y = y_of(rec, resolutions)
        p = rec.get("fair_yes")
        if y is None:
            if rec.get("fair_yes") is not None:
                pending += 1
            continue
        if not isinstance(p, (int, float)) or not (0.0 <= float(p) <= 1.0):
            continue  # invalid probability — excluded, never clipped into truth
        close_ts = close_time_of(rec)
        snap_ts = parse_ts(rec.get("ts"))
        # look-ahead guard: the outcome may only be known after close
        if close_ts is None or snap_ts is None or snap_ts > close_ts:
            continue
        q = rec.get("market_yes")
        has_q = isinstance(q, (int, float)) and 0.0 <= float(q) <= 1.0
        if not has_q:
            no_quote += 1
        scored.append({
            "marketId": rec.get("marketId"),
            "outcome": rec.get("outcome"),
            "duration_s": rec.get("duration_s"),
            "ts": rec.get("ts"),
            "closeTime": close_ts,
            "p": float(p),
            "q": float(q) if has_q else None,
            "y": y,
            "model": rec.get("model"),
            "model_version": rec.get("model_version"),
        })
    return {"scored": scored, "pending_fair": pending, "no_quote": no_quote}


def brier(p: float, y: int) -> float:
    return (float(p) - float(y)) ** 2


def log_loss(p: float, y: int) -> float:
    pc = min(max(float(p), EPS), 1.0 - EPS)
    return -(float(y) * math.log(pc) + (1 - float(y)) * math.log(1.0 - pc))


def calibration_bins(pairs, n_bins: int = 5) -> list:
    """Equal-width reliability bins over p in [0,1] with counts.

    Each bin reports n, mean predicted p and observed frequency; bins with
    no observations are kept (n=0) so the table shape is stable. The counts
    are the honest size disclosure the spec asks for — small n bins must not
    be read as calibrated.
    """
    edges = [i / n_bins for i in range(n_bins)] + [1.0]
    bins = []
    for i in range(n_bins):
        lo, hi = edges[i], edges[i + 1]
        members = [(p, y) for p, y in pairs
                   if (lo <= p < hi) or (i == n_bins - 1 and p == 1.0 and hi == 1.0)]
        n = len(members)
        bins.append({
            "bin": f"{lo:.1f}-{hi:.1f}",
            "n": n,
            "mean_pred": round(sum(p for p, _ in members) / n, 4) if n else None,
            "observed_freq": round(sum(y for _, y in members) / n, 4) if n else None,
        })
    return bins


def _metrics(pairs):
    if not pairs:
        return None
    n = len(pairs)
    return {
        "n": n,
        "brier": round(sum(brier(p, y) for p, y in pairs) / n, 4),
        "log_loss": round(sum(log_loss(p, y) for p, y in pairs) / n, 4),
    }


def evaluate(records: list, min_n: int = DEFAULT_MIN_N) -> dict:
    """Compute the metric set on resolved records, with baselines.

    records: output of build_records()['scored'] (p, q, y, duration_s...).
    Every metric is either computed on its own valid subset (with n) or
    reported as None with an `insufficient sample` marker when n < min_n.
    """
    q_ok = [r for r in records if r.get("q") is not None]

    def block(subset, key="p"):
        n = len(subset)
        if n < min_n:
            return {"n": n, "status": f"insufficient sample (n={n} < min_n={min_n})",
                    "brier": None, "log_loss": None}
        m = _metrics([(r[key], r["y"]) for r in subset])
        return {
            "n": n,
            "status": "ok",
            "brier": m["brier"],
            "log_loss": m["log_loss"],
        }

    horizons = {}
    for dur in sorted({r.get("duration_s") for r in records if r.get("duration_s")}):
        horizons[str(dur)] = block([r for r in records if r.get("duration_s") == dur])

    # v0.4.0: the watch log now mixes model families ("updown" 5m/15m
    # windows and "gbm" strike ladders). The aggregate block pools them;
    # the by_model split keeps each family's numbers separately readable —
    # pooling two models into one Brier number without showing the split
    # would be a methodology bug.
    models: dict = {}

    def _model_of(r) -> str:
        # pre-v0.4.0 snapshots carry no model field; every snapshot before
        # the GBM wiring was an up/down window row, so they default to
        # "updown" instead of silently disappearing from the split
        return str(r.get("model") or "updown")

    for mdl in sorted({_model_of(r) for r in records}):
        models[mdl] = block([r for r in records if _model_of(r) == mdl])
    if not models:
        models["updown"] = {"n": 0, "status": "no resolved records", "brier": None, "log_loss": None}

    report = {
        "model_fair": block(records, "p"),
        "baseline_market_quote": block(q_ok, "q") if q_ok else {
            "n": 0, "status": "no usable reference quote", "brier": None, "log_loss": None},
        "baseline_constant_0.5": block([{"p": 0.5, "y": r["y"]} for r in records], "p"),
        "by_horizon_s": horizons,
        "by_model": models,
        "calibration_model": calibration_bins([(r["p"], r["y"]) for r in records]),
        "calibration_market_quote": calibration_bins(
            [(r["q"], r["y"]) for r in q_ok]) if q_ok else [],
    }
    return report


def render(report: dict, records: list, pending: int, resolutions_meta: dict) -> str:
    """Markdown rendering — N, period, criteria, source; no win rates."""
    lines = [
        "# perpmarket evaluation — resolved outcomes only",
        "",
        f"*Generated {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}.*",
        "",
        "## Inclusion criteria",
        "",
        "- Snapshot from the watch log with `fair_yes` in [0, 1] (invalid probabilities excluded, never clipped).",
        "- Market result retrieved from Jupiter `GET /markets/{id}`: `result` in (yes, no); null/unknown stays unresolved and is never scored.",
        "- No look-ahead: prediction timestamp ≤ closeTime; outcomes only after close.",
        f"- Reference quote: `buyYesPriceUsd` captured at prediction time. Records without it: {report['baseline_market_quote'].get('n', 0)} scored for the model but excluded from the quote baseline.",
        "",
        "## Sample",
        "",
        f"- Scored records: {len(records)}; pending (fair computed, market not yet settled): {pending}.",
    ]
    tss = sorted(r["ts"] for r in records if r.get("ts"))
    if tss:
        lines.append(f"- Prediction period: {tss[0]} … {tss[-1]} (UTC).")
    if resolutions_meta.get("source"):
        lines.append(f"- Resolution source: {resolutions_meta['source']}.")
        lines.append(f"- Resolution checks: {resolutions_meta.get('checked', 'n/a')}.")
    lines += [
        "",
        "## Metrics (Brier ↓ / Log Loss ↓ — lower is better)",
        "",
        "| Series | n | Brier | Log Loss | Status |",
        "| --- | --- | --- | --- | --- |",
    ]

    def row(name, blk):
        return (f"| {name} | {blk.get('n', 0)} | {blk.get('brier') if blk.get('brier') is not None else '—'} | "
                f"{blk.get('log_loss') if blk.get('log_loss') is not None else '—'} | {blk.get('status')} |")

    lines.append(row("model fair", report["model_fair"]))
    lines.append(row("baseline: market quote at prediction time", report["baseline_market_quote"]))
    lines.append(row("baseline: constant 0.5", report["baseline_constant_0.5"]))
    for dur, blk in report["by_horizon_s"].items():
        lines.append(row(f"model fair, {dur}s horizon", blk))
    for mdl, blk in report.get("by_model", {}).items():
        lines.append(row(f"model fair, {mdl}", blk))
    if report["model_fair"]["status"] != "ok":
        lines += [
            "",
            "**Insufficient sample — metric values are intentionally withheld.** "
            "They will be printed once the resolved set reaches min_n; until then "
            "the watch log keeps accumulating snapshots and the numbers below stay hidden.",
        ]
    lines += [
        "",
        "## Calibration (reliability bins, model fair)",
        "",
        "| Predicted p | n | mean pred | observed freq |",
        "| --- | --- | --- | --- |",
    ]
    for b in report["calibration_model"]:
        lines.append(
            f"| {b['bin']} | {b['n']} | {b['mean_pred'] if b['mean_pred'] is not None else '—'} | "
            f"{b['observed_freq'] if b['observed_freq'] is not None else '—'} |"
        )
    lines += [
        "",
        "## Limitations",
        "",
        "- Resolved outcomes come from the same provider that runs the market; a disputed resolution would be invisible here.",
        "- Multiple snapshots of the same market are correlated; N counts records, not independent markets.",
        "- Small samples make calibration bins descriptive, not statistical claims.",
        "- No win rates or profit figures are produced anywhere in this report by design.",
        "",
        "Data: Jupiter Prediction API (markets + results), snapshots from reports/watch_log.txt.",
        "",
    ]
    return "\n".join(lines)


def do_eval(args) -> int:
    from . import jup as jupmod

    snapshots = load_snapshots(args.log)
    if not snapshots:
        print(f"no snapshots found in {args.log}")
        return 1
    resolutions = load_resolutions(args.resolutions)
    market_ids = sorted({r.get("marketId") for r in snapshots if r.get("marketId")})
    checked_before = len(resolutions)
    if args.resolve:
        jc = jupmod.JupClient.from_env()
        resolutions = resolve_all(
            jc, market_ids, resolutions, budget_s=args.resolve_budget,
            path=args.resolutions,
        )
    built = build_records(snapshots, resolutions)
    report = evaluate(built["scored"], min_n=args.min_n)
    meta = {
        "source": "Jupiter Prediction API GET /markets/{id} (status/result)",
        "checked": f"{checked_before} cached → {len(resolutions)} cached",
    }
    text = render(report, built["scored"], built["pending_fair"], meta)
    print(text)
    if args.json_out:
        payload = {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "min_n": args.min_n,
            "records": built["scored"],
            "pending_fair": built["pending_fair"],
            "no_quote": built["no_quote"],
            "report": report,
            "resolution_source": meta["source"],
        }
        os.makedirs(os.path.dirname(args.json_out) or ".", exist_ok=True)
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=1)
        print(f"JSON records: {args.json_out}")
    return 0
