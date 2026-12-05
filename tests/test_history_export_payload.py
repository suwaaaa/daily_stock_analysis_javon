# -*- coding: utf-8 -*-
"""Payload contract for the history archive exporter."""

from __future__ import annotations

import importlib.util
import json
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "export_history_for_archive.py"
_spec = importlib.util.spec_from_file_location("export_history_for_archive", _SCRIPT)
exporter = importlib.util.module_from_spec(_spec)
assert _spec and _spec.loader
_spec.loader.exec_module(exporter)


def _row(**overrides):
    dashboard = {
        "core_conclusion": {
            "position_advice": {"has_position": "持仓100股 成本1400.00 浮盈+8500.00"}
        },
        "data_perspective": {
            "trend_status": {"ma_alignment": "多头排列", "trend_score": 78},
            "volume_analysis": {"volume_ratio": 1.35, "volume_status": "放量"},
            "chip_structure": {"chip_health": "健康"},
            "quant": {"atr_pct": 2.1, "max_drawdown_60_pct": -12.4},
        },
        "battle_plan": {"sniper_points": {"ideal_buy": 1440, "stop_loss": 1380, "take_profit": 1560}},
    }
    raw_result = {"action": "hold", "action_label": "持有", "dashboard": dashboard}
    data = dict(
        id=7,
        query_id="q-1",
        code="600519",
        name="贵州茅台",
        report_type="simple",
        created_at=datetime(2026, 12, 5, 11, 20, 0),
        sentiment_score=68,
        trend_prediction="看多",
        operation_advice="持有",
        analysis_summary="结构偏多，持有观察" * 60,
        raw_result=json.dumps(raw_result, ensure_ascii=False),
        context_snapshot=json.dumps({}, ensure_ascii=False),
    )
    data.update(overrides)
    return SimpleNamespace(**data)


class BuildRecordTest(unittest.TestCase):
    def test_extracts_dashboard_fields(self) -> None:
        record = exporter.build_record(_row())

        self.assertEqual(record["code"], "600519")
        self.assertEqual(record["action"], "hold")
        self.assertEqual(record["technical"]["trend_status"]["ma_alignment"], "多头排列")
        self.assertEqual(record["quant"]["atr_pct"], 2.1)
        self.assertEqual(record["sniper"]["stop_loss"], 1380)
        self.assertIn("持仓100股", record["position_advice"])

    def test_summary_is_truncated(self) -> None:
        record = exporter.build_record(_row())
        self.assertLessEqual(len(record["analysis_summary"]), exporter.SUMMARY_LIMIT)

    def test_quant_falls_back_to_context_snapshot(self) -> None:
        raw = json.loads(_row().raw_result)
        raw["dashboard"]["data_perspective"].pop("quant")
        snapshot = {
            "enhanced_context": {
                "trend_analysis": {"quant_factors": {"atr_pct": 3.3, "hv_20_annualized_pct": 25.0}}
            }
        }
        record = exporter.build_record(
            _row(
                raw_result=json.dumps(raw, ensure_ascii=False),
                context_snapshot=json.dumps(snapshot, ensure_ascii=False),
            )
        )
        self.assertEqual(record["quant"]["atr_pct"], 3.3)

    def test_malformed_json_does_not_crash(self) -> None:
        record = exporter.build_record(_row(raw_result="{bad", context_snapshot="nope"))
        self.assertEqual(record["code"], "600519")
        self.assertEqual(record["quant"], {})

    def test_outlook_is_compacted_into_the_record(self) -> None:
        raw = json.loads(_row().raw_result)
        raw["dashboard"]["outlook"] = {
            "horizon_days": 20,
            "probabilities": {"up": 0.52, "flat": 0.24, "down": 0.24},
            "support": 1380.0,
            "resistance": 1560.0,
            "trigger": "放量站上 1560" * 40,
            "invalidation": "跌破 1380",
            "confidence": "medium",
            "model_version": "outlook-v1",
            "language": "zh",
        }
        record = exporter.build_record(_row(raw_result=json.dumps(raw, ensure_ascii=False)))

        self.assertEqual(record["outlook"]["probabilities"]["up"], 0.52)
        self.assertEqual(record["outlook"]["support"], 1380.0)
        self.assertLessEqual(len(record["outlook"]["trigger"]), 160)
        self.assertNotIn("language", record["outlook"])

    def test_missing_outlook_becomes_none(self) -> None:
        record = exporter.build_record(_row())
        self.assertIsNone(record["outlook"])

    def test_payload_shape_is_versioned(self) -> None:
        payload = exporter.build_payload([_row()], run_id="1", run_number="17", commit="abc")
        self.assertEqual(payload["schema_version"], exporter.SCHEMA_VERSION)
        self.assertEqual(payload["run_id"], "1")
        self.assertEqual(len(payload["records"]), 1)


if __name__ == "__main__":
    unittest.main()
