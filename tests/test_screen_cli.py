"""Offline regression tests: audit fixes + v0.3 orderbook/volume semantics.

Run: python -m unittest discover -s tests -v   (no network, no API key)
"""

import dataclasses
import json
import time
import unittest
from unittest import mock

from perpmarket import cg as cgmod
from perpmarket import screen as scr


def make_event(close_in_s, title="Bitcoin Up or Down - December 7"):
    """One live Jupiter-style event with a 5m window closing in close_in_s."""
    close_ts = time.time() + close_in_s
    return {
        "eventId": "ev1",
        "metadata": {"title": title, "slug": "btc-updown-5m-1"},
        "tags": ["5m"],
        "volume24hr": "12345.67",
        "markets": [
            {
                "marketId": "mkt-up",
                "title": "Up",
                "closeTime": close_ts,
                "pricing": {"buyYesPriceUsd": 500000},
            },
            {
                "marketId": "mkt-down",
                "title": "Down",
                "closeTime": close_ts,
                "pricing": {"buyYesPriceUsd": 500000},
            },
        ],
    }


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


class MinRemainingTests(unittest.TestCase):
    """Audit fix: --min-remaining must actually reach screen()."""

    def test_min_remaining_300_skips_window_with_200s_left(self):
        rows, _ = scr.screen(
            [make_event(200)], FakeCG(), limit=5, min_remaining=300.0
        )
        self.assertTrue(rows)
        for r in rows:
            self.assertIn("<300s", r.note)  # constant said "<180s" before
            self.assertIsNone(r.fair_yes)   # skipped = no fair value invented

    def test_min_remaining_300_does_not_skip_window_with_400s_left(self):
        rows, _ = scr.screen(
            [make_event(400)], FakeCG(), limit=5, min_remaining=300.0
        )
        self.assertTrue(rows)
        for r in rows:
            self.assertFalse(r.note.startswith("skipped"))

    def test_min_remaining_60_does_not_skip_400s_window(self):
        rows, _ = scr.screen(
            [make_event(400)], FakeCG(), limit=5, min_remaining=60.0
        )
        self.assertTrue(rows)
        for r in rows:
            self.assertFalse(r.note.startswith("skipped"))

    def test_default_threshold_is_still_180(self):
        rows, _ = scr.screen([make_event(100)], FakeCG(), limit=5)
        self.assertTrue(rows)
        for r in rows:
            self.assertIn("<180s", r.note)

    def test_collect_passes_min_remaining_to_screen(self):
        from perpmarket import cli
        from perpmarket import jup as jupmod

        captured = {}
        real_screen = scr.screen

        def fake_screen(events, cgc, limit=12, cache=None, **kw):
            captured["min_remaining"] = kw.get("min_remaining")
            return real_screen(events, cgc, limit=limit, cache=cache, **kw)

        class FakeJup:
            @classmethod
            def from_env(cls):
                return cls()

            def live_crypto_events(self, include_markets=True):
                return [make_event(400)]

        def fake_cg_from_env():
            return FakeCG()

        with mock.patch.object(jupmod.JupClient, "from_env", FakeJup.from_env), \
             mock.patch.object(cgmod.CoinGeckoClient, "from_env",
                               staticmethod(fake_cg_from_env)), \
             mock.patch.object(scr, "screen", fake_screen), \
             mock.patch.object(cgmod, "load_cache", lambda p: {}), \
             mock.patch.object(cgmod, "save_cache", lambda p, c: None):
            cli._collect(5, 300.0)
        # before the fix this arrived as 180.0 (the constant), not 300.0
        self.assertEqual(captured["min_remaining"], 300.0)


class CallRecordBaseUrlTests(unittest.TestCase):
    """Audit fix: as_line() must not raise on records from real CG calls."""

    def test_record_line_includes_base_url(self):
        rec = cgmod.CallRecord(
            path="/simple/price", status=200, elapsed_ms=10,
            fetched_at="2026-12-07 00:00:00 UTC", note="spot bitcoin",
            base_url=cgmod.PRO_BASE,
        )
        line = rec.as_line()  # AttributeError before the fix
        self.assertIn("pro-api.coingecko.com", line)
        self.assertIn("/simple/price", line)

    def test_successful_call_log_renders_end_to_end(self):
        """The exact report path: jc.log + cgc.log -> as_line() per record."""
        resp = mock.Mock()
        resp.status_code = 200
        resp.json.return_value = {"bitcoin": {"usd": 100.0}}
        with mock.patch.object(cgmod.requests, "get", return_value=resp):
            client = cgmod.CoinGeckoClient(
                api_key="k", base_url=cgmod.PRO_BASE, min_interval=0.0
            )
            self.assertEqual(client.spot("bitcoin"), 100.0)
        self.assertEqual(len(client.log), 1)
        line = client.log[0].as_line()  # AttributeError before the fix
        self.assertIn("pro-api.coingecko.com", line)
        self.assertIn("spot bitcoin", line)

    def test_manual_record_without_base_url_still_renders(self):
        rec = cgmod.CallRecord(
            path="/x", status=200, elapsed_ms=1,
            fetched_at="2026-12-07 00:00:00 UTC",
        )
        self.assertIn("`GET /x`", rec.as_line())


class VolumeIsNotLiquidityTests(unittest.TestCase):
    """v0.3: event volume is an activity proxy and must never be labeled
    liquidity anywhere in the data model or the report."""

    def test_row_model_has_no_liquidity_field(self):
        fields = [f.name for f in dataclasses.fields(scr.Row)]
        self.assertFalse(
            any("liquidity" in f for f in fields),
            f"Row still carries a liquidity-named field: {fields}",
        )
        self.assertIn("volume24h_usd", fields)

    def test_snapshot_carries_volume24h_never_liquidity(self):
        rows, _ = scr.screen([make_event(400)], FakeCG(), limit=2)
        snap = rows[0].as_snapshot()
        self.assertIn("volume24h", snap)
        self.assertNotIn("liquidity", json.dumps(snap).lower())
        self.assertEqual(snap["reference_quote"], scr.REFERENCE_QUOTE)
        self.assertIn("buyYesPriceUsd", snap["reference_quote"])

    def test_rank_keeps_volume_semantics(self):
        """Same edge, different volume: higher event volume ranks first —
        and the ordering must NOT silently depend on a 'liquidity' input."""
        rows, _ = scr.screen([make_event(400)], FakeCG(), limit=2)
        for r in rows:
            r.fair_yes, r.market_yes = 0.6, 0.4
            r.edge = 0.2
        rows[0].volume24h_usd = 10.0
        rows[1].volume24h_usd = 99999.0
        ranked = scr.rank(rows)
        self.assertIs(ranked[0], rows[1])


class OrderbookWiringTests(unittest.TestCase):
    """v0.3: the orderbook must actually reach rows — with honest
    degradation for empty / one-sided / malformed books."""

    def _priced_rows(self):
        rows, _ = scr.screen([make_event(400)], FakeCG(), limit=2)
        for r in rows:
            self.assertIsNotNone(r.fair_yes)
        return rows

    class FakeJup:
        def __init__(self, book):
            self._book = book
            self.calls = []

        def orderbook(self, market_id):
            self.calls.append(market_id)
            return self._book

    NORMAL_BOOK = {
        "yes": [[30, 100.0], [35, 40.0]],
        "no": [[60, 10.0], [65, 20.0]],
    }

    def test_normal_book_attaches_bid_ask_spread_depth(self):
        jc = self.FakeJup(self.NORMAL_BOOK)
        rows = scr.attach_orderbooks(self._priced_rows(), jc, top=2)
        for r in rows:
            self.assertIsNotNone(r.book)
            self.assertEqual(r.book["yes_bid_cents"], 35)
            self.assertEqual(r.book["implied_yes_ask_cents"], 35)
            self.assertEqual(r.book["spread_cents"], 0)
            self.assertIn("yes_depth_by_band", r.book)
            self.assertEqual(r.book["yes_depth_by_band"]["25-50c"], 140.0)
            self.assertEqual(r.book_note, "")

    def test_empty_book_reports_unavailable(self):
        jc = self.FakeJup(None)
        rows = scr.attach_orderbooks(self._priced_rows(), jc, top=2)
        for r in rows:
            self.assertIsNone(r.book)
            self.assertEqual(r.book_note, "book unavailable: no response (HTTP error)")

    def test_malformed_book_reports_unavailable(self):
        jc = self.FakeJup({"yes": [["x", "y"]], "no": 42})
        rows = scr.attach_orderbooks(self._priced_rows(), jc, top=2)
        for r in rows:
            self.assertIsNone(r.book)
            self.assertIn("unavailable", r.book_note)

    def test_one_sided_book_reports_missing_side(self):
        jc = self.FakeJup({"yes": [[30, 100.0]], "no": []})
        rows = scr.attach_orderbooks(self._priced_rows(), jc, top=2)
        for r in rows:
            self.assertIsNotNone(r.book)
            self.assertTrue(r.book["one_sided"])
            self.assertIsNone(r.book["implied_yes_ask_cents"])
            self.assertIn("one-sided", r.book_note)

    def test_unpriced_rows_never_trigger_book_calls(self):
        jc = self.FakeJup(self.NORMAL_BOOK)
        rows, _ = scr.screen([make_event(100)], FakeCG(), limit=4)  # <180s → no fair
        for r in rows:
            self.assertIsNone(r.fair_yes)
        scr.attach_orderbooks(rows, jc, top=5)
        self.assertEqual(jc.calls, [])

    def test_budget_defers_remaining_candidates(self):
        jc = self.FakeJup(self.NORMAL_BOOK)
        rows = self._priced_rows()
        scr.attach_orderbooks(rows, jc, top=1, deadline_s=0.0)
        fetched = [r for r in rows if r.book is not None]
        self.assertLessEqual(len(fetched), 1)
        deferred = [r for r in rows if "deferred" in r.book_note]
        self.assertTrue(deferred)

    def test_book_exception_degrades(self):
        class BoomJup:
            def orderbook(self, market_id):
                raise RuntimeError("boom")

        rows = scr.attach_orderbooks(self._priced_rows(), BoomJup(), top=2)
        for r in rows:
            self.assertIsNone(r.book)
            self.assertIn("unavailable", r.book_note)


if __name__ == "__main__":
    unittest.main()
