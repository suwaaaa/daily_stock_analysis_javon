# -*- coding: utf-8 -*-
"""Unit tests for Telegram text -> portfolio ledger parsing and writes."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import date
from pathlib import Path

from src.config import Config
from src.services.portfolio_service import PortfolioConflictError, PortfolioService
from src.services.portfolio_text_import import (
    LedgerCommand,
    apply_text_command,
    normalize_text,
    parse_text_command,
)
from src.storage import DatabaseManager


class ParseTextCommandTestCase(unittest.TestCase):
    def test_verb_first_with_unit(self) -> None:
        cmd = parse_text_command("买入 600519 100股 1500")
        self.assertIsNotNone(cmd)
        self.assertEqual(cmd.kind, "trade")
        self.assertEqual(cmd.side, "buy")
        self.assertEqual(cmd.symbol, "600519")
        self.assertEqual(cmd.quantity, 100)
        self.assertEqual(cmd.price, 1500)

    def test_compact_at_sign(self) -> None:
        cmd = parse_text_command("卖出601991 200@4.41")
        self.assertEqual(cmd.side, "sell")
        self.assertEqual(cmd.symbol, "601991")
        self.assertEqual(cmd.quantity, 200)
        self.assertEqual(cmd.price, 4.41)

    def test_code_first(self) -> None:
        cmd = parse_text_command("600515 加仓 300 2.37")
        self.assertEqual(cmd.side, "buy")
        self.assertEqual(cmd.symbol, "600515")
        self.assertEqual(cmd.quantity, 300)

    def test_lot_unit_multiplies_by_100(self) -> None:
        cmd = parse_text_command("买入 600519 1手 1500")
        self.assertEqual(cmd.quantity, 100)

    def test_full_width_and_stars_normalised(self) -> None:
        cmd = parse_text_command("**买入** ０００００１ ５００股 １２.３")
        self.assertIsNotNone(cmd)
        self.assertEqual(cmd.symbol, "000001")
        self.assertEqual(cmd.quantity, 500)
        self.assertEqual(cmd.price, 12.3)
        self.assertEqual(normalize_text("０００００１"), "000001")

    def test_hk_and_us_symbols(self) -> None:
        self.assertEqual(parse_text_command("买入 hk00700 100 300").symbol, "HK00700")
        self.assertEqual(parse_text_command("买入 AAPL 10 190.5").symbol, "AAPL")

    def test_cash_commands(self) -> None:
        cmd = parse_text_command("入金 5000")
        self.assertEqual((cmd.kind, cmd.direction, cmd.amount), ("cash", "in", 5000.0))
        cmd = parse_text_command("出金：2000元")
        self.assertEqual((cmd.kind, cmd.direction, cmd.amount), ("cash", "out", 2000.0))

    def test_query_commands(self) -> None:
        for text in ("/holdings", "持仓", "看看我的持仓", "/positions"):
            self.assertEqual(parse_text_command(text).kind, "query", text)

    def test_ignores_chat_that_is_not_a_command(self) -> None:
        self.assertIsNone(parse_text_command("好的，谢谢"))
        self.assertIsNone(parse_text_command("买入 600519"))  # no qty/price
        self.assertIsNone(parse_text_command(""))


class ApplyTextCommandTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.env_path = Path(self.temp_dir.name) / ".env"
        self.db_path = Path(self.temp_dir.name) / "portfolio_text.db"
        self.env_path.write_text(
            "\n".join(
                [
                    "STOCK_LIST=600519",
                    "GEMINI_API_KEY=test",
                    "ADMIN_AUTH_ENABLED=false",
                    f"DATABASE_PATH={self.db_path}",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        os.environ["ENV_FILE"] = str(self.env_path)
        os.environ["DATABASE_PATH"] = str(self.db_path)
        Config.reset_instance()
        DatabaseManager.reset_instance()
        self.db = DatabaseManager.get_instance()
        self.service = PortfolioService()
        self.account = self.service.create_account(
            name="主账户", broker="东方财富", market="cn", base_currency="CNY"
        )
        self.account_id = self.account["id"]

    def tearDown(self) -> None:
        DatabaseManager.reset_instance()
        Config.reset_instance()
        os.environ.pop("ENV_FILE", None)
        os.environ.pop("DATABASE_PATH", None)
        self.temp_dir.cleanup()

    def test_cash_then_trade_then_query(self) -> None:
        applied = apply_text_command(
            self.service,
            LedgerCommand(kind="cash", direction="in", amount=100000),
            account_id=self.account_id,
        )
        self.assertEqual(applied["status"], "ok")
        self.assertIn("入金", applied["reply"])

        applied = apply_text_command(
            self.service,
            parse_text_command("买入 600519 100股 1500"),
            account_id=self.account_id,
            trade_uid="tg-1-1",
        )
        self.assertEqual(applied["kind"], "trade")
        self.assertEqual(applied["status"], "ok")

        query = apply_text_command(
            self.service,
            LedgerCommand(kind="query"),
            account_id=self.account_id,
        )
        self.assertIn("总权益", query["reply"])
        self.assertIn("600519 100股", query["reply"])

    def test_duplicate_trade_uid_raises_conflict(self) -> None:
        applied = apply_text_command(
            self.service,
            parse_text_command("买入 600519 100股 1500"),
            account_id=self.account_id,
            trade_uid="tg-42-7",
        )
        self.assertEqual(applied["status"], "ok")
        with self.assertRaises(PortfolioConflictError):
            apply_text_command(
                self.service,
                parse_text_command("买入 600519 100股 1500"),
                account_id=self.account_id,
                trade_uid="tg-42-7",
            )

    def test_sell_without_position_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            apply_text_command(
                self.service,
                parse_text_command("卖出 601991 200股 4.41"),
                account_id=self.account_id,
            )

    def test_unknown_account_raises(self) -> None:
        with self.assertRaises(ValueError):
            apply_text_command(
                self.service,
                LedgerCommand(kind="query"),
                account_id=999999,
            )


if __name__ == "__main__":
    unittest.main()
