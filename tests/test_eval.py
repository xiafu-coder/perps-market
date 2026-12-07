"""Offline tests for the resolved-outcome evaluation pipeline.

Run: python -m unittest discover -s tests -v   (no network, no API key)
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest

from perpmarket import eval as ev


def snap(market_id="M1", outcome="Up", fair=0.6, quote=0.4, remaining=100.0,
         duration=300, ts=None, close=None):
    ts = ts or "2026-12-06T17:50:09Z"
    return {
        "schema": 2,
        "ts": ts,
        "kind": "snapshot",
        "marketId": market_id,
        "event": "Bitcoin Up or Down - December 6",
        "outcome": outcome,
        "duration_s": duration,
        "remaining_s": remaining,
        "closeTime": close if close is not None else 1796580000.0,
        "reference_quote": "buyYesPriceUsd (Jupiter YES buy quote, micro-USD -> USD)",
        "market_yes": quote,
        "fair_yes": fair,
        "edge": (fair - quote) if (fair is not None and quote is not None) else None,
        "volume24h": 435000000,
        "model": "updown",
        "model_version": "0.3.0",
        "note": "",
        "book": None,
        "book_note": "",
        "inputs": {},
    }


RES = {"M1": {"status": "closed", "result": "yes", "source": "GET /markets/M1",
              "checked_at": "2026-12-07T00:00:00Z"},
       "M2": {"status": "closed", "result": "no", "source": "GET /markets/M2",
              "checked_at": "2026-12-07T00:00:00Z"},
       "M3": {"status": "closed", "result": None, "source": "GET /markets/M3",
              "checked_at": "2026-12-07T00:00:00Z"}}


class MetricTests(unittest.TestCase):
    def test_brier_known_values(self):
        self.assertAlmostEqual(ev.brier(0.7, 1), 0.09, places=9)
        self.assertAlmostEqual(ev.brier(0.5, 1), 0.25, places=9)
        self.assertAlmostEqual(ev.brier(0.0, 0), 0.0, places=9)
        self.assertAlmostEqual(ev.brier(1.0, 0), 1.0, places=9)

    def test_log_loss_known_values(self):
        self.assertAlmostEqual(ev.log_loss(0.5, 1), 0.693147, places=5)
        # clipping prevents both infinity and exact-zero on confident predictions
        self.assertLess(ev.log_loss(1.0, 1), 1e-4)
        self.assertAlmostEqual(ev.log_loss(0.0, 1), 13.815511, places=4)
        self.assertAlmostEqual(ev.log_loss(0.9, 0), 2.302585, places=4)


class YMappingTests(unittest.TestCase):
    def test_yes_no_mapping(self):
        self.assertEqual(ev.y_of(snap("M1"), RES), 1)
        self.assertEqual(ev.y_of(snap("M2"), RES), 0)

    def test_unresolved_stays_unresolved(self):
        self.assertIsNone(ev.y_of(snap("M3"), RES))          # result null
        self.assertIsNone(ev.y_of(snap("M9"), RES))          # not cached
        self.assertIsNone(ev.y_of(snap(), {}))               # no cache at all

    def test_unknown_result_string_never_guessed(self):
        res = {"M1": {"status": "closed", "result": "50-50"}}
        self.assertIsNone(ev.y_of(snap("M1"), res))


class BuildRecordsTests(unittest.TestCase):
    def test_resolved_only_enter_scoring(self):
        snapshots = [snap("M1"), snap("M2"), snap("M3"), snap("M9")]
        built = ev.build_records(snapshots, RES)
        self.assertEqual(len(built["scored"]), 2)      # only M1/M2 settled
        self.assertEqual(built["pending_fair"], 2)     # M3 null-result, M9 unknown

    def test_invalid_probabilities_excluded_not_clipped(self):
        snapshots = [snap("M1", fair=1.2), snap("M1", fair=-0.1), snap("M1", fair=None)]
        built = ev.build_records(snapshots, RES)
        self.assertEqual(built["scored"], [])

    def test_lookahead_guard(self):
        # prediction stamped AFTER closeTime -> excluded
        s = snap("M1", ts="2026-12-06T20:00:00Z", close=1796579400.0)
        built = ev.build_records([s], RES)
        self.assertEqual(built["scored"], [])
        # schema-1 record without closeTime derives it from ts + remaining_s
        s1 = snap("M1")
        del s1["closeTime"]
        s1["schema"] = 1
        built = ev.build_records([s1], RES)
        self.assertEqual(len(built["scored"]), 1)

    def test_missing_quote_counts_separately(self):
        snapshots = [snap("M1", quote=None), snap("M2")]
        built = ev.build_records(snapshots, RES)
        self.assertEqual(len(built["scored"]), 2)
        self.assertEqual(built["no_quote"], 1)


class CalibrationTests(unittest.TestCase):
    def test_bins_shape_and_counts(self):
        pairs = [(0.05, 0), (0.15, 1), (0.35, 1), (0.55, 0), (0.75, 1), (0.95, 1), (1.0, 1)]
        bins = ev.calibration_bins(pairs, n_bins=5)
        self.assertEqual([b["n"] for b in bins], [2, 1, 1, 1, 2])
        self.assertEqual(sum(b["n"] for b in bins), len(pairs))
        self.assertEqual(bins[0]["mean_pred"], 0.1)
        self.assertEqual(bins[0]["observed_freq"], 0.5)
        # p == 1.0 lands in the last bin, not overflowed
        self.assertEqual(bins[4]["n"], 2)

    def test_empty_bins_reported_with_zero_n(self):
        bins = ev.calibration_bins([], n_bins=5)
        self.assertEqual(len(bins), 5)
        self.assertTrue(all(b["n"] == 0 for b in bins))


class EvaluateTests(unittest.TestCase):
    def _records(self, n=6):
        recs = []
        for i in range(n):
            fair = 0.3 if i % 2 else 0.7
            recs.append({
                "marketId": f"M{i}", "outcome": "Up", "duration_s": 300,
                "ts": "2026-12-06T17:50:09Z", "closeTime": 1796580000.0,
                "p": fair, "q": round(1 - fair, 2), "y": 1 if fair > 0.5 else 0,
                "model": "updown", "model_version": "0.3.0",
            })
        return recs

    def test_sufficient_sample_reports_metrics_and_baselines(self):
        rep = ev.evaluate(self._records(20), min_n=20)
        self.assertEqual(rep["model_fair"]["status"], "ok")
        self.assertIsNotNone(rep["model_fair"]["brier"])
        # synthetic model: p=0.7/y=1 and p=0.3/y=0 -> brier 0.09, log loss 0.3561
        self.assertAlmostEqual(rep["model_fair"]["brier"], 0.09, places=6)
        # market quote baseline is maximally wrong here: q=0.3/y=1, q=0.7/y=0
        self.assertAlmostEqual(rep["baseline_market_quote"]["brier"], 0.49, places=6)
        # constant-0.5 baseline: every (0.5 - y)^2 = 0.25
        self.assertAlmostEqual(rep["baseline_constant_0.5"]["brier"], 0.25, places=6)
        self.assertEqual(rep["by_horizon_s"]["300"]["n"], 20)

    def test_insufficient_sample_withholds_numbers(self):
        rep = ev.evaluate(self._records(3), min_n=20)
        self.assertEqual(rep["model_fair"]["status"], "insufficient sample (n=3 < min_n=20)")
        self.assertIsNone(rep["model_fair"]["brier"])
        self.assertIsNone(rep["model_fair"]["log_loss"])
        self.assertIsNone(rep["baseline_market_quote"]["brier"])
        # no metric values anywhere in the report structure
        self.assertNotIn("0.25", json.dumps(rep["baseline_constant_0.5"]))

    def test_empty_records_insufficient(self):
        rep = ev.evaluate([], min_n=20)
        self.assertEqual(rep["model_fair"]["n"], 0)

    def test_horizons_split(self):
        recs = self._records(4)
        recs[0]["duration_s"] = 900
        rep = ev.evaluate(recs, min_n=1)
        self.assertIn("300", rep["by_horizon_s"])
        self.assertIn("900", rep["by_horizon_s"])
        self.assertEqual(rep["by_horizon_s"]["900"]["n"], 1)


class LoadSnapshotsTests(unittest.TestCase):
    def test_mixed_log_lines(self):
        lines = [
            "[cron] ERROR - something went wrong",
            json.dumps(snap("M1")),
            json.dumps({"kind": "watch_summary", "status": "WATCH_OK"}),
            "not json at all",
            "",
            json.dumps(snap("M2")),
        ]
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
            fh.write("\n".join(lines))
            path = fh.name
        try:
            recs = ev.load_snapshots(path)
            self.assertEqual([r["marketId"] for r in recs], ["M1", "M2"])
        finally:
            os.unlink(path)

    def test_missing_file_is_empty_not_crash(self):
        self.assertEqual(ev.load_snapshots("/nonexistent/watch_log.txt"), [])


class ResolveAllTests(unittest.TestCase):
    def test_resolve_all_budgets_and_caches(self):
        class FakeJup:
            def __init__(self):
                self.calls = []

            def market(self, market_id):
                self.calls.append(market_id)
                return {"status": "closed", "result": "yes"}

        cache = {}
        jc = FakeJup()
        ev.resolve_all(jc, ["A", "B"], cache, budget_s=0.0, path=os.path.join(
            tempfile.mkdtemp(), "resolutions.json"))
        # zero budget -> no calls, cache untouched, file still written
        self.assertEqual(jc.calls, [])
        self.assertEqual(cache, {})

        ev.resolve_all(jc, ["A", "B"], cache, budget_s=30.0, path=os.path.join(
            tempfile.mkdtemp(), "resolutions.json"))
        self.assertEqual(sorted(cache.keys()), ["A", "B"])
        # second call with same ids: no refetch (cache hit)
        n_calls = len(jc.calls)
        ev.resolve_all(jc, ["A", "B"], cache, budget_s=30.0, path=os.path.join(
            tempfile.mkdtemp(), "resolutions.json"))
        self.assertEqual(len(jc.calls), n_calls)


if __name__ == "__main__":
    unittest.main()
