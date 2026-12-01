import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

import app as portfolio
import market_scan_store as store
import market_universe as universe
from scheduled_market_scan import REVERSAL_ALERT_MAX_AGE, refresh_reversal_alert_if_stale


class ReversalAlertUniverseTest(unittest.TestCase):
    def test_default_csv_points_to_reversal_alert_sheet(self):
        self.assertIn("1Rq-qt_rg6JiGX63xOcr2pvR-HWoILhL2fqeOrrO37Og", universe.REVERSAL_ALERT_CSV)
        self.assertIn("gid=550955253", universe.REVERSAL_ALERT_CSV)

    def test_parses_active_symbols_normalizes_and_deduplicates(self):
        sample = (
            "symbol,active,added_at,notes\n"
            "AAPL,TRUE,2026-06-05,\n"
            "AMKR,FALSE,2026-06-18,\n"
            "BRK-B,TRUE,2026-08-30,\n"
            "BRK.B,TRUE,2026-09-26,\n"
            "BF.B,TRUE,2026-09-26,\n"
            "EQR.AX,TRUE,2026-10-07,EQ Resources\n"
            "BAD$$SYM,TRUE,2026-10-08,typo\n"
            "NVDA,,2026-11-01,blank active still included\n"
            "INACTIVE0,0,2026-11-02,\n"
        )
        self.assertEqual(
            universe.reversal_alert_symbols_from_csv(sample),
            ["AAPL", "BRK-B", "BF-B", "EQR.AX", "NVDA"],
        )

    def test_empty_and_html_login_pages_are_distinct(self):
        self.assertEqual(universe.reversal_alert_symbols_from_csv("symbol,active\n"), [])
        with self.assertRaisesRegex(ValueError, "缺少"):
            universe.reversal_alert_symbols_from_csv("<html>Sign in</html>")
        with mock.patch.object(universe, "fetch_text", side_effect=OSError("down")):
            self.assertEqual(universe.optional_reversal_alert_symbols(), [])


class ReversalAlertStoreAndSchedulerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "portfolio.db"
        with sqlite3.connect(self.path) as db:
            store.init_schema(db)
            results = {s: dict(symbol=s, close=10.0, avg_dollar_volume=100.0) for s in ("AAPL", "MSFT")}
            db.execute(
                "INSERT INTO daily_market_scans VALUES(?,?,?,?,?)",
                (
                    "2026-11-30",
                    "2026-12-01T00:00:00+00:00",
                    json.dumps({"sp500": ["AAPL", "MSFT"]}),
                    json.dumps(results),
                    json.dumps({"DELISTED": "無可用日線"}),
                ),
            )

    def tearDown(self):
        self.tmp.cleanup()

    def test_refresh_persists_backfills_and_respects_ttl_and_errors(self):
        now = datetime.now(timezone.utc)
        with mock.patch("market_universe.reversal_alert_symbols", return_value=["AAPL", "NEWCO", "DELISTED"]), \
                mock.patch("market_scan_store.backfill_symbols", return_value=1) as backfill:
            self.assertEqual(refresh_reversal_alert_if_stale(self.path, now), 3)
            self.assertIsNone(refresh_reversal_alert_if_stale(self.path, now))
            backfill.assert_called_once_with(self.path, ["AAPL", "NEWCO", "DELISTED"], skip_missing=True)

        payload = store.read_scan(self.path, "reversal_alert")
        self.assertEqual(payload["group_label"], "Reversal Alert")
        self.assertEqual(payload["groups"]["reversal_alert"]["label"], "Reversal Alert")
        self.assertEqual([r["symbol"] for r in payload["rows"]], ["AAPL"])
        self.assertEqual([m["symbol"] for m in payload["missing"]], ["NEWCO", "DELISTED"])

        # Empty roster during a scan or failed refresh must keep the previous persisted list.
        store.save_sheet_lists(self.path, {"sheet": [], "etf": [], "reversal_alert": [], "portanahung": []})
        self.assertEqual(store.read_scan(self.path, "reversal_alert")["target_count"], 3)

        later = now + REVERSAL_ALERT_MAX_AGE + timedelta(minutes=1)
        with mock.patch("market_universe.reversal_alert_symbols", side_effect=OSError("down")):
            self.assertIsNone(refresh_reversal_alert_if_stale(self.path, later))
        self.assertEqual(store.read_scan(self.path, "reversal_alert")["target_count"], 3)

    def test_backfill_skip_missing_only_fetches_new_symbols_and_guards_outage(self):
        dates = pd.bdate_range(end="2026-11-30", periods=70)
        bars = pd.DataFrame(
            {
                "Open": np.linspace(50, 70, len(dates)),
                "High": np.linspace(51, 71, len(dates)),
                "Low": np.linspace(49, 69, len(dates)),
                "Close": np.linspace(50, 70, len(dates)),
                "Volume": np.full(len(dates), 1000.0),
            },
            index=dates,
        )
        seen = []

        def fake_download(tickers, **opts):
            seen.append(list(tickers))
            return pd.concat({s: bars for s in tickers if s == "NEWCO"}, axis=1) if "NEWCO" in tickers else pd.DataFrame()

        added = store.backfill_symbols(
            self.path, ["AAPL", "DELISTED", "NEWCO"], download=fake_download, skip_missing=True
        )
        self.assertEqual(added, 1)
        self.assertEqual(seen, [["NEWCO"]])

        # A subsequent run skips AAPL (in results), NEWCO (now in results), and DELISTED (in missing).
        seen.clear()
        self.assertEqual(
            store.backfill_symbols(self.path, ["AAPL", "DELISTED", "NEWCO"], download=fake_download, skip_missing=True),
            0,
        )
        self.assertEqual(seen, [])

        # A provider outage during a large (>= 10) backfill must not poison missing reasons.
        big_batch = [f"SYM{i}" for i in range(12)]
        self.assertEqual(
            store.backfill_symbols(self.path, big_batch, download=lambda *a, **k: pd.DataFrame(), skip_missing=True),
            0,
        )
        with sqlite3.connect(self.path) as db:
            missing = json.loads(db.execute("SELECT missing FROM daily_market_scans").fetchone()[0])
        self.assertNotIn("SYM0", missing)

    def test_api_serves_reversal_alert_without_external_calls(self):
        store.save_persisted_list(self.path, "reversal_alert", ["AAPL", "MSFT"])
        with mock.patch.multiple(portfolio, PUBLIC_SHARED=True, DB_PATH=self.path), \
                mock.patch.object(portfolio.yf, "download") as download, \
                mock.patch.object(universe, "fetch_text") as fetch_text:
            resp = portfolio.app.test_client().get("/api/market-scan/latest?group=reversal_alert")
            download.assert_not_called()
            fetch_text.assert_not_called()
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["group"], "reversal_alert")
        self.assertEqual(data["group_label"], "Reversal Alert")
        self.assertEqual([r["symbol"] for r in data["rows"]], ["AAPL", "MSFT"])


if __name__ == "__main__":
    unittest.main()
