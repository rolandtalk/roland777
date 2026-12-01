import json
import math
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd

import app as portfolio
import market_scan_store as store


def _synthetic_bars(symbol, end_day="2026-11-30", count=200, *, phase=0.0):
    days = pd.bdate_range(end=end_day, periods=count)
    rows = []
    for i, ts in enumerate(days):
        base = 100.0 + 18.0 * math.sin((i + phase) / 14.0) + 0.08 * i
        open_p = base - 0.6 if i % 2 else base + 0.5
        close_p = base + 0.7 if i % 3 else base - 0.4
        high_p = max(open_p, close_p) + 1.4
        low_p = min(open_p, close_p) - 1.2
        vol = 1_500_000 + (i % 9) * 250_000
        rows.append((symbol, ts.date().isoformat(), open_p, high_p, low_p, close_p, vol))
    return rows


class StockChartsBatchTest(unittest.TestCase):
    def setUp(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        directory = resources.enter_context(tempfile.TemporaryDirectory())
        self.db_path = Path(directory) / "portfolio.db"
        resources.enter_context(patch.multiple(portfolio, PUBLIC_SHARED=True, DB_PATH=self.db_path))
        portfolio.init_db()
        with sqlite3.connect(self.db_path) as db:
            store.init_schema(db)
            bars = (
                _synthetic_bars("TSLA", "2026-11-30", 200, phase=0.0)
                + _synthetic_bars("MRNA", "2026-11-30", 200, phase=7.5)
                + _synthetic_bars("SHORT", "2026-11-30", 20, phase=1.0)
            )
            db.executemany(store.UPSERT_BARS_SQL, bars)
            # Symbol with missing OHLC columns (NULL open/high/low)
            db.executemany(
                "INSERT INTO market_bars(symbol,day,open,high,low,close,volume) VALUES(?,?,?,?,?,?,?)",
                [("NOOHLC", d, None, None, None, c, v) for _, d, _, _, _, c, v in _synthetic_bars("NOOHLC", "2026-11-30", 60)],
            )
            results = {
                s: dict(symbol=s, close=120.0, avg_dollar_volume=1e8)
                for s in ("TSLA", "MRNA", "SHORT", "NOOHLC")
            }
            db.execute(
                "INSERT INTO daily_market_scans VALUES(?,?,?,?,?)",
                ("2026-11-30", "2026-12-01T00:00:00+00:00", json.dumps({"sp500": list(results)}), json.dumps(results), "{}"),
            )
        self.client = portfolio.app.test_client()

    def test_matches_stock_detail_indicators_and_events(self):
        # Align stock_detail's latest_due_session with 2026-11-30.
        with patch.object(portfolio, "latest_due_session", return_value=date(2026, 11, 30)):
            detail_tsla = self.client.get("/api/stock-detail/TSLA").get_json()
            detail_mrna = self.client.get("/api/stock-detail/MRNA").get_json()
            batch_resp = self.client.get("/api/stock-charts?symbols=TSLA,MRNA,TSLA&as_of=2026-11-30&days=60")
        self.assertEqual(batch_resp.status_code, 200)
        batch = batch_resp.get_json()
        self.assertEqual(batch["as_of"], "2026-11-30")
        self.assertEqual(batch["days"], 60)
        self.assertEqual(batch["missing"], [])

        for symbol, detail in (("TSLA", detail_tsla), ("MRNA", detail_mrna)):
            chart = batch["charts"][symbol]
            self.assertEqual(chart["date"], detail["date"])
            expected_points = detail["points"][-60:]
            self.assertEqual(len(chart["bars"]), len(expected_points))
            for bar, pt in zip(chart["bars"], expected_points):
                day, o, h, lo, c, vol, macd, sig, ma5, ma20, ma60, ma120 = bar
                self.assertEqual(day, pt["date"])
                self.assertAlmostEqual(o, pt["open"], places=4)
                self.assertAlmostEqual(h, pt["high"], places=4)
                self.assertAlmostEqual(lo, pt["low"], places=4)
                self.assertAlmostEqual(c, pt["close"], places=4)
                self.assertEqual(vol, int(round(pt["volume"])))
                self.assertAlmostEqual(macd, pt["macd"], places=5)
                self.assertAlmostEqual(sig, pt["signal"], places=5)
                for got, want in ((ma5, pt["ma5"]), (ma20, pt["ma20"]), (ma60, pt["ma60"]), (ma120, pt["ma120"])):
                    if want is None:
                        self.assertIsNone(got)
                    else:
                        self.assertAlmostEqual(got, want, places=4)

            visible_dates = {pt["date"] for pt in expected_points}
            expected_events = [[e["kind"], e["date"]] for e in detail["events"] if e["date"] in visible_dates]
            self.assertEqual(chart["events"], expected_events)

    def test_handles_missing_and_partial_symbols_without_yahoo(self):
        with patch.object(portfolio.yf, "download") as download, patch.object(portfolio.yf, "Ticker") as ticker:
            resp = self.client.get("/api/stock-charts?symbols=TSLA,SHORT,NOOHLC,UNKNOWN&days=30")
            download.assert_not_called()
            ticker.assert_not_called()
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["as_of"], "2026-11-30")
        self.assertEqual(list(data["charts"]), ["TSLA"])
        self.assertEqual(len(data["charts"]["TSLA"]["bars"]), 30)
        self.assertEqual(data["missing"], ["SHORT", "NOOHLC", "UNKNOWN"])

    def test_validation_and_batch_limit(self):
        self.assertEqual(self.client.get("/api/stock-charts").status_code, 400)
        self.assertEqual(self.client.get("/api/stock-charts?symbols=TSLA&days=abc").status_code, 400)
        self.assertEqual(self.client.get("/api/stock-charts?symbols=TSLA&as_of=bad-date").status_code, 400)
        self.assertEqual(self.client.get("/api/stock-charts?symbols=BAD$SYM").status_code, 400)
        too_many = ",".join(f"S{i}" for i in range(portfolio.MAX_BATCH_CHART_SYMBOLS + 1))
        self.assertEqual(self.client.get(f"/api/stock-charts?symbols={too_many}").status_code, 400)

    def test_legacy_market_bars_without_ohlc_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            legacy_db = Path(tmp) / "legacy.sqlite"
            with sqlite3.connect(legacy_db) as db:
                db.execute("CREATE TABLE market_bars (symbol TEXT NOT NULL, day TEXT NOT NULL, close REAL NOT NULL, volume REAL NOT NULL, PRIMARY KEY(symbol, day))")
                db.execute("INSERT INTO market_bars VALUES ('TSLA', '2026-11-30', 100.0, 1000000)")
            with patch.object(portfolio, "DB_PATH", legacy_db):
                resp = self.client.get("/api/stock-charts?symbols=TSLA&as_of=2026-11-30")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_json()["charts"], {})
            self.assertEqual(resp.get_json()["missing"], ["TSLA"])


if __name__ == "__main__":
    unittest.main()
