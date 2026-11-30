import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import market_scan_store as store
import market_universe
from scheduled_market_scan import refresh_portanahung_if_stale


class PortanahungTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "portfolio.db"

    def tearDown(self):
        self.tmp.cleanup()

    def test_symbols_union_dedup(self):
        payload = {"portfolios": {"CUB": [{"symbol": "AAPL", "shares": 150}, {"symbol": "brk.b", "shares": 2}],
                                  "FT": [{"symbol": "AAPL", "shares": 35}, {"symbol": "TSLA"}]}}
        with mock.patch.object(market_universe, "fetch_text", return_value=json.dumps(payload)):
            self.assertEqual(market_universe.portanahung_symbols(), ["AAPL", "BRK-B", "TSLA"])
            self.assertEqual(market_universe.portanahung_positions()["AAPL"], 185.0)
        with mock.patch.object(market_universe, "fetch_text", side_effect=OSError("down")):
            self.assertEqual(market_universe.optional_portanahung_symbols(), [])

    def test_refresh_and_read_group(self):
        with sqlite3.connect(self.path) as db:
            store.init_schema(db)
            results = {s: dict(symbol=s, close=1.0, avg_dollar_volume=1.0) for s in ("AAPL", "MSFT")}
            db.execute("INSERT INTO daily_market_scans VALUES(?,?,?,?,?)",
                       ("2026-11-27", "2026-11-27T21:00:00+00:00", json.dumps({"sp500": ["AAPL", "MSFT"]}),
                        json.dumps(results), "{}"))
        now = datetime.now(timezone.utc)
        with mock.patch("market_universe.portanahung_positions", return_value={"AAPL": 10.0, "TMV": 3.0}), \
                mock.patch("market_scan_store.backfill_symbols", return_value=0) as backfill:
            self.assertEqual(refresh_portanahung_if_stale(self.path, now), 2)
            self.assertIsNone(refresh_portanahung_if_stale(self.path, now))  # fresh: skipped
            backfill.assert_called_once_with(self.path, ["AAPL", "TMV"])
        payload = store.read_scan(self.path, "portanahung")
        self.assertEqual([r["symbol"] for r in payload["rows"]], ["AAPL"])
        self.assertEqual(payload["rows"][0]["market_value"], 10.0)
        self.assertNotIn("market_value", store.read_scan(self.path, "sp500")["rows"][0])
        self.assertEqual([m["symbol"] for m in payload["missing"]], ["TMV"])
        self.assertEqual(payload["groups"]["portanahung"]["label"], "Portanahung 持股")
        # Empty roster from an unreachable site must not wipe the stored list.
        store.save_sheet_lists(self.path, {"sheet": [], "etf": [], "portanahung": []})
        self.assertEqual(store.read_scan(self.path, "portanahung")["target_count"], 2)


class LiveSyncTest(unittest.TestCase):
    def setUp(self):
        import app
        self.app = app
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "portfolio.db"
        with sqlite3.connect(self.path) as db:
            store.init_schema(db)
            results = {"AAPL": dict(symbol="AAPL", close=2.0, avg_dollar_volume=1.0)}
            db.execute("INSERT INTO daily_market_scans VALUES(?,?,?,?,?)",
                       ("2026-11-27", "2026-11-27T21:00:00+00:00", json.dumps({"sp500": ["AAPL"]}),
                        json.dumps(results), "{}"))
        store.save_persisted_list(self.path, "portanahung", ["AAPL"])
        self.patches = [mock.patch.object(app, "DB_PATH", self.path),
                        mock.patch.dict(app.PORTANAHUNG_SYNC, {"at": None, "positions": None, "quotes": None, "market": None, "synced_at": None, "error": None})]
        for patcher in self.patches:
            patcher.start()

    def tearDown(self):
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def test_live_positions_override_and_cache(self):
        snap = dict(positions={"AAPL": 5.0, "NEWCO": 1.0}, quotes={}, market_open=False, price_mode="completed-close",
                    retrieved_at=None)
        with mock.patch("market_universe.portanahung_snapshot", return_value=snap) as fetch:
            payload = self.app.portanahung_scan_payload()
            self.app.portanahung_scan_payload()  # within 30 s: served from cache
        fetch.assert_called_once_with(timeout=2)
        self.assertEqual(payload["rows"][0]["market_value"], 10.0)
        self.assertEqual(payload["missing"][0]["symbol"], "NEWCO")
        self.assertIn("等待排程", payload["missing"][0]["reason"])
        self.assertTrue(payload["portanahung_sync"]["ok"])

    def test_failure_falls_back_to_stored_roster(self):
        with mock.patch("market_universe.portanahung_snapshot", side_effect=OSError("down")):
            payload = self.app.portanahung_scan_payload()
        self.assertFalse(payload["portanahung_sync"]["ok"])
        self.assertIsNotNone(payload["portanahung_sync"]["synced_at"])
        self.assertEqual([r["symbol"] for r in payload["rows"]], ["AAPL"])

    def test_live_quote_drives_market_value_only_when_newer(self):
        quote = dict(price=3.0, day_change=50.0, as_of="2026-11-30", mode="smartmid", updated_at="2026-11-30T15:25:04Z")
        snap = dict(positions={"AAPL": 5.0}, quotes={"AAPL": quote}, market_open=True, price_mode="smartmid",
                    retrieved_at="2026-11-30T15:23:47Z")
        with mock.patch("market_universe.portanahung_snapshot", return_value=snap):
            row = self.app.portanahung_scan_payload()["rows"][0]
        self.assertEqual((row["market_value"], row["market_value_basis"], row["live_price"]), (15.0, "live", 3.0))
        self.assertEqual(row["close"], 2.0)  # signal columns stay on the scanned close
        self.app.PORTANAHUNG_SYNC["at"] = None
        snap["quotes"]["AAPL"] = dict(quote, as_of="2026-11-27")  # not newer than the scan: ignore
        with mock.patch("market_universe.portanahung_snapshot", return_value=snap):
            row = self.app.portanahung_scan_payload()["rows"][0]
        self.assertEqual(row["market_value"], 10.0)
        self.assertNotIn("live_price", row)

    def test_default_source_is_local_loopback(self):
        self.assertEqual(market_universe.PORTANAHUNG_PORTFOLIOS, "http://127.0.0.1:8176/api/portfolios")


if __name__ == "__main__":
    unittest.main()
