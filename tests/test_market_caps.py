import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import market_scan_store as store
import market_universe
from scheduled_market_scan import refresh_market_caps_if_stale


class MarketCapTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "portfolio.db"

    def tearDown(self):
        self.tmp.cleanup()

    def publish(self):
        with sqlite3.connect(self.path) as db:
            store.init_schema(db)
            row = dict(symbol="", close=1.0, avg_dollar_volume=1.0)
            results = {s: dict(row, symbol=s) for s in ("AAPL", "SMOL")}
            db.execute("INSERT INTO daily_market_scans VALUES(?,?,?,?,?)",
                       ("2026-11-27", "2026-11-27T21:00:00+00:00",
                        json.dumps({"sp500": ["AAPL", "SMOL"]}), json.dumps(results), "{}"))

    def test_refresh_and_read_attaches_market_cap(self):
        self.publish()
        self.assertTrue(store.market_caps_stale(self.path))
        self.assertEqual(store.refresh_market_caps(self.path, fetch=lambda: {"AAPL": 4.0e12}), 1)
        self.assertFalse(store.market_caps_stale(self.path))
        payload = store.read_scan(self.path, "sp500")
        caps = {row["symbol"]: row["market_cap"] for row in payload["rows"]}
        self.assertEqual(caps, {"AAPL": 4.0e12, "SMOL": None})
        self.assertEqual(payload["market_cap_threshold"], 10_000_000_000)
        self.assertEqual(payload["market_cap_count"], 1)
        later = datetime.now(timezone.utc) + store.MARKET_CAP_MAX_AGE + timedelta(minutes=1)
        self.assertTrue(store.market_caps_stale(self.path, later))

    def test_refresh_failure_keeps_previous_roster(self):
        store.refresh_market_caps(self.path, fetch=lambda: {"AAPL": 4.0e12})
        with mock.patch.object(store, "market_caps_stale", return_value=True), \
                mock.patch("market_universe.large_cap_market_caps", side_effect=OSError("down")):
            self.assertIsNone(refresh_market_caps_if_stale(self.path, datetime.now(timezone.utc)))
        self.assertEqual(store.read_market_caps(self.path), {"AAPL": 4.0e12})

    def test_screener_pages_and_validates(self):
        pages = [
            {"total": 400, "quotes": [{"symbol": f"S{i}", "marketCap": 2e10} for i in range(250)]},
            {"total": 400, "quotes": [{"symbol": f"T{i}", "marketCap": 2e10} for i in range(150)]
             + [{"symbol": "BRK.B", "marketCap": 9e11}]},
        ]
        with mock.patch.object(market_universe.yf, "screen", side_effect=pages) as screen:
            caps = market_universe.large_cap_market_caps()
        self.assertEqual(len(caps), 401)
        self.assertIn("BRK-B", caps)
        self.assertEqual(screen.call_args_list[1].kwargs["offset"], 250)
        with mock.patch.object(market_universe.yf, "screen", return_value={"total": 2000, "quotes": []}):
            with self.assertRaises(ValueError):
                market_universe.large_cap_market_caps()


if __name__ == "__main__":
    unittest.main()
