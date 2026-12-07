import io
import json
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

import market_scan_store as store
import marketdata_client as md
from scheduled_market_scan import intraday_session, scheduled_target, session_boundaries


def _seed_history(db_path: Path, symbols: list[str], end_day: date, periods: int = 200, *, close_val: float = 100.0):
    dates = pd.bdate_range(end=end_day, periods=periods)
    groups = {key: [symbols[0]] for key in store.GROUP_LABELS}
    groups["sp500"] = list(symbols)

    def download(tickers, **opts):
        frames = {}
        for s in tickers:
            closes = np.linspace(close_val - 10.0, close_val, len(dates))
            frames[s] = pd.DataFrame(
                {
                    "Open": closes - 0.5,
                    "High": closes + 1.0,
                    "Low": closes - 1.0,
                    "Close": closes,
                    "Volume": np.full(len(dates), 1_000_000.0),
                },
                index=dates,
            )
        return pd.concat(frames, axis=1)

    store.run_scan(db_path, end_day, phase="preliminary", load_universe=lambda: groups, download=download)
    return groups


class MarketDataClientTests(unittest.TestCase):
    def test_symbol_mapping_and_us_filter(self):
        self.assertEqual(md.to_marketdata_symbol("BRK-B"), "BRK.B")
        self.assertEqual(md.to_marketdata_symbol("BF-B"), "BF.B")
        self.assertEqual(md.to_marketdata_symbol("NVDA"), "NVDA")
        self.assertTrue(md.is_us_equity_symbol("BRK-B"))
        self.assertTrue(md.is_us_equity_symbol("NVDA"))
        self.assertFalse(md.is_us_equity_symbol("EQR.AX"))
        self.assertFalse(md.is_us_equity_symbol("^GSPC"))

    def test_smart_quote_price_handles_overnight_spread_guard_and_regular(self):
        overnight_start, session_open, _ = session_boundaries(date(2026, 12, 7))
        ov_ts = overnight_start.timestamp()
        open_ts = session_open.timestamp()

        # Tight overnight bid/ask -> uses live SmartMid, volume NOT regular
        nvda = dict(bid=136.81, ask=136.97, mid=136.89, last=138.81, volume=345_000_000, updated=ov_ts + 2400)
        self.assertEqual(
            md.smart_quote_price(nvda, session_open_ts=open_ts, overnight_start_ts=ov_ts),
            (136.89, False, True),
        )

        # Wide 30% overnight stub quote (e.g. Agilent bid=156.72, ask=212.02) -> falls back to last
        wide = dict(bid=156.72, ask=212.02, mid=184.37, last=184.37, volume=1_300_000, updated=ov_ts + 1600)
        self.assertEqual(
            md.smart_quote_price(wide, session_open_ts=open_ts, overnight_start_ts=ov_ts),
            (184.37, False, True),
        )
        wide_skew = dict(bid=100.0, ask=250.0, mid=175.0, last=184.0, volume=1_300_000, updated=ov_ts + 1600)
        self.assertEqual(
            md.smart_quote_price(wide_skew, session_open_ts=open_ts, overnight_start_ts=ov_ts),
            (184.0, False, True),
        )

        # Stale quote (from Friday) -> is_fresh=False, falls back to last
        stale = dict(bid=133.60, ask=133.63, mid=133.615, last=138.81, volume=345_000_000, updated=ov_ts - 86400)
        self.assertEqual(
            md.smart_quote_price(stale, session_open_ts=open_ts, overnight_start_ts=ov_ts),
            (138.81, False, False),
        )
        # Regular-only closing scan rejects stale quote
        self.assertIsNone(
            md.smart_quote_price(stale, session_open_ts=open_ts, overnight_start_ts=ov_ts, regular_only=True)
        )

        # Regular session quote -> uses mid & real regular volume
        reg = dict(bid=141.10, ask=141.14, mid=141.12, last=141.11, c=141.11, volume=50_000_000, updated=open_ts + 3600)
        self.assertEqual(
            md.smart_quote_price(reg, session_open_ts=open_ts, overnight_start_ts=ov_ts),
            (141.12, True, True),
        )
        self.assertEqual(
            md.smart_quote_price(reg, session_open_ts=open_ts, overnight_start_ts=ov_ts, regular_only=True),
            (141.11, True, True),
        )

    def test_fetch_bulk_quotes_accepts_http_203_maps_share_classes_and_guards_reserve(self):
        payload = json.dumps({
            "s": "ok",
            "symbol": ["NVDA", "BRK.B"],
            "bid": [136.81, 582.51],
            "ask": [136.97, 587.56],
            "mid": [136.89, 585.035],
            "last": [138.81, 581.95],
            "change": [-11.76, 8.6],
            "changepct": [-0.0781, 0.015],
            "volume": [345838374, 3977538],
            "updated": [1796611154, 1796611153],
        }).encode()

        class FakeResponse:
            status = 203
            headers = {
                "x-api-ratelimit-limit": "10000",
                "x-api-ratelimit-remaining": "9800",
                "x-api-ratelimit-consumed": "1",
            }
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self): return payload

        with mock.patch("urllib.request.urlopen", return_value=FakeResponse()) as open_mock:
            quotes, rate = md.fetch_bulk_quotes(["NVDA", "BRK-B", "EQR.AX"], token="test-token")
        url_called = open_mock.call_args.args[0].full_url
        self.assertIn("NVDA,BRK.B", url_called)
        self.assertNotIn("EQR.AX", url_called)
        self.assertIn("feed=cached", url_called)
        self.assertEqual(rate["remaining"], 9800)
        self.assertAlmostEqual(quotes["BRK-B"]["mid"], 585.035)
        self.assertAlmostEqual(quotes["NVDA"]["mid"], 136.89)

        # Reserve guard halts before a second batch when remaining < min_remaining
        class LowCreditResponse(FakeResponse):
            headers = {"x-api-ratelimit-remaining": "500", "x-api-ratelimit-consumed": "1"}

        with mock.patch("urllib.request.urlopen", return_value=LowCreditResponse()):
            with self.assertRaises(md.RateLimitError):
                md.fetch_bulk_quotes(["NVDA", "AAPL", "MSFT"], token="test-token", batch_size=2, min_remaining=1500)


class Extended23HourScheduleTests(unittest.TestCase):
    def test_23_hour_overnight_premarket_regular_and_weekend_windows(self):
        cases = [
            # Sunday evening before 21:05 ET -> Friday confirmation
            ("2026-12-06T21:04:59-05:00", date(2026, 12, 4), "confirmation"),
            # Sunday 21:05 ET (Mon 10:05 Taipei) -> Monday Dec 7 intraday!
            ("2026-12-06T21:05:00-05:00", date(2026, 12, 7), "intraday"),
            ("2026-12-07T10:55:00+08:00", date(2026, 12, 7), "intraday"),
            # Monday overnight / pre-market / regular
            ("2026-12-07T02:30:00-05:00", date(2026, 12, 7), "intraday"),
            ("2026-12-07T08:00:00-05:00", date(2026, 12, 7), "intraday"),
            ("2026-12-07T16:19:59-05:00", date(2026, 12, 7), "intraday"),
            # Monday post-close preliminary & confirmation
            ("2026-12-07T16:20:00-05:00", date(2026, 12, 7), "preliminary"),
            ("2026-12-07T17:00:00-05:00", date(2026, 12, 7), "confirmation"),
            ("2026-12-07T21:04:59-05:00", date(2026, 12, 7), "confirmation"),
            # Monday 21:05 ET -> Tuesday Dec 8 intraday!
            ("2026-12-07T21:05:00-05:00", date(2026, 12, 8), "intraday"),
            # Friday 21:30 ET -> Saturday is NOT a session -> Friday confirmation!
            ("2026-12-04T21:30:00-05:00", date(2026, 12, 4), "confirmation"),
            # Wed before Thanksgiving 21:30 ET -> Thu is holiday -> Wed confirmation!
            ("2026-11-25T21:30:00-05:00", date(2026, 11, 25), "confirmation"),
            # Thanksgiving Thu 21:05 ET -> Fri half-day overnight begins!
            ("2026-11-26T21:05:00-05:00", date(2026, 11, 27), "intraday"),
        ]
        for instant, expected_day, expected_phase in cases:
            with self.subTest(instant=instant):
                now = datetime.fromisoformat(instant)
                self.assertEqual(scheduled_target(now, extended=True), (expected_day, expected_phase))
                if expected_phase == "intraday":
                    self.assertEqual(intraday_session(now, extended=True), expected_day)
                else:
                    self.assertIsNone(intraday_session(now, extended=True))


class MarketDataStoreIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "portfolio.db"
        self.prev_day = date(2026, 12, 4)
        self.day = date(2026, 12, 7)
        self.groups = _seed_history(self.path, ["NVDA", "BRK-B", "STALE", "SPLIT"], self.prev_day, close_val=100.0)

    def test_overnight_intraday_uses_marketdata_and_upgrades_to_official_close(self):
        overnight_start, session_open, _ = session_boundaries(self.day)
        ov_ts = overnight_start.timestamp() + 2400
        fri_ts = overnight_start.timestamp() - 86400

        # Snapshot still reflects Friday; bulkquotes has live Sunday night SmartMid for NVDA & BRK-B
        friday_snap = {
            "NVDA": dict(o=101.0, h=102.0, l=99.0, c=100.0, last=100.0, volume=5_000_000, updated=fri_ts),
            "BRK.B": dict(o=101.0, h=102.0, l=99.0, c=100.0, last=100.0, volume=2_000_000, updated=fri_ts),
            "STALE": dict(o=101.0, h=102.0, l=99.0, c=100.0, last=100.0, volume=1_000_000, updated=fri_ts),
            "SPLIT": dict(o=101.0, h=102.0, l=99.0, c=100.0, last=100.0, volume=1_000_000, updated=fri_ts),
        }
        live_bulk = {
            "NVDA": dict(bid=98.40, ask=98.60, mid=98.50, last=100.0, volume=5_000_000, updated=ov_ts),
            "BRK-B": dict(bid=101.90, ask=102.10, mid=102.00, last=100.0, volume=2_000_000, updated=ov_ts),
            # STALE has not quoted overnight -> carried forward at 100.0 (0% change, volume=0)
            "STALE": dict(bid=99.90, ask=100.10, mid=100.0, last=100.0, volume=1_000_000, updated=fri_ts),
            # SPLIT underwent a 2-for-1 split overnight (last dropped 50% vs stored 100.0)
            "SPLIT": dict(bid=49.90, ask=50.10, mid=50.0, last=50.0, volume=1_000_000, updated=ov_ts),
        }
        rate = {"limit": 10000, "remaining": 9500, "consumed": 1}
        pre_open_now = overnight_start + timedelta(minutes=50)

        with mock.patch("marketdata_client.fetch_snapshot", return_value=(friday_snap, rate)), \
                mock.patch("marketdata_client.fetch_bulk_quotes", return_value=(live_bulk, rate)), \
                mock.patch("market_scan_store.datetime", wraps=datetime) as dt_mock:
            dt_mock.now.return_value = pre_open_now
            res = store.run_scan(
                self.path, self.day, phase="intraday",
                load_universe=lambda: self.groups, use_marketdata=True,
            )

        self.assertEqual((res["status"], res["phase"], res["data_source"]), ("complete", "intraday", "marketdata"))
        snap = store.read_scan(self.path, "sp500")
        self.assertEqual((snap["as_of"], snap["phase"], snap["data_source"]), ("2026-12-07", "intraday", "marketdata"))
        by_sym = {r["symbol"]: r for r in snap["rows"]}
        self.assertAlmostEqual(by_sym["NVDA"]["close"], 98.50)
        self.assertAlmostEqual(by_sym["NVDA"]["change_pct"], -1.50, places=2)
        self.assertEqual(by_sym["NVDA"]["volume"], 0.0)
        self.assertAlmostEqual(by_sym["BRK-B"]["close"], 102.00)
        self.assertAlmostEqual(by_sym["STALE"]["close"], 100.00)
        # SPLIT was excluded from synthetic overnight bar until yfinance refreshes split-adjusted history
        self.assertNotIn("SPLIT", by_sym)

        # Second overnight refresh moves NVDA from 98.50 -> 99.80; today's OHLC expands cleanly
        live_bulk2 = dict(live_bulk, NVDA=dict(bid=99.75, ask=99.85, mid=99.80, last=100.0, volume=5_000_000, updated=ov_ts + 1800))
        with mock.patch("marketdata_client.fetch_snapshot", return_value=(friday_snap, rate)), \
                mock.patch("marketdata_client.fetch_bulk_quotes", return_value=(live_bulk2, rate)), \
                mock.patch("market_scan_store.datetime", wraps=datetime) as dt_mock:
            dt_mock.now.return_value = pre_open_now + timedelta(minutes=30)
            store.run_scan(self.path, self.day, phase="intraday", use_marketdata=True)
        with sqlite3.connect(self.path) as db:
            bar = db.execute("SELECT open,high,low,close,volume FROM market_bars WHERE symbol='NVDA' AND day='2026-12-07'").fetchone()
        self.assertEqual(bar, (98.5, 99.8, 98.5, 99.8, 0.0))

        # Closing preliminary uses 1-credit regular snapshot (no bulkquotes calls needed!)
        close_ts = session_open.timestamp() + 23400
        close_snap = {
            "NVDA": dict(o=99.0, h=104.0, l=98.0, c=103.5, last=103.5, volume=180_000_000, updated=close_ts),
            "BRK.B": dict(o=101.0, h=103.0, l=100.5, c=102.5, last=102.5, volume=3_000_000, updated=close_ts),
            "STALE": dict(o=100.0, h=101.0, l=99.5, c=100.5, last=100.5, volume=1_500_000, updated=close_ts),
        }
        with mock.patch("marketdata_client.fetch_snapshot", return_value=(close_snap, rate)), \
                mock.patch("marketdata_client.fetch_bulk_quotes", side_effect=AssertionError("preliminary only needs snapshot")), \
                mock.patch("market_scan_store._download_results", return_value=({}, [], {"SPLIT": "無可用日線"})):
            pre_res = store.run_scan(
                self.path, self.day, phase="preliminary",
                load_universe=lambda: self.groups, use_marketdata=True,
            )
        self.assertEqual((pre_res["status"], pre_res["phase"], pre_res["data_source"]), ("complete", "preliminary", "marketdata"))
        with sqlite3.connect(self.path) as db:
            bar2 = db.execute("SELECT open,high,low,close,volume FROM market_bars WHERE symbol='NVDA' AND day='2026-12-07'").fetchone()
        self.assertEqual(bar2, (99.0, 104.0, 98.0, 103.5, 180_000_000.0))


if __name__ == "__main__":
    unittest.main()
