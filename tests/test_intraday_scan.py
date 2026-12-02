import json
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack, closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

import app as portfolio
import market_scan_store as store
from scheduled_market_scan import intraday_session, run_if_due, scheduled_target


def _ohlcv_frame(end_day, periods=200, *, last_close=None, base_offset=0.0):
    dates = pd.bdate_range(end=end_day, periods=periods)
    closes = np.linspace(100.0 + base_offset, 120.0 + base_offset, len(dates))
    if last_close is not None:
        closes[-1] = last_close
    opens = closes - 0.5
    highs = closes + 1.0
    lows = closes - 1.0
    volumes = np.full(len(dates), 1_000_000.0)
    return pd.DataFrame(
        {"Open": opens, "High": highs, "Low": lows, "Close": closes, "Volume": volumes},
        index=dates,
    )


class IntradayScheduleTests(unittest.TestCase):
    def test_scheduled_target_switches_between_intraday_and_closing_phases(self):
        cases = [
            # Pre-market on Wed Dec 2 (EST = UTC-5) -> previous session confirmation
            ("2026-12-02T09:34:59-05:00", date(2026, 12, 1), "confirmation"),
            # Regular session intraday window (09:35 EST .. 16:19:59 EST)
            ("2026-12-02T09:35:00-05:00", date(2026, 12, 2), "intraday"),
            ("2026-12-02T22:55:00+08:00", date(2026, 12, 2), "intraday"),
            ("2026-12-02T16:19:59-05:00", date(2026, 12, 2), "intraday"),
            # Post-close preliminary and confirmation
            ("2026-12-02T16:20:00-05:00", date(2026, 12, 2), "preliminary"),
            ("2026-12-02T17:00:00-05:00", date(2026, 12, 2), "confirmation"),
            # Thanksgiving holiday & half-day Friday (closes 13:00 EST)
            ("2026-11-26T12:00:00-05:00", date(2026, 11, 25), "confirmation"),
            ("2026-11-27T12:55:00-05:00", date(2026, 11, 27), "intraday"),
            ("2026-11-27T13:19:59-05:00", date(2026, 11, 27), "intraday"),
            ("2026-11-27T13:20:00-05:00", date(2026, 11, 27), "preliminary"),
            ("2026-11-27T14:00:00-05:00", date(2026, 11, 27), "confirmation"),
            # Weekend
            ("2026-12-05T12:00:00-05:00", date(2026, 12, 4), "confirmation"),
            # Daylight saving (EDT = UTC-4)
            ("2026-03-09T09:35:00-04:00", date(2026, 3, 9), "intraday"),
            ("2026-03-09T16:19:59-04:00", date(2026, 3, 9), "intraday"),
            ("2026-03-09T16:20:00-04:00", date(2026, 3, 9), "preliminary"),
        ]
        for instant, expected_day, expected_phase in cases:
            with self.subTest(instant=instant):
                now = datetime.fromisoformat(instant)
                self.assertEqual(scheduled_target(now), (expected_day, expected_phase))
                if expected_phase == "intraday":
                    self.assertEqual(intraday_session(now), expected_day)
                else:
                    self.assertIsNone(intraday_session(now))

    def test_run_if_due_invokes_intraday_phase_during_market_hours(self):
        path = Path("test.db")
        now = datetime.fromisoformat("2026-12-02T22:55:00+08:00")
        with mock.patch("market_scan_store.needs_scheduled_scan", return_value=True) as needed, \
                mock.patch("market_scan_store.run_scan", return_value={"status": "complete"}) as scan:
            result = run_if_due(path, now)
        self.assertEqual(result, {"status": "complete"})
        self.assertEqual(needed.call_args.kwargs["phase"], "intraday")
        self.assertEqual(needed.call_args.args, (path, date(2026, 12, 2)))
        scan.assert_called_once_with(path, date(2026, 12, 2), phase="intraday")


class IntradayStoreLifecycleTests(unittest.TestCase):
    prev_day = date(2026, 12, 1)
    day = date(2026, 12, 2)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "portfolio.db"
        self.groups = {key: ["AAA"] for key in store.GROUP_LABELS}
        self.groups.update(sp500=["AAA", "BBB"], sheet=["AAA", "BBB"])

        # Seed a completed prior session with 200 full OHLCV bars so intraday scans
        # exercise the 45-day incremental download + prefix extension path.
        def seed_download(tickers, **opts):
            return pd.concat({s: _ohlcv_frame(self.prev_day, 200) for s in tickers}, axis=1)

        store.run_scan(self.path, self.prev_day, phase="preliminary",
                       load_universe=lambda: self.groups, download=seed_download)

    def _short_download(self, prices, *, drop=()):
        """Simulate Yahoo's ~30-bar window when start = session - 45 days."""
        def download(tickers, *, start, end, **opts):
            start_day = date.fromisoformat(start)
            periods = 205 if (self.day - start_day).days > 100 else 30
            frames = {}
            for s in tickers:
                if s in drop:
                    continue
                full = _ohlcv_frame(self.prev_day, 200)
                today_row = pd.DataFrame(
                    {"Open": [prices[s] - 0.5], "High": [prices[s] + 1.0], "Low": [prices[s] - 1.0],
                     "Close": [prices[s]], "Volume": [250_000.0]},
                    index=pd.DatetimeIndex([self.day]),
                )
                combined = pd.concat([full, today_row])
                frames[s] = combined.tail(periods)
            return pd.concat(frames, axis=1) if frames else pd.DataFrame()
        return download

    def test_intraday_refreshes_prefix_extension_and_upgrades_to_closing(self):
        t0 = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)
        self.assertTrue(store.needs_scheduled_scan(self.path, self.day, phase="intraday", now=t0))

        # Intraday #1 publishes Dec 02 with 200 bars via stored prefix extension.
        r1 = store.run_scan(self.path, self.day, phase="intraday",
                            load_universe=lambda: self.groups,
                            download=self._short_download({"AAA": 125.0, "BBB": 130.0}))
        self.assertEqual((r1["status"], r1["phase"], r1["count"]), ("complete", "intraday", 2))
        snap1 = store.read_scan(self.path)
        self.assertEqual((snap1["as_of"], snap1["phase"]), ("2026-12-02", "intraday"))
        by_sym1 = {row["symbol"]: row for row in snap1["rows"]}
        self.assertAlmostEqual(by_sym1["AAA"]["close"], 125.0)
        self.assertEqual(by_sym1["AAA"]["bar_count"], 200)

        # Within 30 minutes of published_at -> skip; after 30 minutes -> refresh.
        pub1 = datetime.fromisoformat(snap1["published_at"])
        self.assertFalse(store.needs_scheduled_scan(
            self.path, self.day, phase="intraday", now=pub1 + timedelta(minutes=29)
        ))
        self.assertTrue(store.needs_scheduled_scan(
            self.path, self.day, phase="intraday", now=pub1 + timedelta(minutes=30)
        ))

        # Intraday #2 moves AAA's close from 125.0 -> 128.5 while 125.0 is already in market_bars.
        # Prefix extension must compare strictly prior days so the update succeeds cleanly.
        r2 = store.run_scan(self.path, self.day, phase="intraday",
                            load_universe=mock.Mock(side_effect=AssertionError("reuse intraday roster")),
                            download=self._short_download({"AAA": 128.5, "BBB": 131.0}))
        self.assertEqual((r2["status"], r2["phase"], r2["count"]), ("complete", "intraday", 2))
        snap2 = store.read_scan(self.path)
        by_sym2 = {row["symbol"]: row for row in snap2["rows"]}
        self.assertAlmostEqual(by_sym2["AAA"]["close"], 128.5)
        self.assertEqual(by_sym2["AAA"]["bar_count"], 200)

        # Outage during intraday #3 keeps intraday #2 visible and records partial.
        r3 = store.run_scan(self.path, self.day, phase="intraday",
                            download=lambda *a, **k: pd.DataFrame())
        self.assertEqual(r3["status"], "partial")
        self.assertEqual(store.read_scan(self.path)["latest_attempt"]["phase"], "intraday")
        self.assertAlmostEqual(
            {r["symbol"]: r for r in store.read_scan(self.path)["rows"]}["AAA"]["close"], 128.5
        )

        # At 16:20 ET, preliminary MUST run despite existing intraday snapshot & attempts,
        # re-fetching all symbols and NOT carrying stale intraday BBB into closing results.
        self.assertTrue(store.needs_scheduled_scan(self.path, self.day, phase="preliminary"))
        seen = []
        base_dl = self._short_download({"AAA": 135.0, "BBB": 136.0}, drop=("BBB",))

        def tracking_dl(tickers, **opts):
            seen.append(list(tickers))
            return base_dl(tickers, **opts)

        r_pre = store.run_scan(self.path, self.day, phase="preliminary",
                               load_universe=lambda: self.groups, download=tracking_dl)
        self.assertEqual((r_pre["status"], r_pre["phase"], r_pre["count"]), ("complete", "preliminary", 1))
        self.assertEqual(seen[0], ["AAA", "BBB"])
        snap_pre = store.read_scan(self.path, "sp500")
        self.assertEqual(snap_pre["phase"], "preliminary")
        self.assertEqual([r["symbol"] for r in snap_pre["rows"]], ["AAA"])
        self.assertAlmostEqual(snap_pre["rows"][0]["close"], 135.0)
        self.assertEqual([m["symbol"] for m in snap_pre["missing"]], ["BBB"])

        # Once preliminary is published, intraday must NEVER downgrade it.
        self.assertFalse(store.needs_scheduled_scan(
            self.path, self.day, phase="intraday", now=pub1 + timedelta(hours=5)
        ))
        self.assertEqual(
            store.run_scan(self.path, self.day, phase="intraday",
                           download=mock.Mock(side_effect=AssertionError("must skip")))["status"],
            "skipped",
        )

        # Confirmation runs and fills BBB as well.
        self.assertTrue(store.needs_scheduled_scan(self.path, self.day, phase="confirmation"))
        r_conf = store.run_scan(self.path, self.day, phase="confirmation",
                                download=self._short_download({"AAA": 135.2, "BBB": 136.4}))
        self.assertEqual((r_conf["status"], r_conf["phase"], r_conf["count"]), ("complete", "confirmation", 2))
        snap_conf = store.read_scan(self.path, "sp500")
        self.assertEqual(snap_conf["phase"], "confirmation")
        self.assertAlmostEqual({r["symbol"]: r for r in snap_conf["rows"]}["BBB"]["close"], 136.4)

    def test_direct_upgrade_from_intraday_to_confirmation(self):
        store.run_scan(self.path, self.day, phase="intraday",
                       load_universe=lambda: self.groups,
                       download=self._short_download({"AAA": 125.0, "BBB": 130.0}))
        self.assertTrue(store.needs_scheduled_scan(self.path, self.day, phase="confirmation"))
        r_conf = store.run_scan(self.path, self.day, phase="confirmation",
                                load_universe=lambda: self.groups,
                                download=self._short_download({"AAA": 140.0, "BBB": 141.0}))
        self.assertEqual((r_conf["status"], r_conf["phase"], r_conf["count"]), ("complete", "confirmation", 2))
        snap = store.read_scan(self.path, "sp500")
        self.assertEqual(snap["phase"], "confirmation")
        self.assertAlmostEqual({r["symbol"]: r for r in snap["rows"]}["AAA"]["close"], 140.0)

    def test_failed_intraday_attempts_do_not_exhaust_preliminary_budget(self):
        for _ in range(4):
            with self.assertRaises(store.ScanUnavailable):
                store.run_scan(self.path, self.day, phase="intraday",
                               load_universe=lambda: self.groups,
                               download=lambda *a, **k: pd.DataFrame())
        self.assertEqual(store.latest_completed_session(self.path), self.prev_day)
        self.assertTrue(store.needs_scheduled_scan(self.path, self.day, phase="preliminary"))


class IntradayApiTests(unittest.TestCase):
    def setUp(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        directory = resources.enter_context(tempfile.TemporaryDirectory())
        self.db_path = Path(directory) / "portfolio.db"
        resources.enter_context(mock.patch.multiple(portfolio, PUBLIC_SHARED=True, DB_PATH=self.db_path))
        resources.enter_context(mock.patch.dict(
            portfolio.PORTANAHUNG_SYNC,
            {"at": None, "positions": None, "quotes": None, "market": None, "synced_at": None, "error": None},
        ))
        portfolio.init_db()
        groups = {key: ["AAA"] for key in store.GROUP_LABELS}
        store.run_scan(
            self.db_path, date(2026, 12, 2), phase="intraday",
            load_universe=lambda: groups,
            download=lambda tickers, **opts: pd.concat(
                {s: _ohlcv_frame(date(2026, 12, 2), 200, last_close=150.25) for s in tickers}, axis=1
            ),
        )
        self.client = portfolio.app.test_client()

    def test_detail_charts_and_portanahung_serve_intraday_session(self):
        # Even when latest_due_session still points to Dec 01, web APIs serve Dec 02 intraday.
        with mock.patch.object(portfolio, "latest_due_session", return_value=date(2026, 12, 1)):
            detail = self.client.get("/api/stock-detail/AAA").get_json()
            charts = self.client.get("/api/stock-charts?symbols=AAA&days=30").get_json()
        self.assertEqual((detail["date"], detail["phase"]), ("2026-12-02", "intraday"))
        self.assertAlmostEqual(detail["points"][-1]["close"], 150.25)
        self.assertEqual((charts["as_of"], charts["phase"]), ("2026-12-02", "intraday"))
        self.assertEqual(charts["charts"]["AAA"]["bars"][-1][0], "2026-12-02")

        # During intraday, Portanahung SmartMid quote for the same date still drives MktVal.
        quote = dict(price=151.0, day_change=1.5, as_of="2026-12-02", mode="smartmid",
                     updated_at="2026-12-02T15:05:00Z")
        snap = dict(positions={"AAA": 10.0}, quotes={"AAA": quote}, market_open=True,
                    price_mode="smartmid", retrieved_at="2026-12-02T15:05:00Z")
        with mock.patch("market_universe.portanahung_snapshot", return_value=snap):
            payload = self.client.get("/api/market-scan/latest?group=portanahung").get_json()
        self.assertEqual((payload["as_of"], payload["phase"]), ("2026-12-02", "intraday"))
        row = payload["rows"][0]
        self.assertEqual((row["market_value"], row["market_value_basis"], row["live_price"]), (1510.0, "live", 151.0))
        self.assertAlmostEqual(row["close"], 150.25)

        # Once preliminary publishes for Dec 02, same-day Portanahung quote is no longer newer.
        groups = {key: ["AAA"] for key in store.GROUP_LABELS}
        store.run_scan(
            self.db_path, date(2026, 12, 2), phase="preliminary",
            load_universe=lambda: groups,
            download=lambda tickers, **opts: pd.concat(
                {s: _ohlcv_frame(date(2026, 12, 2), 200, last_close=152.0) for s in tickers}, axis=1
            ),
        )
        portfolio.PORTANAHUNG_SYNC["at"] = None
        with mock.patch("market_universe.portanahung_snapshot", return_value=snap):
            payload2 = self.client.get("/api/market-scan/latest?group=portanahung").get_json()
        self.assertEqual(payload2["phase"], "preliminary")
        row2 = payload2["rows"][0]
        self.assertEqual(row2["market_value"], 1520.0)
        self.assertNotIn("live_price", row2)


if __name__ == "__main__":
    unittest.main()
