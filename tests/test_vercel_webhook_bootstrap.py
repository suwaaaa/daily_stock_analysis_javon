# -*- coding: utf-8 -*-
"""Vercel webhook bootstrap: the serverless endpoint reclaims the update stream.

A local long-polling bot calls ``deleteWebhook`` when it starts, which silently
stops serverless ingest. These tests pin the recovery path: registration happens
once per process, carries the secret token, and never breaks a cold start.
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

import app as vercel_app


def _reset_state() -> None:
    vercel_app._WEBHOOK_STATE.update({"attempted": False, "registered": False, "url": None, "failures": 0})


class WebhookBootstrapTest(unittest.TestCase):
    def setUp(self) -> None:
        _reset_state()

    def tearDown(self) -> None:
        _reset_state()

    def _env(self, **values):
        base = {
            "TELEGRAM_BOT_TOKEN": "123:abc",
            "TELEGRAM_WEBHOOK_SECRET": "s3cret",
            "TELEGRAM_WEBHOOK_URL": "",
            "TELEGRAM_AUTO_WEBHOOK": "",
            "VERCEL_URL": "demo.vercel.app",
            "VERCEL_PROJECT_PRODUCTION_URL": "",
        }
        base.update(values)
        return patch.object(vercel_app, "_env", side_effect=lambda key, default=None: base.get(key, default))

    def test_derives_url_from_vercel_url(self) -> None:
        with self._env():
            self.assertEqual(vercel_app._webhook_url(), "https://demo.vercel.app/api/telegram/webhook")

    def test_prefers_stable_production_domain(self) -> None:
        with self._env(VERCEL_PROJECT_PRODUCTION_URL="app.example.com"):
            self.assertEqual(vercel_app._webhook_url(), "https://app.example.com/api/telegram/webhook")

    def test_explicit_url_wins_and_keeps_secret_in_payload(self) -> None:
        with self._env(TELEGRAM_WEBHOOK_URL="https://example.com/hook/"):
            self.assertEqual(vercel_app._webhook_url(), "https://example.com/hook")
            payload = vercel_app._webhook_payload("https://example.com/hook")
        self.assertEqual(payload["url"], "https://example.com/hook")
        self.assertEqual(payload["secret_token"], "s3cret")
        self.assertEqual(payload["allowed_updates"], ["message"])

    def test_registers_once_and_reports_state(self) -> None:
        calls: list[tuple[str, dict]] = []

        def fake_call(method, payload, timeout=None):
            calls.append((method, payload))
            return {"ok": True}

        with self._env(), patch.object(vercel_app, "_telegram_call", side_effect=fake_call):
            self.assertTrue(vercel_app.ensure_telegram_webhook())
            self.assertTrue(vercel_app.ensure_telegram_webhook())

        self.assertEqual([c[0] for c in calls], ["setWebhook"])
        self.assertTrue(vercel_app._webhook_status()["registered"])

    def test_force_registers_again(self) -> None:
        calls: list[str] = []

        with self._env(), patch.object(
            vercel_app, "_telegram_call", side_effect=lambda method, payload, timeout=None: calls.append(method) or {"ok": True}
        ):
            vercel_app.ensure_telegram_webhook()
            vercel_app.ensure_telegram_webhook(force=True)

        self.assertEqual(calls, ["setWebhook", "setWebhook"])

    def test_skips_without_token_or_url(self) -> None:
        with self._env(TELEGRAM_BOT_TOKEN=""), patch.object(
            vercel_app, "_telegram_call", side_effect=AssertionError("must not call Telegram")
        ):
            self.assertFalse(vercel_app.ensure_telegram_webhook())

        _reset_state()
        with self._env(VERCEL_URL="", TELEGRAM_WEBHOOK_URL=""), patch.object(
            vercel_app, "_telegram_call", side_effect=AssertionError("must not call Telegram")
        ):
            self.assertFalse(vercel_app.ensure_telegram_webhook())

    def test_opt_out_disables_registration(self) -> None:
        with self._env(TELEGRAM_AUTO_WEBHOOK="false"), patch.object(
            vercel_app, "_telegram_call", side_effect=AssertionError("must not call Telegram")
        ):
            self.assertFalse(vercel_app.ensure_telegram_webhook())

    def test_retries_until_cap_then_gives_up(self) -> None:
        calls: list[str] = []

        def boom(method, payload, timeout=None):
            calls.append(method)
            raise RuntimeError("Telegram setWebhook failed")

        with self._env(), patch.object(vercel_app, "_telegram_call", side_effect=boom):
            for _ in range(5):
                self.assertFalse(vercel_app.ensure_telegram_webhook())

        self.assertEqual(len(calls), vercel_app._WEBHOOK_MAX_ATTEMPTS)
        self.assertEqual(vercel_app._webhook_status()["failures"], vercel_app._WEBHOOK_MAX_ATTEMPTS)

    def test_recovers_after_transient_failure(self) -> None:
        calls: list[str] = []

        def flaky(method, payload, timeout=None):
            calls.append(method)
            if len(calls) == 1:
                raise RuntimeError("Telegram setWebhook failed")
            return {"ok": True}

        with self._env(), patch.object(vercel_app, "_telegram_call", side_effect=flaky):
            self.assertFalse(vercel_app.ensure_telegram_webhook())
            self.assertTrue(vercel_app.ensure_telegram_webhook())

        self.assertEqual(len(calls), 2)
        self.assertTrue(vercel_app._webhook_status()["registered"])

    def test_telegram_failure_does_not_raise(self) -> None:
        with self._env(), patch.object(
            vercel_app, "_telegram_call", side_effect=RuntimeError("Telegram setWebhook failed")
        ):
            self.assertFalse(vercel_app.ensure_telegram_webhook())
        self.assertFalse(vercel_app._webhook_status()["registered"])


if __name__ == "__main__":
    unittest.main()
