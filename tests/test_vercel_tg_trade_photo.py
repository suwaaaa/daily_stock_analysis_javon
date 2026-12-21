# -*- coding: utf-8 -*-
"""Vercel telegram photo ingest: holdings first, then trade records on KV."""

from __future__ import annotations

import json
import unittest
from datetime import date
from unittest.mock import patch

import app as vercel_app
from src.services import portfolio_position_import as position_import
from src.services.portfolio_position_import import (
    extract_trades_from_image,
    normalize_trades,
)


class _FakeKv:
    """Only the hash write the KV ledger needs."""

    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}

    def command(self, parts):
        name = parts[0].upper()
        if name == "HSETNX":
            key, field, value = parts[1], parts[2], parts[3]
            bucket = self.hashes.setdefault(key, {})
            if field in bucket:
                return 0
            bucket[field] = value
            return 1
        if name == "HGETALL":
            out: list[str] = []
            for field, value in self.hashes.get(parts[1], {}).items():
                out.extend([field, value])
            return out
        if name == "HDEL":
            bucket = self.hashes.get(parts[1], {})
            removed = 0
            for field in parts[2:]:
                if bucket.pop(field, None) is not None:
                    removed += 1
            return removed
        raise AssertionError(f"unexpected KV command: {parts}")


TRADE_ROWS = [
    {
        "symbol": "600515",
        "name": "海南机场",
        "side": "buy",
        "quantity": 300.0,
        "price": 2.37,
        "trade_date": date(2026, 12, 8),
        "amount": 711.0,
        "fee": 0.5,
    },
    {
        "symbol": "601991",
        "name": "大唐发电",
        "side": "sell",
        "quantity": 200.0,
        "price": 4.41,
        "trade_date": date(2026, 12, 10),
        "amount": 882.0,
        "fee": 0.6,
    },
]


class TradeScreenshotIngestTest(unittest.TestCase):
    def setUp(self) -> None:
        self.kv = _FakeKv()
        self.sent: list[tuple[object, str]] = []
        self._patches = [
            patch.object(vercel_app, "_kv_command", side_effect=self.kv.command),
            patch.object(vercel_app, "kv_configured", return_value=True),
            patch.object(vercel_app, "_kv_get", return_value=None),
            patch.object(vercel_app, "_kv_set_if_absent", return_value=True),
            patch.object(vercel_app, "_kv_set_ex", return_value=True),
            patch.object(vercel_app, "_kv_delete", return_value=True),
            patch.object(vercel_app, "_download_photo", return_value=b"\x89PNG\r\n\x1a\nx"),
            patch.object(vercel_app, "_detect_mime", return_value="image/png"),
            patch.object(
                vercel_app,
                "_send_message",
                side_effect=lambda chat_id, text: self.sent.append((chat_id, text)),
            ),
            patch.dict(
                "os.environ",
                {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_INGEST_CHAT_IDS": "12345"},
                clear=False,
            ),
        ]
        for item in self._patches:
            item.start()

    def tearDown(self) -> None:
        for item in reversed(self._patches):
            item.stop()

    def test_trade_screenshot_books_every_row(self) -> None:
        with patch.object(vercel_app, "_extract_holdings", return_value=[]), patch.object(
            vercel_app, "_extract_trades", return_value=list(TRADE_ROWS)
        ):
            vercel_app._handle_photo(
                {"message_id": 77, "chat": {"id": 12345}, "photo": [{"file_id": "f"}]}
            )

        rows = [json.loads(value) for value in self.kv.hashes["portfolio:tg:trades"].values()]
        self.assertEqual(len(rows), 2)
        self.assertEqual({row["symbol"] for row in rows}, {"600515", "601991"})
        self.assertEqual({row["side"] for row in rows}, {"buy", "sell"})
        self.assertIn("tg-img-12345-77-0", self.kv.hashes["portfolio:tg:trades"])
        reply = self.sent[-1][1]
        self.assertIn("已按成交记录入账 2 笔", reply)
        self.assertIn("买入 600515 300股", reply)
        self.assertIn("卖出 601991 200股", reply)

    def test_same_message_is_not_double_booked(self) -> None:
        for _ in range(2):
            vercel_app._book_screenshot_trades(TRADE_ROWS, 12345, 91)

        rows = list(self.kv.hashes["portfolio:tg:trades"].values())
        self.assertEqual(len(rows), 2)
        reply = vercel_app._book_screenshot_trades(TRADE_ROWS, 12345, 91)
        self.assertIn("已经入账过", reply)

    def test_unknown_image_asks_for_holdings_or_trades(self) -> None:
        with patch.object(vercel_app, "_extract_holdings", return_value=[]), patch.object(
            vercel_app, "_extract_trades", return_value=[]
        ):
            vercel_app._handle_photo(
                {"message_id": 78, "chat": {"id": 12345}, "photo": [{"file_id": "f"}]}
            )

        self.assertIn("没有识别到持仓或成交记录", self.sent[-1][1])
        self.assertFalse(self.kv.hashes.get("portfolio:tg:trades"))

    def test_holdings_parse_failure_falls_back_to_trades(self) -> None:
        with patch.object(
            vercel_app,
            "_extract_holdings",
            side_effect=ValueError("not json"),
        ), patch.object(vercel_app, "_extract_trades", return_value=list(TRADE_ROWS)):
            vercel_app._handle_photo(
                {"message_id": 79, "chat": {"id": 12345}, "photo": [{"file_id": "f"}]}
            )

        self.assertEqual(len(self.kv.hashes["portfolio:tg:trades"]), 2)

    def test_overlapping_screenshot_only_books_the_new_fill(self) -> None:
        vercel_app._book_screenshot_trades(TRADE_ROWS, 12345, 92)
        new_row = {
            "symbol": "600515",
            "name": "海南机场",
            "side": "sell",
            "quantity": 600.0,
            "price": 2.43,
            "trade_date": date(2026, 12, 18),
            "amount": 1458.0,
            "fee": 0.0,
        }
        replay = [new_row, TRADE_ROWS[1]]

        reply = vercel_app._book_screenshot_trades(replay, 12345, 93)

        bucket = self.kv.hashes["portfolio:tg:trades"]
        self.assertEqual(len(bucket), 3)
        self.assertNotIn("tg-img-12345-93-1", bucket)
        self.assertIn("tg-img-12345-93-0", bucket)
        self.assertIn("已按成交记录入账 1 笔", reply)
        self.assertIn("1 笔重复", reply)

    def test_text_booked_fill_is_not_booked_again_from_a_screenshot(self) -> None:
        vercel_app._handle_text_command(
            {"message_id": 51, "chat": {"id": 12345}, "text": "卖出 600515 600股 2.43"}
        )
        row = {
            "symbol": "600515",
            "name": "海南机场",
            "side": "sell",
            "quantity": 600.0,
            "price": 2.43,
            "trade_date": date.today(),
            "amount": 1458.0,
            "fee": 0.0,
        }
        reply = vercel_app._book_screenshot_trades([row], 12345, 94)

        self.assertEqual(len(self.kv.hashes["portfolio:tg:trades"]), 1)
        self.assertIn("已经入账过", reply)


class NormalizeTradesTest(unittest.TestCase):
    def test_parses_dates_and_sides(self) -> None:
        raw = json.dumps(
            [
                {"trade_date": "2026-12-08", "side": "卖出", "code": "600515", "quantity": "1,200", "price": "2.370"},
                {"trade_date": "12-10", "side": "B", "code": "601991", "quantity": 200, "price": 4.41},
                {"trade_date": "20261211", "side": "卖", "code": "600641", "quantity": 100, "price": 30.6},
            ]
        )
        rows = normalize_trades(raw, today=date(2026, 12, 12))
        self.assertEqual([row["side"] for row in rows], ["sell", "buy", "sell"])
        self.assertEqual(rows[0]["quantity"], 1200.0)
        self.assertEqual(rows[1]["trade_date"], date(2026, 12, 10))
        self.assertEqual(rows[2]["trade_date"], date(2026, 12, 11))

    def test_drops_incomplete_rows(self) -> None:
        raw = json.dumps(
            [
                {"code": "600515", "quantity": 0, "price": 2.3, "side": "买入"},
                {"code": "600515", "quantity": 100, "price": 0, "side": "买入"},
                {"code": "600515", "quantity": 100, "price": 2.3},
                {"code": "560860", "quantity": 300, "price": 1.166, "side": "买入"},
            ]
        )
        rows = normalize_trades(raw, today=date(2026, 12, 12))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["symbol"], "560860")
        self.assertIsNone(rows[0]["trade_date"])

    def test_non_trade_payload_is_empty(self) -> None:
        self.assertEqual(normalize_trades("[]"), [])


class ExtractTradesFromImageTest(unittest.TestCase):
    def test_uses_trade_prompt_with_a_single_bounded_attempt(self) -> None:
        captured: dict[str, object] = {}

        def fake_vision(prompt, image_bytes, mime_type, **kwargs):
            captured["prompt"] = prompt
            captured["kwargs"] = kwargs
            return json.dumps(
                [
                    {
                        "trade_date": "2026-12-08",
                        "side": "卖出",
                        "code": "600515",
                        "quantity": 300,
                        "price": 2.37,
                    }
                ]
            )

        with patch.object(position_import, "call_vision_model", side_effect=fake_vision):
            rows = extract_trades_from_image(b"png-bytes", "image/png")

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["symbol"], "600515")
        self.assertEqual(rows[0]["side"], "sell")
        self.assertEqual(rows[0]["trade_date"], date(2026, 12, 8))
        prompt = str(captured["prompt"])
        self.assertIn("成交记录", prompt)
        self.assertNotIn("cost_price", prompt)
        kwargs = captured["kwargs"]
        self.assertEqual(kwargs["attempts"], 1)
        self.assertLessEqual(kwargs["timeout"], 20)


if __name__ == "__main__":
    unittest.main()
