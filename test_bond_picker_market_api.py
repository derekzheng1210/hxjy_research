from __future__ import annotations

import unittest
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import patch

import app as portal
from broker_market import storage


class BondPickerMarketApiTests(unittest.TestCase):
    def setUp(self):
        portal.app.config.update(TESTING=True, SECRET_KEY="test-secret")
        self.client = portal.app.test_client()

    def authenticate(self):
        with self.client.session_transaction() as session:
            session["authenticated"] = True

    def test_data_api_supports_etag(self):
        response = self.client.get("/api/bond-picker/data")
        self.assertEqual(response.status_code, 200)
        self.assertIn("meta", response.get_json())
        etag = response.headers["ETag"]
        cached = self.client.get("/api/bond-picker/data", headers={"If-None-Match": etag})
        self.assertEqual(cached.status_code, 304)
        compressed = self.client.get("/api/secondary-bond-picker/data",
                                     headers={"If-None-Match": "W/" + etag})
        self.assertEqual(compressed.status_code, 304)

    def test_picker_quote_day_only_returns_yields_and_preserves_gaps(self):
        url = "/api/secondary-bond-picker/quotes/"
        with TemporaryDirectory(dir=Path.cwd()) as tmp, patch.object(storage, "HISTORY_DIR", Path(tmp)):
            snapshot = Path(tmp) / "20261216_100000.json"
            snapshot.write_text('{"quotes":[{"code":"A.IB","ofr_yield":2.12,"name":"A"}]}')
            (Path(tmp) / "20261216_110000.json").write_text("bad json")
            self.assertEqual(self.client.get(url + "2026-12-16").get_json(), {
                "2026-12-16 10:00:00": [["A.IB", None, 2.12]],
                "2026-12-16 11:00:00": None,
            })
            snapshot.write_text('{"quotes":[{"code":"A.IB","bid_yield":2.1}]}')
            self.assertEqual(self.client.get(url + "2026-12-16").get_json()["2026-12-16 10:00:00"],
                             [["A.IB", 2.1, None]])
            self.assertEqual(self.client.get(url + "2026-12-17").get_json(), {})
            self.assertEqual(self.client.get(url + "2026-13-17").status_code, 400)
            self.assertEqual(self.client.get(url + "*").status_code, 400)

    def test_preferences_round_trip_without_shared_presets(self):
        self.authenticate()
        target = Path.cwd() / ".test-bond-picker-preferences.json"
        try:
            with patch.object(storage, "PREFERENCES_PATH", target):
                response = self.client.put("/api/bond-picker/preferences", json={
                    "favorites": ["102681601.ib"],
                    "presets": [{"id": "cheap", "name": "便宜卖盘", "filters": {"hasOffer": True}, "sort": []}],
                })
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_json()["favorites"], ["102681601.IB"])
                self.assertNotIn("presets", response.get_json())
                loaded = self.client.get("/api/bond-picker/preferences")
                self.assertNotIn("presets", loaded.get_json())
        finally:
            target.unlink(missing_ok=True)

    def test_preferences_persist_ofr_mover_settings(self):
        self.authenticate()
        target = Path.cwd() / ".test-bond-picker-mover-preferences.json"
        try:
            with patch.object(storage, "PREFERENCES_PATH", target):
                response = self.client.put("/api/secondary-bond-picker/preferences", json={
                    "favorites": [],
                    "ofr_mover_settings": {"threshold_bp": 2, "direction": "down", "comparison_mode": "previous_day_close"},
                })
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_json()["ofr_mover_settings"], {"threshold_bp": 2.0, "direction": "down", "comparison_mode": "previous_day_close", "custom_baseline_at": ""})
                invalid = self.client.put("/api/secondary-bond-picker/preferences", json={
                    "ofr_mover_settings": {"threshold_bp": 101, "direction": "both"},
                })
                self.assertEqual(invalid.status_code, 400)
        finally:
            target.unlink(missing_ok=True)

    def test_secondary_picker_is_separate_primary_tool(self):
        self.authenticate()
        with patch.object(portal, "BONDS_CACHE", []):
            response = self.client.get("/secondary-bond-picker")
        self.assertEqual(response.status_code, 200)
        self.assertIn("二级择券工具", response.get_data(as_text=True))
        inversion = self.client.get("/bond-picker")
        text = inversion.get_data(as_text=True)
        self.assertEqual(inversion.status_code, 200)
        self.assertIn("收益率倒挂挖掘工具", text)
        self.assertNotIn('id="pane-normal"', text)

    def test_secondary_data_alias_opens_without_login(self):
        response = portal.app.test_client().get("/api/secondary-bond-picker/data")
        self.assertEqual(response.status_code, 200)
        self.assertIn("emotion_history", response.get_json()["meta"])
        self.assertIn("ofr_movers", response.get_json()["meta"])
        self.assertIn("ofr_mover_status", response.get_json()["meta"])
        self.assertIn("ofr_mover_available_baselines", response.get_json()["meta"])


if __name__ == "__main__":
    unittest.main()
