# -*- coding: utf-8 -*-
"""Vercel text-command ledger: parse -> book -> render, all on KV only."""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

import app as vercel_app


class _FakeKv:
    """Minimal in-memory stand-in for the Upstash commands the ledger uses."""

    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}

    def command(self, parts):
        name = parts[0].upper()
        if name == "HGETALL":
            key = parts[1]
            out: list[str] = []
            for field, value in self.hashes.get(key, {}).items():
                out.extend([field, value])
            return out
        if name == "HSETNX":
            key, field, value = parts[1], parts[2], parts[3]
            bucket = self.hashes.setdefault(key, {})
            if field in bucket:
                return 0
            bucket[field] = value
            return 1
        raise AssertionError(f"unexpected KV command: {parts}")


class TextCommandLedgerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.kv = _FakeKv()
        self.sent: list[tuple[object, str]] = []
        self.env = {
            "TELEGRAM_BOT_TOKEN": "test-token",
            "TELEGRAM_INGEST_CHAT_IDS": "12345",
        }
        self._patches = [
            patch.object(vercel_app, "_kv_command", side_effect=self.kv.command),
            patch.object(vercel_app, "kv_configured", return_value=True),
            patch.object(
                vercel_app,
                "_send_message",
                side_effect=lambda chat_id, text: self.sent.append((chat_id, text)),
            ),
            patch.object(vercel_app, "_telegram_call", return_value={"ok": True}),
            patch.object(vercel_app, "load_holdings", return_value=None),
            patch.dict("os.environ", self.env, clear=False),
        ]
        for item in self._patches:
            item.start()

    def tearDown(self) -> None:
        for item in reversed(self._patches):
            item.stop()

    # -- booking -------------------------------------------------------
    def test_buy_text_becomes_a_kv_trade(self) -> None:
        vercel_app._handle_text_command(
            {"message_id": 11, "chat": {"id": 12345}, "text": "买入 600519 100股 1500"}
        )
        trades = list(self.kv.hashes["portfolio:tg:trades"].values())
        self.assertEqual(len(trades), 1)
        row = json.loads(trades[0])
        self.assertEqual(row["symbol"], "600519")
        self.assertEqual(row["side"], "buy")
        self.assertEqual(row["quantity"], 100.0)
        self.assertEqual(row["price"], 1500.0)
        self.assertIn("已记录买入 600519 100股 @ 1500.000", self.sent[-1][1])

    def test_same_message_is_booked_once(self) -> None:
        message = {"message_id": 12, "chat": {"id": 12345}, "text": "卖出 601991 200股 4.41"}
        vercel_app._handle_text_command(message)
        vercel_app._handle_text_command(message)
        self.assertEqual(len(self.kv.hashes["portfolio:tg:trades"]), 1)
        self.assertIn("已经入账过", self.sent[-1][1])

    def test_cash_deposit_is_tracked(self) -> None:
        vercel_app._handle_text_command(
            {"message_id": 13, "chat": {"id": 12345}, "text": "入金 5000"}
        )
        ledger = vercel_app.load_tg_ledger()
        self.assertEqual(ledger["cash_total"], 5000.0)
        self.assertEqual(len(ledger["cash_events"]), 1)

    def test_unknown_text_replies_with_help(self) -> None:
        vercel_app._handle_text_command(
            {"message_id": 14, "chat": {"id": 12345}, "text": "今天天气不错"}
        )
        self.assertIn("买入 600519", self.sent[-1][1])
        self.assertEqual(self.kv.hashes, {})

    def test_unauthorized_chat_is_rejected(self) -> None:
        vercel_app._handle_text_command(
            {"message_id": 15, "chat": {"id": 999}, "text": "入金 5000"}
        )
        self.assertIn("未授权", self.sent[-1][1])
        self.assertEqual(self.kv.hashes, {})

    # -- derivation ----------------------------------------------------
    def test_trades_after_snapshot_stack_on_positions(self) -> None:
        with patch.object(
            vercel_app,
            "load_holdings",
            return_value={
                "as_of": "2026-12-10",
                "holdings": [
                    {"symbol": "600515", "name": "海南机场", "quantity": 1200, "avg_cost": 7.276}
                ],
            },
        ):
            vercel_app._handle_text_command(
                {"message_id": 16, "chat": {"id": 12345}, "text": "买入 600515 300股 2.31"}
            )
            ledger = vercel_app.load_tg_ledger()
        position = next(row for row in ledger["positions"] if row["symbol"] == "600515")
        self.assertEqual(position["quantity"], 1500.0)

    def test_overview_renders_text_ledger(self) -> None:
        vercel_app._handle_text_command(
            {"message_id": 17, "chat": {"id": 12345}, "text": "买入 600519 100股 1500"}
        )
        page = vercel_app._render_overview_page(None, "", [], [])
        self.assertIn("文字台账", page)
        self.assertIn("600519", page)
        self.assertIn("最近交易", page)


if __name__ == "__main__":
    unittest.main()
