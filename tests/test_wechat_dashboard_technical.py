# -*- coding: utf-8 -*-
"""WeCom dashboard must carry the technical view (MA / volume / chip)."""

from __future__ import annotations

import unittest

from src.analyzer import AnalysisResult
from src.notification import NotificationService


def _result(data_perspective: dict, *, ma_analysis: str = "", volume_analysis: str = "") -> AnalysisResult:
    return AnalysisResult(
        code="600519",
        name="贵州茅台",
        sentiment_score=68,
        trend_prediction="看多",
        operation_advice="持有",
        report_language="zh",
        ma_analysis=ma_analysis,
        volume_analysis=volume_analysis,
        dashboard={
            "core_conclusion": {"one_sentence": "结构偏多，持有观察"},
            "data_perspective": data_perspective,
        },
    )


class WechatDashboardTechnicalTest(unittest.TestCase):
    def _render(self, result: AnalysisResult) -> str:
        return NotificationService().generate_wechat_dashboard([result])

    def test_structured_technical_view_is_rendered(self) -> None:
        text = self._render(
            _result(
                {
                    "trend_status": {
                        "ma_alignment": "多头排列",
                        "is_bullish": True,
                        "trend_score": 78,
                    },
                    "volume_analysis": {
                        "volume_ratio": 1.35,
                        "volume_status": "放量",
                        "turnover_rate": 2.4,
                    },
                    "chip_structure": {
                        "profit_ratio": "0.82",
                        "avg_cost": "1400",
                        "concentration": "中",
                        "chip_health": "健康",
                    },
                }
            )
        )

        self.assertIn("均线排列: 多头排列", text)
        self.assertIn("趋势强度: 78/100", text)
        self.assertIn("量比 1.35", text)
        self.assertIn("换手率 2.4%", text)
        self.assertIn("筹码: 0.82 | 1400 | 中", text)

    def test_falls_back_to_model_text_when_structured_data_missing(self) -> None:
        text = self._render(
            _result(
                {"trend_status": {}, "volume_analysis": {}},
                ma_analysis="均线多头排列，MA5 上穿 MA10",
                volume_analysis="量能温和放大，主力净流入",
            )
        )

        self.assertIn("均线多头排列", text)
        self.assertIn("量能温和放大", text)

    def test_chip_unavailable_reason_is_disclosed(self) -> None:
        text = self._render(
            _result({"chip_structure": {}, "chip_unavailable_reason": "筹码分布功能未启用"})
        )

        self.assertIn("筹码: 筹码分布功能未启用", text)

    def test_missing_technical_data_adds_nothing(self) -> None:
        text = self._render(_result({}))
        self.assertNotIn("均线排列", text)
        self.assertNotIn("量比", text)


if __name__ == "__main__":
    unittest.main()
