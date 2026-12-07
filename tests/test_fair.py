"""Offline tests for the fair-value models (no network, no keys).

Run: python -m unittest discover -s tests -v
"""

from __future__ import annotations

import time
import unittest

from perpmarket import cg as cgmod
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


class FairModelTests(unittest.TestCase):
    def test_up_probability_is_half_when_no_move_expected(self):
        # zero realized return, zero drift -> coin flip
        self.assertAlmostEqual(
            fair.up_probability(0.0, 100.0, 300.0, 0.01, 0.0), 0.5, places=6
        )

    def test_up_probability_monotonic_in_realized(self):
        p1 = fair.up_probability(0.0, 100.0, 300.0, 0.01, 0.0)
        p2 = fair.up_probability(0.01, 100.0, 300.0, 0.01, 0.0)
        self.assertGreater(p2, p1)

    def test_short_windows_are_skipped(self):
        self.assertIsNone(fair.up_probability(0.0, 100.0, 179.0, 0.01, 0.0))
        self.assertIsNone(fair.up_probability(0.0, 100.0, 0.0, 0.01, 0.0))

    def test_missing_inputs_return_none(self):
        self.assertIsNone(fair.up_probability(None, 100.0, 300.0, 0.01))
        self.assertIsNone(fair.up_probability(0.0, 100.0, 300.0, None))

    def test_gbm_sanity(self):
        # spot far above strike -> P close to 1; far below -> close to 0
        self.assertGreater(
            fair.gbm_probability(200.0, 100.0, 1.0, 0.3), 0.9
        )
        self.assertLess(
            fair.gbm_probability(50.0, 100.0, 1.0, 0.3), 0.1
        )
        self.assertIsNone(fair.gbm_probability(None, 100.0, 1.0, 0.3))


class DownComplementTests(unittest.TestCase):
    """Regression: Down's fair is exactly 1 − P(up) of the same window."""

    def _event(self, offset_s=600):
        close = time.time() + offset_s
        return {
            "eventId": "E1",
            "tags": ["crypto", "15m"],
            "metadata": {"title": "Bitcoin Up or Down - December 7"},
            "markets": [
                {"marketId": "M-up", "title": "Up", "closeTime": close,
                 "pricing": {"buyYesPriceUsd": 500000}},
                {"marketId": "M-down", "title": "Down", "closeTime": close,
                 "pricing": {"buyYesPriceUsd": 500000}},
            ],
        }

    def test_down_fair_is_complement_of_up(self):
        rows, _ = scr.screen([self._event()], FakeCG(), limit=4)
        up = next(r for r in rows if r.outcome == "Up")
        down = next(r for r in rows if r.outcome == "Down")
        self.assertIsNotNone(up.fair_yes)
        self.assertAlmostEqual(up.fair_yes + down.fair_yes, 1.0, places=9)

    def test_down_edge_uses_its_own_quote(self):
        # Down quoted at 0.4 -> down edge = (1 - p_up) - 0.4
        close = time.time() + 600
        ev = self._event()
        ev["markets"][1]["pricing"] = {"buyYesPriceUsd": 400000}
        rows, _ = scr.screen([ev], FakeCG(), limit=4)
        up = next(r for r in rows if r.outcome == "Up")
        down = next(r for r in rows if r.outcome == "Down")
        self.assertAlmostEqual(down.fair_yes - down.market_yes, down.edge, places=9)
        self.assertAlmostEqual(down.fair_yes, 1.0 - up.fair_yes, places=9)


class JupParseTests(unittest.TestCase):
    def test_micro_usd_price(self):
        self.assertAlmostEqual(
            jupmod.yes_price_usd({"pricing": {"buyYesPriceUsd": 850000}}), 0.85
        )
        self.assertIsNone(jupmod.yes_price_usd({"pricing": {"buyYesPriceUsd": 0}}))
        self.assertIsNone(jupmod.yes_price_usd({}))

    def test_orderbook_summary_implied_ask(self):
        book = {"yes": [[17, 100.0]], "no": [[92, 50.0]]}
        s = jupmod.orderbook_summary(book)
        self.assertEqual(s["yes_bid_cents"], 17)
        self.assertEqual(s["implied_yes_ask_cents"], 8)
        self.assertEqual(s["mid_cents"], 12.5)
        self.assertEqual(s["spread_cents"], -9)  # crossed book: raw, not fixed
        self.assertFalse(s["one_sided"])

    def test_orderbook_summary_one_sided_yes(self):
        s = jupmod.orderbook_summary({"yes": [[17, 100.0]], "no": []})
        self.assertEqual(s["yes_bid_cents"], 17)
        self.assertIsNone(s["implied_yes_ask_cents"])
        self.assertIsNone(s["mid_cents"])
        self.assertIsNone(s["spread_cents"])
        self.assertTrue(s["one_sided"])

    def test_orderbook_summary_one_sided_no(self):
        s = jupmod.orderbook_summary({"yes": [], "no": [[92, 50.0]]})
        self.assertIsNone(s["yes_bid_cents"])
        self.assertEqual(s["implied_yes_ask_cents"], 8)
        self.assertIsNone(s["mid_cents"])
        self.assertTrue(s["one_sided"])

    def test_orderbook_summary_empty_and_malformed(self):
        self.assertIsNone(jupmod.orderbook_summary(None))
        self.assertIsNone(jupmod.orderbook_summary({}))
        self.assertIsNone(jupmod.orderbook_summary({"yes": "junk", "no": "junk"}))
        # junk levels are dropped, the clean NO side still reports one-sided
        s = jupmod.orderbook_summary({"yes": [["x", 1], [None, 2]], "no": [[3, 3]]})
        self.assertIsNone(s["yes_bid_cents"])
        self.assertEqual(s["implied_yes_ask_cents"], 97)
        self.assertTrue(s["one_sided"])

    def test_depth_by_band(self):
        levels = [[5, 100.0], [12, 50.0], [30, 20.0], [60, 10.0], [80, 5.0], [105, 999]]
        d = jupmod.depth_by_band(levels)
        self.assertEqual(d["0-10c"], 100.0)
        self.assertEqual(d["10-25c"], 50.0)
        self.assertEqual(d["25-50c"], 20.0)
        self.assertEqual(d["50-75c"], 10.0)
        self.assertEqual(d["75-100c"], 5.0)  # 105c level dropped by _clean_levels


class ScreenTests(unittest.TestCase):
    def test_event_duration_from_tags(self):
        ev = {
            "eventId": "E1",
            "tags": ["crypto", "5m"],
            "metadata": {"title": "Bitcoin Up or Down - December 6, 12:45PM-12:50PM ET"},
            "markets": [{"marketId": "M1", "title": "Up", "closeTime": 1}],
        }
        parsed = scr.parse_event(ev)
        self.assertEqual(parsed["duration_s"], 300)
        self.assertEqual(scr.coin_name_from_title(parsed["title"]), "Bitcoin")

    def test_coin_map(self):
        self.assertEqual(cgmod.coin_id_for_name("Solana"), "solana")
        self.assertEqual(cgmod.coin_id_for_name("xrp"), "ripple")
        self.assertIsNone(cgmod.coin_id_for_name("SomethingElse"))

    def test_five_min_stats_needs_history(self):
        self.assertIsNone(cgmod.five_min_stats([[0, 100.0]] * 5))
        stats = cgmod.five_min_stats([[i * 300000, 100.0 + i] for i in range(30)])
        self.assertIsNotNone(stats)
        self.assertGreater(stats["std_ret"], 0.0)

    def test_price_at_or_before(self):
        series = [[1000000, 10.0], [2000000, 11.0], [3000000, 12.0]]  # ts in ms
        self.assertEqual(cgmod.price_at_or_before(series, 2500), 11.0)
        self.assertEqual(cgmod.price_at_or_before(series, 3000), 12.0)
        self.assertIsNone(cgmod.price_at_or_before(series, 500))


class ScreenBudgetTests(unittest.TestCase):
    """cg_deadline_s must defer fresh fetches honestly, never hang a run."""

    def _slow_cgc(self):
        class SlowCG:
            def five_min_series(self, coin_id):
                import time as _t
                _t.sleep(0.05)
                return [[i * 300000, 100.0 + i] for i in range(30)]

            def spot(self, coin_id):
                import time as _t
                _t.sleep(0.05)
                return 100.0

            def last_series_price(self, raw):
                return raw[-1][1] if raw else None

        return SlowCG()

    _COIN_TITLES = [
        "Bitcoin", "Ethereum", "Solana", "Dogecoin", "XRP", "Hyperliquid",
        "Cardano", "Avalanche", "Chainlink", "Litecoin", "Bitcoin", "Ethereum",
    ]

    def _event(self, market_id="M1", offset_s=900, coin="Bitcoin"):
        import time as _t
        close = _t.time() + offset_s
        return {
            "eventId": "E1",
            "tags": ["crypto", "15m"],
            "metadata": {"title": f"{coin} Up or Down - December 7, 01:00AM-01:15AM ET"},
            "markets": [
                {"marketId": market_id, "title": "Up", "closeTime": close},
                {"marketId": market_id + "d", "title": "Down", "closeTime": close},
            ],
        }

    def test_budget_exceeded_rows_are_deferred_with_null_fair(self):
        cgc = self._slow_cgc()
        events = [
            self._event(f"M{i}", 900, coin=self._COIN_TITLES[i]) for i in range(6)
        ]
        rows, coin_cache = scr.screen(events, cgc, limit=12, cache={}, cg_deadline_s=0.1)
        deferred = [r for r in rows if r.note.startswith("deferred")]
        self.assertTrue(deferred, "at least one row must hit the budget")
        for r in deferred:
            self.assertIsNone(r.fair_yes)
        # every row still exists — nothing silently dropped
        self.assertEqual(len(rows), 12)

    def test_within_budget_rows_get_fair(self):
        cgc = self._slow_cgc()
        events = [self._event("M0", 900)]
        rows, coin_cache = scr.screen(events, cgc, limit=2, cache={}, cg_deadline_s=30.0)
        self.assertEqual(len(rows), 2)
        for r in rows:
            self.assertFalse(r.note, f"unexpected note: {r.note}")
            self.assertIsNotNone(r.fair_yes)


if __name__ == "__main__":
    unittest.main()
