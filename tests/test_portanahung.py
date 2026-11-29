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
        payload = {"portfolios": {"CUB": [{"symbol": "AAPL"}, {"symbol": "brk.b"}], "FT": [{"symbol": "AAPL"}, {"symbol": "TSLA"}]}}
        with mock.patch.object(market_universe, "fetch_text", return_value=json.dumps(payload)):
            self.assertEqual(market_universe.portanahung_symbols(), ["AAPL", "BRK-B", "TSLA"])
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
        with mock.patch("market_universe.portanahung_symbols", return_value=["AAPL", "TMV"]), \
                mock.patch("market_scan_store.backfill_symbols", return_value=0) as backfill:
            self.assertEqual(refresh_portanahung_if_stale(self.path, now), 2)
            self.assertIsNone(refresh_portanahung_if_stale(self.path, now))  # fresh: skipped
            backfill.assert_called_once_with(self.path, ["AAPL", "TMV"])
        payload = store.read_scan(self.path, "portanahung")
        self.assertEqual([r["symbol"] for r in payload["rows"]], ["AAPL"])
        self.assertEqual([m["symbol"] for m in payload["missing"]], ["TMV"])
        self.assertEqual(payload["groups"]["portanahung"]["label"], "Portanahung 持股")
        # Empty roster from an unreachable site must not wipe the stored list.
        store.save_sheet_lists(self.path, {"sheet": [], "etf": [], "portanahung": []})
        self.assertEqual(store.read_scan(self.path, "portanahung")["target_count"], 2)


if __name__ == "__main__":
    unittest.main()
