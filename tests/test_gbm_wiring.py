"""Offline tests for the v0.4.0 GBM strike-ladder wiring (no network, no keys).

Live shape verified 2026-12-07 against api.jup.ag/prediction/v1:
- GET /events?category=crypto&tag=hit-price returns the strike-style series
  ("What price will Bitcoin hit on December 6?" etc.); the daily event is
  NOT returned by filter=live.
- Its markets are threshold ladders: title '↑ 48,000' / '↓ 43,000' (USD,
  comma-grouped), status open/closed, result null until settled,
  buyYesPriceUsd in micro-USD, per-market closeTime (epoch seconds).
- Resolution rule (rulesPrimary): YES iff ANY Binance 1-minute candle High
  (resp. Low) crosses the titled price during the day — a TOUCH, so the
  terminal-crossing GBM fair is a documented conservative lower bound.

Run: python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from unittest import mock

from perpmarket import cg as cgmod
from perpmarket import eval as ev
from perpmarket import fair
from perpmarket import jup as jupmod
from perpmarket import screen as scr


class FakeCG:
    """Duck-typed CoinGeckoClient: deterministic series + spot, no network."""

    def __init__(self):
        self.log = []

    def five_min_series(self, coin_id, days=1):
        return [[i * 300000, 100.0 + i] for i in range(20)]

    def spot(self, coin_id):
        return 100.0

    def last_series_price(self, series):
        return 100.0


class CountingCG(FakeCG):
    """Counts market_chart calls — proves the coin cache is shared.

    Timestamps are realistic (ending ~now) so the 5-minute window under
    test has actually opened and the freshness check can pass.
    """

    def __init__(self):
        super().__init__()
        self.series_calls = []

    def five_min_series(self, coin_id, days=1):
        self.series_calls.append(coin_id)
        now_ms = int(time.time() * 1000)
        return [[now_ms - (19 - i) * 300000, 100.0 + i] for i in range(20)]


class FlatCG(FakeCG):
    """Constant price series -> zero realized volatility."""

    def five_min_series(self, coin_id, days=1):
        return [[i * 300000, 100.0] for i in range(20)]

    def spot(self, coin_id):
        return 100.0


def make_event(close_in_s=400):
    """One live-style Up/Down event (the 5m/15m screener's input)."""
    close_ts = time.time() + close_in_s
    return {
        "eventId": "ev-updown",
        "metadata": {"title": "Bitcoin Up or Down - December 7", "slug": "btc-updown-5m-1"},
        "tags": ["crypto", "5m"],
        "volume24hr": "60000000",
        "markets": [
            {"marketId": "mkt-up", "title": "Up", "closeTime": close_ts,
             "pricing": {"buyYesPriceUsd": 500000}},
            {"marketId": "mkt-down", "title": "Down", "closeTime": close_ts,
             "pricing": {"buyYesPriceUsd": 400000}},
        ],
    }


def make_strike_event(markets, title="What price will Bitcoin hit on December 6?",
                      close_in_s=7200.0, event_id="POLY-1515243"):
    """Live-shape strike event: threshold ladder, open markets, epoch close."""
    close = time.time() + close_in_s
    return {
        "eventId": event_id,
        "isActive": True,
        "isLive": False,
        "category": "crypto",
        "tags": ["crypto", "crypto-prices", "recurring", "hide-from-new",
                 "bitcoin", "daily", "today", "hit-price"],
        "metadata": {"slug": "what-price-will-bitcoin-hit-on-december-6-2026",
                     "title": title, "closeTime": "2026-12-07T05:00:00Z"},
        "volume24hr": "688585000000",
        "markets": [
            {"marketId": mid, "title": t, "status": status, "result": None,
             "closeTime": close, "pricing": {"buyYesPriceUsd": quote}}
            for mid, t, quote, status in markets
        ],
    }


def ladder():
    """Three open markets mirroring the verified daily ladder near spot."""
    return [
        ("POLY-7625568", "↑ 105", 30000, "open"),
        ("POLY-7625573", "↓ 95", 40000, "open"),
        ("POLY-7625567", "↑ 106", 20000, "open"),
    ]


class FairAnnualizationTests(unittest.TestCase):
    def test_annualize_scales_sigma_by_sqrt_units(self):
        sigma_a, drift_a = fair.annualize_stats(0.003, 0.0002)
        self.assertAlmostEqual(sigma_a, 0.003 * fair.UNITS_PER_YEAR ** 0.5, places=12)
        self.assertAlmostEqual(drift_a, 0.0002 * fair.UNITS_PER_YEAR, places=12)
        # sanity: 5-min sigma ~0.3% must annualize to a plausible ~tens of %
        self.assertGreater(sigma_a, 0.5)
        self.assertLess(sigma_a, 2.0)

    def test_annualize_rejects_missing_or_nonpositive_sigma(self):
        self.assertIsNone(fair.annualize_stats(None, 0.0))
        self.assertIsNone(fair.annualize_stats(0.0, 0.0))
        self.assertIsNone(fair.annualize_stats(-0.1, 0.0))

    def test_years_from_seconds(self):
        self.assertAlmostEqual(fair.years_from_seconds(fair.SECONDS_PER_YEAR), 1.0, places=12)
        self.assertAlmostEqual(fair.years_from_seconds(3600.0), 3600.0 / fair.SECONDS_PER_YEAR, places=15)
        self.assertIsNone(fair.years_from_seconds(0))
        self.assertIsNone(fair.years_from_seconds(-5))
        self.assertIsNone(fair.years_from_seconds(None))

    def test_gbm_monotonic_in_strike_and_drift(self):
        p_low = fair.gbm_probability(100.0, 95.0, 1.0, 0.3)
        p_high = fair.gbm_probability(100.0, 105.0, 1.0, 0.3)
        self.assertGreater(p_low, p_high)
        # positive drift (r) raises the terminal-crossing probability
        self.assertGreater(fair.gbm_probability(100.0, 100.0, 1.0, 0.3, r=0.05),
                           fair.gbm_probability(100.0, 100.0, 1.0, 0.3, r=0.0))


class StrikeParseTests(unittest.TestCase):
    def test_threshold_titles_parse(self):
        self.assertEqual(scr.parse_threshold_title("↑ 48,000"), ("up", 48000.0))
        self.assertEqual(scr.parse_threshold_title("↓ 43,000"), ("down", 43000.0))
        self.assertEqual(scr.parse_threshold_title("↑ 1,250.5"), ("up", 1250.5))
        self.assertEqual(scr.parse_threshold_title("↑ 105"), ("up", 105.0))

    def test_non_threshold_titles_rejected(self):
        for bad in ("Up", "Down", "", None, "↑ abc", "↑", "↑ 0", "↑ -5",
                    "↑", "down 43,000", "↑ 12,000 extra"):
            self.assertIsNone(scr.parse_threshold_title(bad), f"{bad!r} must not parse")

    def test_strike_coin_name_extraction(self):
        self.assertEqual(scr.strike_coin_name("What price will Bitcoin hit on December 6?"), "Bitcoin")
        self.assertEqual(scr.strike_coin_name("When will Bitcoin hit $150k?"), "Bitcoin")
        self.assertEqual(scr.strike_coin_name("What price will Ethereum hit in 2026?"), "Ethereum")
        # extraction is honest even when the coin will not map
        self.assertEqual(scr.strike_coin_name("Will Bitcoin Dominance hit 70% before 2027?"),
                         "Bitcoin Dominance")
        self.assertIsNone(scr.strike_coin_name("Counter-Strike: Voca vs Overtake (BO3)"))
        self.assertIsNone(scr.strike_coin_name("Bitcoin Up or Down - December 7"))


class StrikeScreenTests(unittest.TestCase):
    def _rows(self, events, cgc=None, **kw):
        return scr.screen_strike(events, cgc or FakeCG(), **kw)

    def test_strike_rows_are_priced_with_gbm(self):
        close_in_s = 7200.0
        rows, _ = self._rows([make_strike_event(ladder(), close_in_s=close_in_s)])
        self.assertEqual(len(rows), 3)
        stats = cgmod.five_min_stats(FakeCG().five_min_series("bitcoin"))
        sigma_a, drift_a = fair.annualize_stats(stats["std_ret"], stats["mean_ret"])
        years = fair.years_from_seconds(close_in_s)
        up = next(r for r in rows if r.outcome == "↑ 105")
        down = next(r for r in rows if r.outcome == "↓ 95")
        self.assertEqual(up.model, "gbm")
        self.assertEqual(down.model, "gbm")
        self.assertIsNone(up.duration_s)
        expected_up = fair.gbm_probability(100.0, 105.0, years, sigma_a, r=0.0)
        expected_down = 1.0 - fair.gbm_probability(100.0, 95.0, years, sigma_a, r=0.0)
        self.assertAlmostEqual(up.fair_yes, expected_up, places=9)
        self.assertAlmostEqual(down.fair_yes, expected_down, places=9)
        self.assertAlmostEqual(up.edge, expected_up - 0.03, places=9)
        self.assertAlmostEqual(down.edge, expected_down - 0.04, places=9)
        self.assertEqual(up.market_id, "POLY-7625568")
        self.assertEqual(down.market_id, "POLY-7625573")

    def test_inputs_carry_attribution_and_model_basis(self):
        rows, _ = self._rows([make_strike_event(ladder())])
        up = next(r for r in rows if r.outcome == "↑ 105")
        self.assertEqual(up.inputs["coin_id"], "bitcoin")
        self.assertEqual(up.inputs["strike"], 105.0)
        self.assertEqual(up.inputs["direction"], "up")
        self.assertEqual(up.inputs["spot_source"], "simple/price")
        self.assertIn("sigma_annual", up.inputs)
        self.assertEqual(up.inputs["r_annual"], 0.0)  # drift never extrapolated
        self.assertIn("drift5m_source", up.inputs)
        self.assertIn("years", up.inputs)
        # the touch-vs-terminal honesty note is part of the record
        self.assertIn("terminal", up.inputs["model_basis"])
        self.assertIn("touch", up.inputs["model_basis"])
        self.assertIn("lower bound", up.inputs["model_basis"])

    def test_snapshot_schema2_marks_gbm(self):
        rows, _ = self._rows([make_strike_event(ladder())])
        snap = rows[0].as_snapshot()
        self.assertEqual(snap["schema"], 2)
        self.assertEqual(snap["model"], "gbm")
        self.assertEqual(snap["outcome"], rows[0].outcome)
        self.assertIn("closeTime", snap)
        self.assertNotIn("liquidity", json.dumps(snap).lower())

    def test_unmapped_coin_gets_explicit_note_not_a_guess(self):
        ev_dom = make_strike_event(
            [("POLY-9999999", "↑ 70", 10000, "open")],
            title="Will Bitcoin Dominance hit 70% before 2027?",
            event_id="POLY-133745",
        )
        rows, _ = self._rows([ev_dom])
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertIsNone(r.fair_yes)
        self.assertEqual(r.model, "none")
        self.assertEqual(r.note, "no coin map for fair value")

    def test_closed_and_resolved_markets_produce_no_rows(self):
        ev_mix = make_strike_event([
            ("POLY-7625568", "↑ 105", 30000, "open"),
            ("POLY-7625570", "↑ 46,000", 0, "closed"),   # settled yes, quote 0
            ("POLY-7625571", "↑ 45,000", 5000, "open"),  # but result=yes set
        ])
        ev_mix["markets"][2]["result"] = "yes"
        rows, _ = self._rows([ev_mix])
        mids = [r.market_id for r in rows]
        self.assertEqual(mids, ["POLY-7625568"])

    def test_min_remaining_skips_short_windows(self):
        rows, _ = self._rows([make_strike_event(ladder(), close_in_s=100.0)])
        self.assertEqual(len(rows), 3)
        for r in rows:
            self.assertIsNone(r.fair_yes)
            self.assertIn("<180s", r.note)

    def test_budget_exceeded_defers_with_null_fair(self):
        t0 = time.monotonic() - 100.0  # budget already spent (deadline 40)
        rows, coin_cache = scr.screen_strike(
            [make_strike_event(ladder())], FakeCG(), cg_deadline_s=40.0, t0=t0)
        self.assertEqual(len(rows), 3)
        for r in rows:
            self.assertIsNone(r.fair_yes)
            self.assertIn("deferred", r.note)

    def test_zero_volatility_reports_honest_note(self):
        rows, _ = self._rows([make_strike_event(ladder())], cgc=FlatCG())
        for r in rows:
            self.assertIsNone(r.fair_yes)
            self.assertIn("volatility", r.note)

    def test_missing_close_time_does_not_crash(self):
        ev_bad = make_strike_event([("POLY-1", "↑ 105", 30000, "open")])
        del ev_bad["markets"][0]["closeTime"]
        rows, _ = self._rows([ev_bad])
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0].fair_yes)
        self.assertIn("closeTime", rows[0].note)

    def test_strike_limit_caps_rows(self):
        rows, _ = self._rows([make_strike_event(ladder())], limit=2)
        self.assertEqual(len(rows), 2)

    def test_coin_cache_shared_with_updown_screen(self):
        cgc = CountingCG()
        shared = {}
        # window opened 200s ago (remaining 200 > min_remaining 180): the
        # cached series covers the window-open price, so the Down market
        # and the strike screener must reuse the same fetch
        scr.screen([make_event(200)], cgc, limit=2, cache=shared)
        self.assertEqual(cgc.series_calls, ["bitcoin"])
        scr.screen_strike([make_strike_event(ladder())], cgc, cache=shared)
        # same coin: the second screener path must reuse the cached series
        self.assertEqual(cgc.series_calls, ["bitcoin"])

    def test_updown_screen_ignores_strike_markets(self):
        """The 5m/15m screener must not silently price threshold titles."""
        mixed = make_event(400)
        mixed["markets"].append(
            {"marketId": "mkt-thr", "title": "↑ 105", "closeTime": time.time() + 400,
             "pricing": {"buyYesPriceUsd": 30000}})
        rows, _ = scr.screen([mixed], FakeCG(), limit=6)
        self.assertNotIn("mkt-thr", [r.market_id for r in rows])
        self.assertEqual({r.model for r in rows}, {"updown"})


class JupStrikeEventsTests(unittest.TestCase):
    def test_strike_events_use_verified_filter(self):
        resp = mock.Mock()
        resp.status_code = 200
        resp.json.return_value = {"data": [{"eventId": "POLY-1515243"}]}
        captured = {}

        def fake_get(url, params=None, headers=None, timeout=None):
            captured["url"] = url
            captured["params"] = params
            return resp

        with mock.patch.object(jupmod.requests, "get", side_effect=fake_get):
            client = jupmod.JupClient(min_interval=0.0)
            data = client.strike_events()
        self.assertEqual(data, [{"eventId": "POLY-1515243"}])
        self.assertEqual(captured["params"], {"category": "crypto", "tag": "hit-price"})
        self.assertNotIn("filter", captured["params"])


class CollectMergeTests(unittest.TestCase):
    def _patch_env(self, jup_instance, cgc_instance):
        return [
            mock.patch.object(jupmod.JupClient, "from_env", classmethod(
                lambda cls: jup_instance)),
            mock.patch.object(cgmod.CoinGeckoClient, "from_env",
                              staticmethod(lambda *a, **k: cgc_instance)),
            mock.patch.object(cgmod, "load_cache", lambda p: {}),
            mock.patch.object(cgmod, "save_cache", lambda p, c: None),
        ]

    def test_collect_merges_updown_and_strike_rows(self):
        from perpmarket import cli

        class FakeJup:
            def live_crypto_events(self, include_markets=True):
                return [make_event(400)]

            def strike_events(self):
                return [make_strike_event(ladder())]

        patches = self._patch_env(FakeJup(), FakeCG())
        with patches[0], patches[1], patches[2], patches[3]:
            rows, coin_cache, jc, cgc, strike_note = cli._collect(6, 180.0)
        self.assertEqual(strike_note, "")
        models = {r.model for r in rows}
        self.assertIn("updown", models)
        self.assertIn("gbm", models)
        self.assertEqual([r.market_id for r in rows if r.model == "gbm"],
                         ["POLY-7625568", "POLY-7625573", "POLY-7625567"])

    def test_collect_survives_missing_strike_events(self):
        from perpmarket import cli

        class FakeJupNoStrike:
            def live_crypto_events(self, include_markets=True):
                return [make_event(400)]
            # no strike_events method at all

        patches = self._patch_env(FakeJupNoStrike(), FakeCG())
        with patches[0], patches[1], patches[2], patches[3]:
            rows, _, _, _, strike_note = cli._collect(6, 180.0)
        self.assertTrue(rows)
        self.assertEqual({r.model for r in rows}, {"updown"})
        self.assertTrue(strike_note.startswith("strike events unavailable"))


class EvalByModelTests(unittest.TestCase):
    def _rec(self, i, model, fair=0.7):
        return {
            "marketId": f"M-{model}-{i}", "outcome": "Up", "duration_s": 300,
            "ts": "2026-12-06T17:50:09Z", "closeTime": 1796580000.0,
            "p": fair, "q": 0.4, "y": 1 if fair > 0.5 else 0,
            "model": model, "model_version": "0.4.0",
        }

    def test_by_model_split(self):
        recs = [self._rec(i, "updown") for i in range(20)] + \
               [self._rec(i, "gbm", fair=0.9) for i in range(20)]
        rep = ev.evaluate(recs, min_n=20)
        self.assertEqual(rep["by_model"]["updown"]["n"], 20)
        self.assertEqual(rep["by_model"]["gbm"]["n"], 20)
        self.assertIsNotNone(rep["by_model"]["gbm"]["brier"])
        # gbm synthetic: p=0.9/y=1 -> brier 0.01
        self.assertAlmostEqual(rep["by_model"]["gbm"]["brier"], 0.01, places=6)

    def test_by_model_insufficient_stays_silent(self):
        recs = [self._rec(i, "updown") for i in range(20)] + [self._rec(0, "gbm")]
        rep = ev.evaluate(recs, min_n=20)
        self.assertEqual(rep["by_model"]["gbm"]["status"],
                         "insufficient sample (n=1 < min_n=20)")
        self.assertIsNone(rep["by_model"]["gbm"]["brier"])

    def test_by_model_pure_v030_records_default_to_updown(self):
        # pre-v0.4.0 snapshots carry no "model" field; they were all up/down
        # rows and must default into the updown family instead of silently
        # vanishing from the split
        recs = [{"marketId": f"M-{i}", "outcome": "Up", "duration_s": 300,
                 "ts": "2026-12-06T17:50:09Z", "closeTime": 1796580000.0,
                 "p": 0.7, "q": 0.4, "y": 1} for i in range(20)]
        rep = ev.evaluate(recs, min_n=20)
        self.assertEqual(rep["by_model"]["updown"]["n"], 20)
        self.assertNotIn("gbm", rep["by_model"])
        # empty records keep an explicit placeholder block
        empty = ev.evaluate([], min_n=20)
        self.assertEqual(empty["by_model"]["updown"]["status"], "no resolved records")

    def test_render_lists_models(self):
        recs = [self._rec(i, "updown") for i in range(20)] + \
               [self._rec(i, "gbm", fair=0.9) for i in range(20)]
        rep = ev.evaluate(recs, min_n=20)
        text = ev.render(rep, recs, 0, {"source": "s", "checked": "c"})
        self.assertIn("model fair, gbm", text)
        self.assertIn("model fair, updown", text)

    def test_gbm_snapshot_flows_through_build_records(self):
        rows, _ = scr.screen_strike([make_strike_event(ladder())], FakeCG())
        snaps = [r.as_snapshot() for r in rows]
        res = {r.market_id: {"status": "closed", "result": "yes"} for r in rows}
        built = ev.build_records(snaps, res)
        self.assertEqual(len(built["scored"]), len(rows))
        self.assertEqual({r["model"] for r in built["scored"]}, {"gbm"})


class ScanReportModelColumnTests(unittest.TestCase):
    def test_scan_report_shows_model_and_gbm_note(self):
        from perpmarket import cli

        ud_rows, _ = scr.screen([make_event(400)], FakeCG(), limit=2)
        st_rows, _ = scr.screen_strike([make_strike_event(ladder())], FakeCG())
        rows = ud_rows + st_rows
        out_dir = tempfile.mkdtemp()
        fake_jc = type("FakeJupLog", (), {"log": []})()
        with mock.patch.object(cli, "_collect",
                               lambda *a, **k: (rows, {}, fake_jc, FakeCG(), "")):
            rc = cli.main(["scan", "--top", "8", "--out", out_dir,
                           "--book-limit", "0", "--book-budget", "0.0"])
        self.assertEqual(rc, 0)
        files = os.listdir(out_dir)
        self.assertEqual(len(files), 1)
        with open(os.path.join(out_dir, files[0]), encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("| Model |", text)
        self.assertIn("| updown |", text)
        self.assertIn("| gbm |", text)
        self.assertIn("terminal-crossing", text)
        self.assertIn("lower bound", text)


if __name__ == "__main__":
    unittest.main()
