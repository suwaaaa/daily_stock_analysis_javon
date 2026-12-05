# -*- coding: utf-8 -*-
"""Quant factors must be persisted into the result dashboard (history/archive)."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from src.core.pipeline import StockAnalysisPipeline


def _pipeline() -> StockAnalysisPipeline:
    return object.__new__(StockAnalysisPipeline)


QUANT = {
    "sufficient_data": True,
    "bars_analyzed": 120,
    "atr_pct": 2.1,
    "hv_20_annualized_pct": 28.3,
    "max_drawdown_60_pct": -12.4,
    "dist_from_high_60_pct": -3.1,
    "roc_20_pct": 8.6,
    "mfi_14": 55.2,
    "quant_regime": "trend_up",
    "atr_stop_loss_long": 13.2,
    "unknown_key": "ignored",
}


class QuantSnapshotTest(unittest.TestCase):
    def test_curated_factors_are_written_to_dashboard(self) -> None:
        result = SimpleNamespace(dashboard=None)
        _pipeline()._apply_quant_snapshot(
            result, SimpleNamespace(quant_factors=QUANT)
        )

        quant = result.dashboard["data_perspective"]["quant"]
        self.assertEqual(quant["atr_pct"], 2.1)
        self.assertEqual(quant["hv_20_annualized_pct"], 28.3)
        self.assertEqual(quant["max_drawdown_60_pct"], -12.4)
        self.assertNotIn("unknown_key", quant)

    def test_insufficient_history_is_not_persisted(self) -> None:
        result = SimpleNamespace(dashboard=None)
        _pipeline()._apply_quant_snapshot(
            result,
            SimpleNamespace(quant_factors={"sufficient_data": False, "atr_pct": 0.0}),
        )
        self.assertIsNone(result.dashboard)

    def test_missing_or_empty_quant_is_ignored(self) -> None:
        result = SimpleNamespace(dashboard={"data_perspective": {}})
        pipeline = _pipeline()

        pipeline._apply_quant_snapshot(result, SimpleNamespace(quant_factors=None))
        pipeline._apply_quant_snapshot(result, SimpleNamespace(quant_factors={}))

        self.assertEqual(result.dashboard, {"data_perspective": {}})

    def test_existing_dashboard_fields_are_preserved(self) -> None:
        result = SimpleNamespace(
            dashboard={"data_perspective": {"trend_status": {"ma_alignment": "多头排列"}}}
        )
        _pipeline()._apply_quant_snapshot(
            result, SimpleNamespace(quant_factors=QUANT)
        )

        data = result.dashboard["data_perspective"]
        self.assertEqual(data["trend_status"]["ma_alignment"], "多头排列")
        self.assertEqual(data["quant"]["atr_pct"], 2.1)


if __name__ == "__main__":
    unittest.main()
