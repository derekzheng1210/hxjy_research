"""Offline checks for strategy data packaging and refresh contracts."""
import json
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from juyuan_update import strategy_dashboard as s


class RidingDashboardTests(unittest.TestCase):
    def test_old_cache_is_not_mixed_with_extended_series(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
            cache = Path(folder) / "curves.json"
            cache.write_text(json.dumps({"curves_by_date": {"2023-01-03": {"政金债": {}}}}), encoding="utf8")
            with patch.object(s, "CURVES_CACHE_JSON", cache):
                self.assertIsNone(s.load_oracle_curves_cache_payload())
                s.save_cached_oracle_curves({"2023-01-04": {"国债": {30: 3.0}}}, "2023-01-04")
                self.assertEqual(s.load_oracle_curves_cache_payload()["start_date"], "2023-01-04")
                self.assertEqual(s.load_cached_oracle_curves("2023-01-04", "2023-01-04")
                                 ["2023-01-04"]["国债"][30], 3.0)

    def test_full_and_incremental_refresh_preserve_curve_date_beyond_fund(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
            root = Path(folder)
            fund = [{"date": "2023-01-03", "close": 99.1}]
            with (patch.object(s, "OUTPUT_HTML", root / "strategy.html"),
                  patch.object(s, "CURVES_CACHE_JSON", root / "curves.json"),
                  patch.object(s, "ensure_frozen_fund_prices", return_value=fund),
                  patch.object(s, "connect", return_value=nullcontext()),
                  patch.object(s, "latest_curve_date", side_effect=["20230103", "20230104"]),
                  patch.object(s, "fetch_oracle_curves", side_effect=[
                      {"2023-01-03": {"国债": {20: 2.5}}},
                      {"2023-01-04": {"国债": {30: 2.7}}}]) as fetch):
                s.build_dashboard()
                result = s.build_dashboard_fast()
                fetch.assert_called_with("2023-01-04", "2023-01-04")
                self.assertEqual(result["backtest_end"], "2023-01-04")
                self.assertEqual(result["curve_days"], 2)
                html = s.OUTPUT_HTML.read_text(encoding="utf8")
                self.assertEqual(s._extract_js_const_array(html, "FUND_PRICES"), fund)
                self.assertIn('"30":2.7', html)
                self.assertIn('const Riding =', html)
                self.assertNotIn('/*VIEW*/', html)

    def test_oracle_query_covers_long_end_and_preserves_missing_nodes(self):
        class Cursor:
            def execute(self, sql, binds):
                self.binds = binds

            def fetchall(self):
                return [("20261211", "203", 30, 1.97), ("20261211", "214", 30, None)]

        class Connection:
            def cursor(self):
                return cursor

        cursor = Cursor()
        result = s.fetch_strategy_curve_series(Connection(), s.strategy_curve_codes(), "20261211", "20261211")
        self.assertTrue({14,15,19,20,29,30}.issubset(cursor.binds.values()))
        self.assertEqual(result["国债"][30]["20261211"], 1.97)
        self.assertEqual(result["中短票AAA"], {})


if __name__ == "__main__":
    unittest.main()
