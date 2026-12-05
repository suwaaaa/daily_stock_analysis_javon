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


class HoldingsTargetMergeTest(unittest.TestCase):
    def test_appends_held_symbols_without_structured_targets(self) -> None:
        from main import _merge_held_symbols_into_targets

        codes, targets, added = _merge_held_symbols_into_targets(
            ["601991", "600515"], None, {"600519": {"quantity": 100}, "601991": {}}
        )

        self.assertEqual(codes, ["601991", "600515", "600519"])
        self.assertIsNone(targets)
        self.assertEqual(added, ["600519"])

    def test_keeps_targets_aligned_when_structured_targets_exist(self) -> None:
        from main import _merge_held_symbols_into_targets

        existing = ["sh000016"]
        target = object()
        codes, targets, added = _merge_held_symbols_into_targets(
            existing, [target], {"600519": {"quantity": 100}}
        )

        self.assertEqual(codes, ["sh000016", "600519"])
        self.assertEqual(len(targets), 2)
        self.assertIs(targets[0], target)
        self.assertIsNone(targets[1])
        self.assertEqual(added, ["600519"])

    def test_no_change_when_holdings_already_covered(self) -> None:
        from main import _merge_held_symbols_into_targets

        codes, targets, added = _merge_held_symbols_into_targets(
            ["600519"], ["t"], {"600519": {"quantity": 100}}
        )

        self.assertEqual(codes, ["600519"])
        self.assertEqual(targets, ["t"])
        self.assertEqual(added, [])


class PositionSummaryInjectionTest(unittest.TestCase):
    def _pipeline(self):
        return object.__new__(StockAnalysisPipeline)

    def test_summary_prepended_with_real_numbers(self) -> None:
        from types import SimpleNamespace

        result = SimpleNamespace(dashboard={"core_conclusion": {}})
        self._pipeline()._apply_portfolio_position_summary(
            result,
            portfolio_context={"quantity": 100, "avg_cost": 1400.0},
            realtime_quote=SimpleNamespace(price=1485.0),
            report_language="zh",
        )

        advice = result.dashboard["core_conclusion"]["position_advice"]["has_position"]
        self.assertIn("持仓100股", advice)
        self.assertIn("成本1400.00", advice)
        self.assertIn("现价1485.00", advice)
        self.assertIn("+8500.00", advice)
        self.assertIn("+6.07%", advice)

    def test_summary_keeps_model_advice_after_it(self) -> None:
        from types import SimpleNamespace

        result = SimpleNamespace(
            dashboard={"core_conclusion": {"position_advice": {"has_position": "模型建议"}}}
        )
        self._pipeline()._apply_portfolio_position_summary(
            result,
            portfolio_context={"quantity": 200, "avg_cost": 10.0},
            realtime_quote=SimpleNamespace(price=9.0),
            report_language="en",
        )

        advice = result.dashboard["core_conclusion"]["position_advice"]["has_position"]
        self.assertTrue(advice.startswith("Holding 200 at cost 10.00"))
        self.assertIn("模型建议", advice)
        self.assertIn("-200.00", advice)

    def test_falls_back_to_daily_close_when_quote_is_missing(self) -> None:
        from types import SimpleNamespace

        result = SimpleNamespace(dashboard={})
        self._pipeline()._apply_portfolio_position_summary(
            result,
            portfolio_context={"quantity": 100, "avg_cost": 1400.0},
            realtime_quote=None,
            report_language="zh",
            fallback_price=1450.0,
        )

        advice = result.dashboard["core_conclusion"]["position_advice"]["has_position"]
        self.assertIn("现价1450.00", advice)
        self.assertIn("+5000.00", advice)

    def test_skips_without_price_or_quantity(self) -> None:
        from types import SimpleNamespace

        result = SimpleNamespace(dashboard={})
        pipeline = self._pipeline()

        pipeline._apply_portfolio_position_summary(
            result, portfolio_context={"quantity": 100, "avg_cost": 1400.0},
            realtime_quote=None, report_language="zh",
        )
        pipeline._apply_portfolio_position_summary(
            result, portfolio_context={"quantity": 0, "avg_cost": 1400.0},
            realtime_quote=SimpleNamespace(price=1485.0), report_language="zh",
        )

        self.assertNotIn("position_advice", result.dashboard.get("core_conclusion", {}))


if __name__ == "__main__":
    unittest.main()
