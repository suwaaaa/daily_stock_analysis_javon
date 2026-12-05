# -*- coding: utf-8 -*-
"""The earnings outlook must fall back to disclosed estimates/flash reports."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from src.core.pipeline import StockAnalysisPipeline


def _pipeline() -> StockAnalysisPipeline:
    return object.__new__(StockAnalysisPipeline)


def _result(earnings_data, *, dashboard=None, language="zh"):
    return SimpleNamespace(
        dashboard=dashboard,
        report_language=language,
        fundamental_context={"earnings": {"status": "partial", "data": earnings_data}},
    )


class EarningsOutlookFallbackTest(unittest.TestCase):
    def test_fills_from_disclosed_forecast_and_quick_report(self) -> None:
        result = _result(
            {
                "forecast_summary": "预计净利润同比增长30%-50%",
                "quick_report_summary": "营业收入同比+20%；净利润同比+35%",
            }
        )

        _pipeline()._apply_earnings_outlook_fallback(result)

        outlook = result.dashboard["intelligence"]["earnings_outlook"]
        self.assertIn("业绩预告", outlook)
        self.assertIn("业绩快报", outlook)
        self.assertEqual(
            result.dashboard["intelligence"]["earnings_outlook_source"],
            "fundamental_pipeline",
        )

    def test_keeps_llm_outlook_when_present(self) -> None:
        dashboard = {"intelligence": {"earnings_outlook": "模型给出的业绩展望"}}
        result = _result({"forecast_summary": "预计增长"}, dashboard=dashboard)

        _pipeline()._apply_earnings_outlook_fallback(result)

        self.assertEqual(
            result.dashboard["intelligence"]["earnings_outlook"], "模型给出的业绩展望"
        )
        self.assertNotIn(
            "earnings_outlook_source", result.dashboard["intelligence"]
        )

    def test_no_disclosure_keeps_dashboard_untouched(self) -> None:
        result = _result({"financial_report": {"report_date": "2025-09-30"}})

        _pipeline()._apply_earnings_outlook_fallback(result)

        self.assertIsNone(result.dashboard)

    def test_missing_fundamental_context_is_safe(self) -> None:
        result = SimpleNamespace(
            dashboard={"intelligence": {}},
            report_language="zh",
            fundamental_context=None,
        )

        _pipeline()._apply_earnings_outlook_fallback(result)

        self.assertEqual(result.dashboard["intelligence"], {})

    def test_english_report_uses_english_labels(self) -> None:
        result = _result({"quick_report_summary": "Revenue +20%"}, language="en")

        _pipeline()._apply_earnings_outlook_fallback(result)

        outlook = result.dashboard["intelligence"]["earnings_outlook"]
        self.assertIn("Earnings flash report", outlook)


if __name__ == "__main__":
    unittest.main()
