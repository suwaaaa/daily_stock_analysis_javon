# -*- coding: utf-8 -*-
"""Portfolio values must reach the analysis prompt (quantity, cost, PnL)."""

from __future__ import annotations

import unittest

from src.analysis_context_pack_prompt import format_analysis_context_pack_prompt_section


def _pack(portfolio_status: str = "available", items: dict | None = None) -> dict:
    item = {"status": portfolio_status, "value": None}
    return {
        "subject": {"code": "600519", "stock_name": "贵州茅台", "market": "cn"},
        "pack_version": "1",
        "blocks": {
            "quote": {"status": "available", "items": {}},
            "portfolio": {
                "status": portfolio_status,
                "items": items if items is not None else {},
            },
        },
        "metadata": {},
        "data_quality": {"overall_score": 80, "level": "good", "limitations": []},
    }


PORTFOLIO_ITEMS = {
    "quantity": {"status": "available", "value": 100},
    "avg_cost": {"status": "available", "value": 1400.5},
    "total_cost": {"status": "available", "value": 140050.0},
    "unrealized_pnl_base": {"status": "available", "value": 8450.0},
    "unrealized_pnl_pct": {"status": "available", "value": 6.03},
    "currency": {"status": "available", "value": "CNY"},
}


class PortfolioPromptSectionTest(unittest.TestCase):
    def test_chinese_prompt_contains_quantity_cost_and_rule(self) -> None:
        section = format_analysis_context_pack_prompt_section(_pack(items=PORTFOLIO_ITEMS))

        self.assertIn("持仓: available", section)
        self.assertIn("数量 100", section)
        self.assertIn("平均成本 1400.5", section)
        self.assertIn("持仓成本 140050", section)
        self.assertIn("浮动盈亏 8450", section)
        self.assertIn("6.03", section)
        self.assertIn("CNY", section)
        self.assertIn("持仓规则", section)
        self.assertIn("不得只给泛化建议", section)

    def test_english_prompt_contains_positions(self) -> None:
        section = format_analysis_context_pack_prompt_section(
            _pack(items=PORTFOLIO_ITEMS), report_language="en"
        )

        self.assertIn("portfolio: available", section)
        self.assertIn("quantity 100", section)
        self.assertIn("avg cost 1400.5", section)
        self.assertIn("Position rule", section)

    def test_missing_portfolio_block_renders_no_position_lines(self) -> None:
        section = format_analysis_context_pack_prompt_section(
            _pack(portfolio_status="missing")
        )

        self.assertNotIn("持仓上下文", section)
        self.assertNotIn("持仓规则", section)

    def test_missing_price_keeps_the_position_and_notes_the_gap(self) -> None:
        items = dict(PORTFOLIO_ITEMS)
        items["price_available"] = {"status": "missing", "value": False}
        section = format_analysis_context_pack_prompt_section(_pack(items=items))

        self.assertIn("数量 100", section)
        self.assertIn("现价不可用", section)

    def test_empty_portfolio_items_render_no_position_lines(self) -> None:
        section = format_analysis_context_pack_prompt_section(_pack(items={}))

        self.assertNotIn("持仓上下文", section)

    def test_quantity_only_still_renders(self) -> None:
        items = {"quantity": {"status": "available", "value": 200}}
        section = format_analysis_context_pack_prompt_section(_pack(items=items))

        self.assertIn("数量 200", section)
        self.assertNotIn("平均成本", section)

    def test_unsupported_status_is_skipped(self) -> None:
        section = format_analysis_context_pack_prompt_section(
            _pack(portfolio_status="not_supported", items=PORTFOLIO_ITEMS)
        )

        self.assertNotIn("持仓上下文", section)


class BuilderToPromptTest(unittest.TestCase):
    """The real builder path must surface the holding values in the prompt."""

    def test_built_pack_renders_position_numbers(self) -> None:
        from src.services.analysis_context_builder import (
            AnalysisContextBuilder,
            PipelineAnalysisArtifacts,
        )

        artifacts = PipelineAnalysisArtifacts(
            code="600519",
            stock_name="贵州茅台",
            market="cn",
            phase={"market": "cn", "phase": "intraday"},
            base_context={
                "code": "600519",
                "stock_name": "贵州茅台",
                "date": "2026-12-05",
                "today": {"date": "2026-12-05", "close": 1450.0},
                "yesterday": {"date": "2026-12-04", "close": 1440.0},
            },
            enhanced_context={},
            realtime_quote=None,
            trend_result=None,
            chip_data=None,
            fundamental_context=None,
            news_context=None,
            news_result_count=None,
            metadata={"query_id": "q", "trigger_source": "cli"},
            portfolio_context={
                "account_name": "telegram import",
                "symbol": "600519",
                "market": "cn",
                "quantity": 300,
                "avg_cost": 1420.0,
                "total_cost": 426000.0,
                "cost_method": "screenshot",
            },
        )

        pack = AnalysisContextBuilder.build(artifacts)
        section = format_analysis_context_pack_prompt_section(pack)

        self.assertIn("数量 300", section)
        self.assertIn("平均成本 1420", section)
        self.assertIn("持仓规则", section)


if __name__ == "__main__":
    unittest.main()
