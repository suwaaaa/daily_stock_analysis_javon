# -*- coding: utf-8 -*-
"""Tests for the Vercel Telegram ingest endpoint (network fully mocked)."""

from __future__ import annotations

import json
import os
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

import app as vercel_app

SECRET = "test-webhook-secret"
PHOTO_UPDATE = {
    "update_id": 1,
    "message": {
        "message_id": 11,
        "chat": {"id": 42},
        "photo": [{"file_id": "small"}, {"file_id": "large"}],
    },
}

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
ROWS = [
    {"symbol": "600519", "name": "贵州茅台", "quantity": 100.0, "cost_price": 1400.0},
]


class TelegramWebhookTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(vercel_app.app)
        self.env = patch.dict(
            os.environ,
            {
                "TELEGRAM_WEBHOOK_SECRET": SECRET,
                "GITHUB_DISPATCH_TOKEN": "gh-token",
                "GITHUB_REPOSITORY": "owner/repo",
            },
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def _post(self, update, secret: str = SECRET):
        return self.client.post(
            "/api/telegram/webhook",
            json=update,
            headers={"X-Telegram-Bot-Api-Secret-Token": secret},
        )

    def test_rejects_missing_or_wrong_secret(self) -> None:
        self.assertEqual(self._post(PHOTO_UPDATE, secret="wrong").status_code, 401)
        response = self.client.post("/api/telegram/webhook", json=PHOTO_UPDATE)
        self.assertEqual(response.status_code, 401)

    def test_returns_503_without_webhook_secret(self) -> None:
        with patch.dict(os.environ, {"TELEGRAM_WEBHOOK_SECRET": ""}, clear=False):
            self.assertEqual(self._post(PHOTO_UPDATE).status_code, 503)

    def test_photo_update_stores_holdings_and_replies(self) -> None:
        stored: dict = {}

        with patch.object(vercel_app, "kv_configured", return_value=True), \
             patch.object(vercel_app, "_kv_get", return_value=None), \
             patch.object(vercel_app, "_kv_set_if_absent", return_value=True), \
             patch.object(vercel_app, "_kv_set_ex"), \
             patch.object(vercel_app, "_kv_delete") as kv_delete, \
             patch.object(vercel_app, "_download_photo", return_value=PNG_BYTES), \
             patch.object(vercel_app, "_extract_holdings", return_value=ROWS), \
             patch.object(vercel_app, "save_holdings", side_effect=lambda payload: stored.update(payload)), \
             patch.object(vercel_app, "_send_message") as send:
            response = self._post(PHOTO_UPDATE)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(stored["holdings"][0]["symbol"], "600519")
        self.assertEqual(stored["holdings"][0]["avg_cost"], 1400.0)
        self.assertEqual(stored["source"], "telegram")
        self.assertEqual(len(stored["holdings"]), 1)
        send.assert_called_once()
        self.assertIn("已更新 1 条持仓", send.call_args.args[1])
        kv_delete.assert_called_once()

    def test_duplicate_update_in_flight_is_ignored(self) -> None:
        with patch.object(vercel_app, "kv_configured", return_value=True), \
             patch.object(vercel_app, "_kv_get", return_value=None), \
             patch.object(vercel_app, "_kv_set_if_absent", return_value=False), \
             patch.object(vercel_app, "_download_photo") as download, \
             patch.object(vercel_app, "_send_message") as send:
            response = self._post(PHOTO_UPDATE)

        self.assertEqual(response.status_code, 200)
        download.assert_not_called()
        send.assert_not_called()

    def test_already_processed_update_is_ignored(self) -> None:
        with patch.object(vercel_app, "kv_configured", return_value=True), \
             patch.object(vercel_app, "_kv_get", return_value="1"), \
             patch.object(vercel_app, "_download_photo") as download:
            response = self._post(PHOTO_UPDATE)

        self.assertEqual(response.status_code, 200)
        download.assert_not_called()

    def test_unauthorized_chat_is_rejected(self) -> None:
        with patch.dict(os.environ, {"TELEGRAM_INGEST_CHAT_IDS": "99"}, clear=False), \
             patch.object(vercel_app, "kv_configured", return_value=True), \
             patch.object(vercel_app, "_download_photo") as download, \
             patch.object(vercel_app, "_send_message") as send:
            response = self._post(PHOTO_UPDATE)

        self.assertEqual(response.status_code, 200)
        download.assert_not_called()
        self.assertIn("未授权", send.call_args.args[1])

    def test_unreadable_image_reports_back(self) -> None:
        with patch.object(vercel_app, "kv_configured", return_value=True), \
             patch.object(vercel_app, "_kv_get", return_value=None), \
             patch.object(vercel_app, "_kv_set_if_absent", return_value=True), \
             patch.object(vercel_app, "_kv_set_ex"), \
             patch.object(vercel_app, "_kv_delete"), \
             patch.object(vercel_app, "_download_photo", return_value=b"not an image"), \
             patch.object(vercel_app, "_send_message") as send:
            response = self._post(PHOTO_UPDATE)

        self.assertEqual(response.status_code, 200)
        self.assertIn("无法识别图片格式", send.call_args.args[1])

    def test_holdings_command_returns_snapshot(self) -> None:
        payload = {"as_of": "2026-12-03", "source": "telegram", "holdings": ROWS}
        with patch.object(vercel_app, "kv_configured", return_value=True), \
             patch.object(vercel_app, "load_holdings", return_value=payload), \
             patch.object(vercel_app, "_send_message") as send:
            response = self._post({"message": {"message_id": 12, "chat": {"id": 42}, "text": "/holdings"}})

        self.assertEqual(response.status_code, 200)
        self.assertIn("600519", send.call_args.args[1])


class DispatchWithHoldingsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.env = patch.dict(
            os.environ,
            {"GITHUB_DISPATCH_TOKEN": "gh-token", "GITHUB_REPOSITORY": "owner/repo"},
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def _dispatch(self, holdings):
        captured = {}

        class _Response:
            status_code = 204

        def fake_post(url, json=None, headers=None, timeout=None):
            captured["url"] = url
            captured["json"] = json
            return _Response()

        with patch.object(vercel_app, "kv_configured", return_value=True), \
             patch.object(vercel_app, "load_holdings", return_value=holdings), \
             patch.object(vercel_app.httpx, "post", side_effect=fake_post):
            result = vercel_app._dispatch_daily_analysis(force_run=False)

        return result, captured

    def test_dispatch_attaches_stored_holdings(self) -> None:
        holdings = {"as_of": "2026-12-03", "source": "telegram", "holdings": ROWS}
        result, captured = self._dispatch(holdings)

        self.assertTrue(result["holdings_attached"])
        inputs = captured["json"]["inputs"]
        self.assertIn("holdings_json", inputs)
        self.assertEqual(json.loads(inputs["holdings_json"])["holdings"][0]["symbol"], "600519")

    def test_dispatch_without_holdings_stays_plain(self) -> None:
        result, captured = self._dispatch(None)

        self.assertFalse(result["holdings_attached"])
        self.assertNotIn("holdings_json", captured["json"]["inputs"])

    def test_oversized_holdings_are_not_dispatched(self) -> None:
        padding = {"symbol": "600519", "quantity": 1, "avg_cost": 1, "name": "x" * 500}
        holdings = {"holdings": [dict(padding) for _ in range(200)]}
        result, captured = self._dispatch(holdings)

        self.assertFalse(result["holdings_attached"])
        self.assertNotIn("holdings_json", captured["json"]["inputs"])


class KVEndpointTest(unittest.TestCase):
    def test_prefers_explicit_upstash_names(self) -> None:
        with patch.dict(
            os.environ,
            {
                "UPSTASH_REDIS_REST_URL": "https://a.upstash.io",
                "UPSTASH_REDIS_REST_TOKEN": "t1",
                "KV_REST_API_URL": "https://b.upstash.io",
                "KV_REST_API_TOKEN": "t2",
            },
            clear=False,
        ):
            self.assertEqual(vercel_app._kv_endpoint(), ("https://a.upstash.io", "t1"))

    def test_falls_back_to_vercel_integration_names(self) -> None:
        with patch.dict(
            os.environ,
            {
                "UPSTASH_REDIS_REST_URL": "",
                "UPSTASH_REDIS_REST_TOKEN": "",
                "KV_REST_API_URL": "https://b.upstash.io/",
                "KV_REST_API_TOKEN": "t2",
            },
            clear=False,
        ):
            self.assertEqual(vercel_app._kv_endpoint(), ("https://b.upstash.io", "t2"))
            self.assertTrue(vercel_app.kv_configured())


class FriendlyErrorTest(unittest.TestCase):
    def test_service_unavailable_maps_to_busy_hint(self) -> None:
        class ServiceUnavailableError(Exception):
            pass

        message = vercel_app._friendly_ingest_error(ServiceUnavailableError("upstream"))
        self.assertIn("503", message)

    def test_timeout_maps_to_retry_hint(self) -> None:
        message = vercel_app._friendly_ingest_error(TimeoutError("timed out"))
        self.assertIn("超时", message)

    def test_unknown_error_keeps_short_text(self) -> None:
        message = vercel_app._friendly_ingest_error(ValueError("x" * 900))
        self.assertEqual(len(message), 300)


class CronAuthTest(unittest.TestCase):
    """Manual dispatch accepts a Bearer header or the ?token= query form."""

    def setUp(self) -> None:
        self.client = TestClient(vercel_app.app)
        self.env = patch.dict(os.environ, {"CRON_SECRET": "cron-secret"}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    def _call(self, *, header: str | None = None, token: str | None = None):
        url = "/api/cron/daily-analysis"
        if token is not None:
            url = f"{url}?token={token}"
        headers = {"Authorization": header} if header else {}
        with patch.object(
            vercel_app, "_dispatch_daily_analysis", return_value={"status": "dispatched"}
        ) as dispatch:
            response = self.client.get(url, headers=headers)
        return response, dispatch

    def test_bearer_header_is_accepted(self) -> None:
        response, dispatch = self._call(header="Bearer cron-secret")
        self.assertEqual(response.status_code, 200)
        dispatch.assert_called_once()

    def test_query_token_is_accepted_for_manual_runs(self) -> None:
        response, dispatch = self._call(token="cron-secret")
        self.assertEqual(response.status_code, 200)
        dispatch.assert_called_once()

    def test_wrong_or_missing_secret_is_rejected(self) -> None:
        self.assertEqual(self._call()[0].status_code, 401)
        self.assertEqual(self._call(header="Bearer nope")[0].status_code, 401)
        self.assertEqual(self._call(token="nope")[0].status_code, 401)


if __name__ == "__main__":
    unittest.main()
