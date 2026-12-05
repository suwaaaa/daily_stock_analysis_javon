# -*- coding: utf-8 -*-
"""The rendered report must show the user's real holding numbers."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from src.analyzer import AnalysisResult
from src.core.pipeline import StockAnalysisPipeline
from src.notification import NotificationService


def _result() -> AnalysisResult:
    return AnalysisResult(
        code="600519",
        name="贵州茅台",
        sentiment_score=62,
        trend_prediction="震荡",
        operation_advice="持有",
        report_language="zh",
        dashboard={
            "core_conclusion": {
                "position_advice": {
                    "no_position": "空仓观望",
                    # Decision guardrails wrote generic wording first; the
                    # last-step summary must still win.
                    "has_position": "持仓以关键支撑为风控线。",
                }
            }
        },
    )


class PortfolioReportRenderTest(unittest.TestCase):
    def _pipeline(self) -> StockAnalysisPipeline:
        pipeline = object.__new__(StockAnalysisPipeline)
        pipeline.config = SimpleNamespace(report_language="zh")
        return pipeline

    def test_position_summary_keeps_numbers_and_model_wording(self) -> None:
        result = _result()
        self._pipeline()._apply_portfolio_position_summary(
            result,
            portfolio_context={"quantity": 100, "avg_cost": 1400.0, "market": "cn"},
            realtime_quote=SimpleNamespace(price=1485.0),
            report_language="zh",
        )

        advice = result.dashboard["core_conclusion"]["position_advice"]["has_position"]
        self.assertIn("持仓100股", advice)
        self.assertIn("成本1400.00", advice)
        self.assertIn("浮盈+8500.00", advice)
        self.assertIn("持仓以关键支撑为风控线", advice)

    def test_wechat_dashboard_renders_the_numbers(self) -> None:
        result = _result()
        self._pipeline()._apply_portfolio_position_summary(
            result,
            portfolio_context={"quantity": 100, "avg_cost": 1400.0, "market": "cn"},
            realtime_quote=SimpleNamespace(price=1485.0),
            report_language="zh",
        )

        text = NotificationService().generate_wechat_dashboard([result])
        lines = [line for line in text.splitlines() if "💼" in line or "持仓者" in line]

        self.assertTrue(lines, "wechat dashboard omitted the position advice")
        self.assertIn("成本1400.00", lines[0])
        self.assertIn("浮盈+8500.00", lines[0])


if __name__ == "__main__":
    unittest.main()
