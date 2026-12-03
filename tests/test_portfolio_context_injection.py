# -*- coding: utf-8 -*-
"""Tests for per-stock portfolio context injection into daily analysis."""

from __future__ import annotations

import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from main import _resolve_daily_portfolio_contexts, parse_arguments
from src.core.pipeline import StockAnalysisPipeline


class PipelinePerCodeContextTest(unittest.TestCase):
    def _pipeline(self) -> StockAnalysisPipeline:
        return object.__new__(StockAnalysisPipeline)

    def test_per_code_context_wins_over_single_context(self) -> None:
        pipeline = self._pipeline()
        pipeline.portfolio_context_by_code = {"600519": {"quantity": 100.0}}
        pipeline.portfolio_context = {"quantity": 1.0}

        self.assertEqual(pipeline._resolve_portfolio_context("600519"), {"quantity": 100.0})
        self.assertEqual(pipeline._resolve_portfolio_context("000001"), {"quantity": 1.0})

    def test_without_any_context_returns_none(self) -> None:
        pipeline = self._pipeline()
        pipeline.portfolio_context_by_code = None
        pipeline.portfolio_context = None

        self.assertIsNone(pipeline._resolve_portfolio_context("600519"))

    def test_missing_attributes_are_tolerated(self) -> None:
        pipeline = self._pipeline()
        self.assertIsNone(pipeline._resolve_portfolio_context("600519"))


class DailyPortfolioContextFlagTest(unittest.TestCase):
    def test_flag_defaults_to_off(self) -> None:
        args = parse_arguments([])
        self.assertFalse(args.with_portfolio)

    def test_flag_enables_injection(self) -> None:
        args = parse_arguments(["--with-portfolio"])
        self.assertTrue(args.with_portfolio)

    def test_helper_returns_none_without_flag(self) -> None:
        args = SimpleNamespace(with_portfolio=False, dry_run=False)
        with patch("src.services.portfolio_service.PortfolioService") as service_cls:
            self.assertIsNone(_resolve_daily_portfolio_contexts(args, stock_codes=["600519"]))
            service_cls.assert_not_called()

    def test_helper_returns_none_for_empty_targets_or_dry_run(self) -> None:
        enabled = SimpleNamespace(with_portfolio=True, dry_run=False)
        self.assertIsNone(_resolve_daily_portfolio_contexts(enabled, stock_codes=[]))
        self.assertIsNone(_resolve_daily_portfolio_contexts(enabled, stock_codes=None))

        dry = SimpleNamespace(with_portfolio=True, dry_run=True)
        self.assertIsNone(_resolve_daily_portfolio_contexts(dry, stock_codes=["600519"]))

    def test_helper_returns_contexts_from_service(self) -> None:
        args = SimpleNamespace(with_portfolio=True, dry_run=False)
        contexts = {"600519": {"quantity": 100.0, "avg_cost": 1400.0}}
        with patch("src.services.portfolio_service.PortfolioService") as service_cls:
            service_cls.return_value.resolve_position_contexts.return_value = contexts
            result = _resolve_daily_portfolio_contexts(args, stock_codes=["600519", "000001"])

        self.assertEqual(result, contexts)
        service_cls.return_value.resolve_position_contexts.assert_called_once_with(["600519", "000001"])

    def test_helper_fails_open_when_ledger_is_unavailable(self) -> None:
        args = SimpleNamespace(with_portfolio=True, dry_run=False)
        with patch("src.services.portfolio_service.PortfolioService") as service_cls:
            service_cls.return_value.resolve_position_contexts.side_effect = RuntimeError("db down")
            self.assertIsNone(_resolve_daily_portfolio_contexts(args, stock_codes=["600519"]))

    def test_empty_result_returns_none(self) -> None:
        args = SimpleNamespace(with_portfolio=True, dry_run=False)
        with patch("src.services.portfolio_service.PortfolioService") as service_cls:
            service_cls.return_value.resolve_position_contexts.return_value = {}
            self.assertIsNone(_resolve_daily_portfolio_contexts(args, stock_codes=["600519"]))


class DispatchedHoldingsPayloadTest(unittest.TestCase):
    def test_contexts_from_payload_string(self) -> None:
        from src.services.portfolio_position_import import contexts_from_holdings_payload

        payload = {
            "as_of": "2026-12-03",
            "source": "telegram",
            "holdings": [
                {"symbol": "600519", "name": "贵州茅台", "quantity": 100, "avg_cost": 1400.0, "market": "cn"},
                {"symbol": "00700", "quantity": 200, "cost_price": 380.0},
            ],
        }
        contexts = contexts_from_holdings_payload(json.dumps(payload))

        self.assertEqual(set(contexts), {"600519", "00700"})
        self.assertEqual(contexts["600519"]["quantity"], 100.0)
        self.assertAlmostEqual(contexts["600519"]["avg_cost"], 1400.0)
        self.assertAlmostEqual(contexts["600519"]["total_cost"], 140000.0)
        self.assertEqual(contexts["00700"]["market"], "hk")

    def test_invalid_rows_are_skipped(self) -> None:
        from src.services.portfolio_position_import import contexts_from_holdings_payload

        payload = {"holdings": [{"symbol": "600519"}, {"quantity": 10}, "junk"]}
        self.assertEqual(contexts_from_holdings_payload(payload), {})

    def test_malformed_payload_raises(self) -> None:
        from src.services.portfolio_position_import import contexts_from_holdings_payload

        with self.assertRaises(ValueError):
            contexts_from_holdings_payload("[1, 2]")
        with self.assertRaises(ValueError):
            contexts_from_holdings_payload("{not json}")

    def test_main_prefers_dispatched_payload_over_ledger(self) -> None:
        args = SimpleNamespace(with_portfolio=True, dry_run=False)
        payload = json.dumps(
            {"holdings": [{"symbol": "600519", "quantity": 100, "avg_cost": 1400.0}]}
        )
        with patch.dict(os.environ, {"PORTFOLIO_HOLDINGS_JSON": payload}, clear=False), \
             patch("src.services.portfolio_service.PortfolioService") as service_cls:
            contexts = _resolve_daily_portfolio_contexts(args, stock_codes=["600519"])

        service_cls.assert_not_called()
        self.assertEqual(contexts["600519"]["quantity"], 100.0)

    def test_main_ignores_invalid_dispatched_payload(self) -> None:
        args = SimpleNamespace(with_portfolio=True, dry_run=False)
        with patch.dict(os.environ, {"PORTFOLIO_HOLDINGS_JSON": "{bad"}, clear=False), \
             patch("src.services.portfolio_service.PortfolioService") as service_cls:
            self.assertIsNone(_resolve_daily_portfolio_contexts(args, stock_codes=["600519"]))
        service_cls.assert_not_called()


if __name__ == "__main__":
    unittest.main()
