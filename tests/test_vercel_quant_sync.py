# -*- coding: utf-8 -*-
"""Vercel quant archive: sync endpoint, series read and manual dispatch."""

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
    "trade_date": "2026-12-05",
    "generated_at": "2026-12-05T17:30:00",
    "commit": "abc123def456",
    "factors": [
        {"code": "600519", "trade_date": "2026-12-05", "close": 1500.0, "atr_pct": 2.1},
        {"code": "000001", "trade_date": "2026-12-05", "close": 11.2, "atr_pct": 1.4},
    ],
    "forecasts": [
        {
            "code": "600519",
            "trade_date": "2026-12-05",
            "horizon_days": 20,
            "probabilities": {"up": 0.45, "flat": 0.3, "down": 0.25},
        }
    ],
}


class QuantSyncTest(unittest.TestCase):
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
        return self.client.post("/api/quant/sync", json=payload, headers=headers)

    def test_sync_requires_token(self) -> None:
        with patch.object(vercel_app, "kv_configured", return_value=True):
            self.assertEqual(self._sync(PAYLOAD, token=None).status_code, 401)
            self.assertEqual(self._sync(PAYLOAD, token="wrong").status_code, 401)

    def test_sync_requires_kv(self) -> None:
        with patch.object(vercel_app, "kv_configured", return_value=False):
            self.assertEqual(self._sync(PAYLOAD).status_code, 503)

    def test_sync_rejects_missing_factors(self) -> None:
        with patch.object(vercel_app, "kv_configured", return_value=True):
            self.assertEqual(self._sync({"trade_date": "2026-12-05"}).status_code, 400)
            self.assertEqual(
                self._sync({"trade_date": "2026-13-01", "factors": []}).status_code, 400
            )

    def test_sync_stores_day_and_indexes_it(self) -> None:
        calls: list[list[str]] = []
        stored: dict = {}

        with patch.object(vercel_app, "kv_configured", return_value=True), \
             patch.object(
                 vercel_app,
                 "_kv_set_ex",
                 side_effect=lambda key, value, ttl: stored.update({key: value}),
             ), \
             patch.object(vercel_app, "_kv_command", side_effect=lambda parts: calls.append(parts) or "OK"):
            response = self._sync(PAYLOAD)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["factors"], 2)
        self.assertIn("quant:day:2026-12-05", stored)
        self.assertEqual(json.loads(stored["quant:day:2026-12-05"])["trade_date"], "2026-12-05")
        self.assertTrue(any(parts[0] == "ZADD" for parts in calls))

    def test_sync_stores_rotation_snapshot(self) -> None:
        stored: dict = {}
        payload = dict(PAYLOAD)
        payload["rotation"] = [
            {
                "sector": "机器人",
                "trade_date": "2026-12-05",
                "pct_1d": 1.2,
                "pct_5d": 4.6,
                "net_inflow_yi": 12.3,
                "rank": 1,
                "rank_prev": 4,
                "rank_change": 3,
                "phase": "accelerating",
            }
        ]

        with patch.object(vercel_app, "kv_configured", return_value=True), \
             patch.object(
                 vercel_app,
                 "_kv_set_ex",
                 side_effect=lambda key, value, ttl: stored.update({key: value}),
             ), \
             patch.object(vercel_app, "_kv_command", return_value="OK"):
            response = self._sync(payload)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["rotation"], 1)
        body = json.loads(stored["quant:day:2026-12-05"])
        self.assertEqual(body["rotation"][0]["sector"], "机器人")

    def test_sync_stores_lagging_rotation_day_separately(self) -> None:
        stored: dict = {}
        payload = dict(PAYLOAD)
        payload["rotation_date"] = "2026-12-06"
        payload["rotation"] = [
            {"sector": "机器人", "trade_date": "2026-12-06", "rank": 1, "phase": "fading"}
        ]

        with patch.object(vercel_app, "kv_configured", return_value=True), \
             patch.object(
                 vercel_app,
                 "_kv_set_ex",
                 side_effect=lambda key, value, ttl: stored.update({key: value}),
             ), \
             patch.object(vercel_app, "_kv_command", return_value="OK"):
            response = self._sync(payload)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["rotation_date"], "2026-12-06")
        body = json.loads(stored["quant:day:2026-12-05"])
        self.assertEqual(body["rotation"], [])
        rotation_body = json.loads(stored["quant:rotation:2026-12-06"])
        self.assertEqual(rotation_body["rotation"][0]["sector"], "机器人")

    def test_load_rotation_snapshot_reads_rotation_index(self) -> None:
        rotation_body = json.dumps(
            {
                "trade_date": "2026-12-06",
                "rotation": [
                    {"sector": "煤炭", "rank": 2},
                    {"sector": "机器人", "rank": 1},
                ],
            },
            ensure_ascii=False,
        )

        def fake_kv(parts):
            if parts[0] == "ZREVRANGE" and parts[1] == "quant:rotation:index":
                return ["2026-12-06"]
            if parts[0] == "ZREVRANGE":
                return ["2026-12-05"]
            return "OK"

        with patch.object(vercel_app, "kv_configured", return_value=True), \
             patch.object(vercel_app, "_kv_command", side_effect=fake_kv), \
             patch.object(
                 vercel_app,
                 "_kv_get",
                 side_effect=lambda key: rotation_body
                 if key == "quant:rotation:2026-12-06"
                 else None,
             ):
            day, rows = vercel_app.load_rotation_snapshot()

        self.assertEqual(day, "2026-12-06")
        self.assertEqual([item["sector"] for item in rows], ["机器人", "煤炭"])

    def test_series_filters_by_code(self) -> None:
        stored = {"quant:day:2026-12-05": json.dumps(PAYLOAD, ensure_ascii=False)}

        def fake_kv(parts):
            if parts[0] == "ZREVRANGE":
                return ["2026-12-05"]
            if parts[0] == "MGET":
                return [stored.get(key) for key in parts[1:]]
            return "OK"

        with patch.object(vercel_app, "kv_configured", return_value=True), \
             patch.object(vercel_app, "_kv_command", side_effect=fake_kv):
            response = self.client.get(
                f"/api/quant/series?code=600519&token={VIEW_TOKEN}"
            )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["rows"][0]["code"], "600519")

    def test_manual_quant_run_dispatches_quant_mode(self) -> None:
        captured: dict = {}

        class _Response:
            status_code = 204

        def fake_post(url, json=None, headers=None, timeout=None):
            captured.update(json or {})
            return _Response()

        with patch.dict(
            os.environ,
            {
                "CRON_SECRET": "cron-secret",
                "GITHUB_DISPATCH_TOKEN": "gh-token",
                "GITHUB_REPOSITORY": "owner/repo",
            },
            clear=False,
        ), patch.object(vercel_app.httpx, "post", side_effect=fake_post):
            response = self.client.get("/api/quant/run?token=cron-secret")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(captured["inputs"]["mode"], "quant")
        self.assertEqual(response.json()["mode"], "quant")

    def test_manual_quant_run_requires_cron_secret(self) -> None:
        with patch.dict(os.environ, {"CRON_SECRET": "cron-secret"}, clear=False):
            self.assertEqual(self.client.get("/api/quant/run").status_code, 401)


if __name__ == "__main__":
    unittest.main()
