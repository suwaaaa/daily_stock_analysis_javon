# -*- coding: utf-8 -*-
"""Tests for the Vercel history archive (sync, list, read-only page)."""

from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import app as vercel_app

SYNC_TOKEN = "sync-secret"
VIEW_TOKEN = "view-secret"

PAYLOAD = {
    "schema_version": 1,
    "run_id": "12345",
    "run_number": "17",
    "generated_at": "2026-12-05T03:21:26",
    "records": [
        {
            "code": "600519",
            "name": "贵州茅台",
            "trend_prediction": "看多",
            "sentiment_score": 68,
            "operation_advice": "持有",
            "action_label": "持有",
            "created_at": "2026-12-05T11:20:00",
            "technical": {
                "trend_status": {"ma_alignment": "多头排列"},
                "volume_analysis": {"volume_ratio": 1.35},
                "chip_structure": {"chip_health": "健康"},
            },
            "quant": {"atr_pct": 2.1, "max_drawdown_60_pct": -12.4},
            "position_advice": "持仓100股 成本1400.00",
        }
    ],
}


class HistorySyncTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(vercel_app.app)
        self.env = patch.dict(
            os.environ,
            {"HISTORY_SYNC_TOKEN": SYNC_TOKEN, "HISTORY_VIEW_TOKEN": VIEW_TOKEN},
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def _sync(self, payload, token: str | None = SYNC_TOKEN):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return self.client.post("/api/history/sync", json=payload, headers=headers)

    def test_sync_requires_token(self) -> None:
        with patch.object(vercel_app, "kv_configured", return_value=True):
            self.assertEqual(self._sync(PAYLOAD, token=None).status_code, 401)
            self.assertEqual(self._sync(PAYLOAD, token="wrong").status_code, 401)

    def test_sync_rejects_unknown_schema(self) -> None:
        bad = dict(PAYLOAD, schema_version=99)
        with patch.object(vercel_app, "kv_configured", return_value=True):
            self.assertEqual(self._sync(bad).status_code, 400)

    def test_sync_stores_run_and_indexes_it(self) -> None:
        calls: list[list[str]] = []
        stored: dict = {}

        def fake_kv(parts):
            calls.append(parts)
            return "OK"

        with patch.object(vercel_app, "kv_configured", return_value=True), \
             patch.object(vercel_app, "_kv_set_ex", side_effect=lambda k, v, ttl: stored.update({k: v})), \
             patch.object(vercel_app, "_kv_command", side_effect=fake_kv):
            response = self._sync(PAYLOAD)

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["run_id"], "12345")
        self.assertEqual(body["records"], 1)
        self.assertIn("history:run:12345", stored)
        self.assertTrue(any(call[0] == "ZADD" for call in calls))
        self.assertTrue(any(call[0] == "ZREMRANGEBYRANK" for call in calls))


class HistoryPageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(vercel_app.app)
        self.env = patch.dict(
            os.environ,
            {"HISTORY_SYNC_TOKEN": SYNC_TOKEN, "HISTORY_VIEW_TOKEN": VIEW_TOKEN},
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.runs = [dict(PAYLOAD, _run_id="12345")]

    def test_page_requires_view_token(self) -> None:
        with patch.object(vercel_app, "kv_configured", return_value=True), \
             patch.object(vercel_app, "load_history_runs", return_value=self.runs):
            self.assertEqual(self.client.get("/history").status_code, 403)
            self.assertEqual(self.client.get("/history?token=wrong").status_code, 403)

    def _follow(self, location: str):
        joiner = "&" if "?" in location else "?"
        return self.client.get(f"{location}{joiner}token={VIEW_TOKEN}")

    def test_page_redirects_to_merged_overview_tab(self) -> None:
        with patch.object(vercel_app, "kv_configured", return_value=True), \
             patch.object(vercel_app, "load_history_runs", return_value=self.runs):
            response = self.client.get(
                f"/history?token={VIEW_TOKEN}&code=600519", follow_redirects=False
            )

        self.assertEqual(response.status_code, 307)
        location = response.headers["location"]
        self.assertTrue(location.startswith("/overview?tab=history"))
        self.assertIn("code=600519", location)
        self.assertIn(vercel_app._HISTORY_VIEW_COOKIE, response.cookies)

    def test_merged_history_tab_renders_records(self) -> None:
        with patch.object(vercel_app, "kv_configured", return_value=True), \
             patch.object(vercel_app, "load_history_runs", return_value=self.runs):
            response = self._follow("/overview?tab=history")

        self.assertEqual(response.status_code, 200)
        self.assertIn("600519", response.text)
        self.assertIn("多头排列", response.text)
        self.assertIn("2.1", response.text)
        self.assertIn("指标说明", response.text)
        self.assertIn("平均真实波幅", response.text)
        self.assertIn("href='/overview'", response.text)  # back to the overview tab

    def test_code_filter_narrows_records(self) -> None:
        other = dict(PAYLOAD["records"][0], code="000001", name="平安银行")
        runs = [dict(PAYLOAD, records=PAYLOAD["records"] + [other], _run_id="12345")]
        with patch.object(vercel_app, "kv_configured", return_value=True), \
             patch.object(vercel_app, "load_history_runs", return_value=runs):
            response = self._follow("/overview?tab=history&code=600519")

        self.assertIn("600519", response.text)
        self.assertNotIn("平安银行", response.text)

    def test_api_lists_runs(self) -> None:
        with patch.object(vercel_app, "kv_configured", return_value=True), \
             patch.object(vercel_app, "load_history_runs", return_value=self.runs):
            response = self.client.get(f"/api/history?token={VIEW_TOKEN}")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["runs"][0]["run_id"], "12345")


if __name__ == "__main__":
    unittest.main()
