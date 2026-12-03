# -*- coding: utf-8 -*-
"""Tests for portfolio screenshot import (parse + ledger write)."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from src.config import Config
from src.services.portfolio_position_import import (
    SCREENSHOT_TRADE_UID_PREFIX,
    PositionImportError,
    import_positions,
    normalize_positions,
)
from src.storage import DatabaseManager

FENCED_RAW = """```json
[
  {"code": "600519", "name": "贵州茅台", "quantity": "100", "cost_price": "1,450.50", "confidence": "high"},
  {"code": "510300", "name": "沪深300ETF", "quantity": "1.2万", "cost_price": "4.10", "confidence": "medium"},
  {"code": "00700", "name": "腾讯控股", "quantity": 200, "cost_price": 380, "confidence": "high"}
]
```"""


class NormalizePositionsTest(unittest.TestCase):
    def test_parses_fenced_json_and_units(self) -> None:
        rows = normalize_positions(FENCED_RAW)
        self.assertEqual([row["symbol"] for row in rows], ["600519", "510300", "00700"])

        by_symbol = {row["symbol"]: row for row in rows}
        self.assertEqual(by_symbol["600519"]["quantity"], 100.0)
        self.assertEqual(by_symbol["600519"]["cost_price"], 1450.5)
        self.assertEqual(by_symbol["510300"]["quantity"], 12000.0)
        self.assertEqual(by_symbol["510300"]["cost_price"], 4.1)

    def test_skips_rows_without_positive_quantity_or_cost(self) -> None:
        raw = (
            '[{"code":"600519","quantity":0,"cost_price":1450},'
            ' {"code":"000001","quantity":100},'
            ' {"code":"300750","quantity":-5,"cost_price":200}]'
        )
        self.assertEqual(normalize_positions(raw), [])

    def test_duplicate_symbol_keeps_last_row(self) -> None:
        raw = (
            '[{"code":"600519","quantity":100,"cost_price":1400},'
            ' {"code":"600519","quantity":200,"cost_price":1500}]'
        )
        rows = normalize_positions(raw)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["quantity"], 200.0)
        self.assertEqual(rows[0]["cost_price"], 1500.0)

    def test_rejects_response_without_json_array(self) -> None:
        with self.assertRaises(PositionImportError):
            normalize_positions("抱歉，我无法识别这张图片。")

    def test_ignores_non_object_items(self) -> None:
        self.assertEqual(normalize_positions('["600519", 42]'), [])


class _FakePortfolioService:
    """Minimal ledger double: records trades and tracks uid-prefixed rows."""

    def __init__(self, accounts: list[dict] | None = None) -> None:
        self._accounts = accounts if accounts is not None else [{"id": 7, "name": "东方财富"}]
        self.trades: dict[int, str | None] = {}
        self.recorded: list[dict] = []
        self.deleted: list[int] = []
        self.created_accounts: list[dict] = []
        self._next_id = 1

    def _require_active_account(self, account_id: int) -> None:
        return None

    def list_accounts(self, include_inactive: bool = False) -> list[dict]:
        return list(self._accounts)

    def create_account(self, *, name: str, broker: str, market: str, base_currency: str) -> dict:
        account = {"id": 99, "name": name}
        self._accounts.append(account)
        self.created_accounts.append(
            {"name": name, "broker": broker, "market": market, "base_currency": base_currency}
        )
        return account

    def list_trade_events(self, *, account_id=None, page=1, page_size=200) -> dict:
        items = [
            {"id": trade_id, "trade_uid": uid}
            for trade_id, uid in sorted(self.trades.items())
        ]
        return {"items": items, "total": len(items)}

    def delete_trade_event(self, trade_id: int) -> bool:
        self.trades.pop(trade_id, None)
        self.deleted.append(trade_id)
        return True

    def record_trade(self, **kwargs) -> dict:
        self.recorded.append(kwargs)
        self.trades[self._next_id] = kwargs.get("trade_uid")
        self._next_id += 1
        return {"id": self._next_id - 1}


class ImportPositionsTest(unittest.TestCase):
    def _rows(self) -> list[dict]:
        return [
            {"symbol": "600519", "name": "贵州茅台", "quantity": 100.0, "cost_price": 1450.5},
            {"symbol": "00700", "name": "腾讯控股", "quantity": 200.0, "cost_price": 380.0},
        ]

    def test_first_import_writes_buys_with_market_and_currency(self) -> None:
        service = _FakePortfolioService()
        summary = import_positions(service, self._rows())

        self.assertEqual(summary["account_id"], 7)
        self.assertFalse(summary["created_account"])
        self.assertEqual(summary["replaced"], 0)
        self.assertEqual(len(summary["imported"]), 2)
        self.assertEqual([trade["side"] for trade in service.recorded], ["buy", "buy"])
        self.assertEqual(service.recorded[0]["market"], "cn")
        self.assertEqual(service.recorded[1]["market"], "hk")
        # currency is intentionally left to PortfolioService.record_trade
        self.assertNotIn("currency", service.recorded[0])
        self.assertTrue(service.recorded[0]["trade_uid"].startswith(SCREENSHOT_TRADE_UID_PREFIX))

    def test_unknown_account_id_is_rejected_before_writing(self) -> None:
        service = _FakePortfolioService()
        with self.assertRaises(ValueError):
            import_positions(service, self._rows(), account_id=42)
        self.assertEqual(service.recorded, [])

    def test_reimport_replaces_only_screenshot_trades(self) -> None:
        service = _FakePortfolioService()
        service.trades = {
            1: f"{SCREENSHOT_TRADE_UID_PREFIX}600519",
            2: None,  # hand-entered trade: must survive
        }
        summary = import_positions(service, self._rows())

        self.assertEqual(summary["replaced"], 1)
        self.assertEqual(service.deleted, [1])
        self.assertIn(2, service.trades)
        self.assertEqual(len(summary["imported"]), 2)

    def test_keep_existing_skips_replacement(self) -> None:
        service = _FakePortfolioService()
        service.trades = {1: f"{SCREENSHOT_TRADE_UID_PREFIX}600519"}
        summary = import_positions(service, self._rows(), replace=False)

        self.assertEqual(summary["replaced"], 0)
        self.assertEqual(service.deleted, [])

    def test_creates_default_account_when_ledger_is_empty(self) -> None:
        service = _FakePortfolioService(accounts=[])
        summary = import_positions(service, self._rows())

        self.assertTrue(summary["created_account"])
        self.assertEqual(summary["account_id"], 99)
        self.assertEqual(service.created_accounts[0]["broker"], "eastmoney")

    def test_single_bad_row_does_not_stop_the_batch(self) -> None:
        service = _FakePortfolioService()
        original = service.record_trade

        def flaky(**kwargs):
            if kwargs["symbol"] == "00700":
                raise ValueError("boom")
            return original(**kwargs)

        service.record_trade = flaky  # type: ignore[assignment]
        summary = import_positions(service, self._rows())

        self.assertEqual(len(summary["imported"]), 1)
        self.assertEqual(summary["skipped"][0]["symbol"], "00700")


class ImportPositionsIntegrationTest(unittest.TestCase):
    """End-to-end: imported trades replay into a position context."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "portfolio_import.db"
        os.environ["DATABASE_PATH"] = str(self.db_path)
        DatabaseManager.reset_instance()
        Config.reset_instance()

    def tearDown(self) -> None:
        DatabaseManager.reset_instance()
        Config.reset_instance()
        os.environ.pop("DATABASE_PATH", None)
        self.temp_dir.cleanup()

    def test_import_then_resolve_context(self) -> None:
        from src.services.portfolio_service import PortfolioService

        service = PortfolioService()
        import_positions(
            service,
            [{"symbol": "600519", "name": "贵州茅台", "quantity": 100.0, "cost_price": 1400.0}],
            trade_date=date.today(),
        )

        contexts = service.resolve_position_contexts(["600519", "000001"])
        self.assertEqual(list(contexts), ["600519"])
        self.assertEqual(contexts["600519"]["quantity"], 100.0)
        self.assertAlmostEqual(contexts["600519"]["avg_cost"], 1400.0)
        self.assertEqual(contexts["600519"]["market"], "cn")


class VisionRetryTest(unittest.TestCase):
    """Vision retries keep a serverless call inside its time budget."""

    def test_retries_once_and_forwards_short_timeout(self) -> None:
        import src.services.image_stock_extractor as extractor

        calls: list[dict] = []

        def fake(image_b64, mime_type, api_key=None, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise RuntimeError("ServiceUnavailableError")
            return "[]"

        with patch.object(extractor, "_verify_image_magic_bytes"), \
             patch.object(extractor, "_resolve_vision_model", return_value="gemini/x"), \
             patch.object(extractor, "_get_api_keys_for_model", return_value=[]), \
             patch.object(extractor, "_call_litellm_vision", side_effect=fake), \
             patch.object(extractor.time, "sleep"):
            result = extractor.call_vision_model(
                "prompt", b"\x89PNG\r\n\x1a\n" + b"\x00" * 32, "image/png",
                timeout=5, attempts=2,
            )

        self.assertEqual(result, "[]")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["timeout"], 5)

    def test_import_uses_short_timeout_and_two_attempts(self) -> None:
        from src.services import portfolio_position_import as import_module

        captured: dict = {}

        def fake_call(prompt, image_bytes, mime_type, **kwargs):
            captured.update(kwargs)
            return '[{"code":"600519","quantity":100,"cost_price":1400}]'

        with patch.object(import_module, "call_vision_model", side_effect=fake_call):
            rows = import_module.extract_positions_from_image(b"\x89PNG", "image/png")

        self.assertEqual(len(rows), 1)
        self.assertEqual(captured["timeout"], import_module.VISION_TIMEOUT_SECONDS)
        self.assertEqual(captured["attempts"], import_module.VISION_ATTEMPTS)
        self.assertLessEqual(
            captured["timeout"] * captured["attempts"],
            60,
            "vision budget must stay under the Vercel Hobby function limit",
        )


if __name__ == "__main__":
    unittest.main()
