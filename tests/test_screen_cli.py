"""Offline regression tests for the 2026-12-07 external audit findings:

1. perpmarket.cg.CallRecord.as_line() referenced self.base_url, a field the
   dataclass never had. Every successful CoinGecko call appended such a
   record to cgc.log, and do_scan() renders the whole log into the report
   appendix — so the report crashed with AttributeError exactly when
   CoinGecko data had actually been fetched.
2. The CLI accepted --min-remaining, but cli._collect() never passed it to
   screen(); the screener silently used the fair.MIN_REMAINING constant
   (180 s), so e.g. `scan --min-remaining 300` changed nothing.

Run: python -m unittest discover -s tests -v   (no network, no API key)
"""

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


if __name__ == "__main__":
    unittest.main()
