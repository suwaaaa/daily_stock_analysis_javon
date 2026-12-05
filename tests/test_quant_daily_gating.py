# -*- coding: utf-8 -*-
"""Daily runs no longer persist quant history unless explicitly enabled."""

from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from src.core.pipeline import StockAnalysisPipeline, _quant_history_enabled

QUANT = {
    "sufficient_data": True,
    "bars_analyzed": 120,
    "atr_pct": 2.1,
    "hv_20_annualized_pct": 28.3,
    "max_drawdown_60_pct": -12.4,
    "dist_from_high_60_pct": -3.1,
    "roc_5_pct": 1.2,
    "roc_20_pct": 8.6,
    "roc_60_pct": 12.0,
    "mfi_14": 55.2,
    "adx_14": 27.5,
    "quant_regime": "trend_up",
    "quant_composite_score": 68,
}


def _pipeline() -> StockAnalysisPipeline:
    pipeline = object.__new__(StockAnalysisPipeline)
    pipeline.config = SimpleNamespace(report_language="zh")
    return pipeline


def _trend(quant=None):
    return SimpleNamespace(quant_factors=dict(quant or QUANT))


def _result():
    return SimpleNamespace(code="600519", current_price=1500.0, dashboard=None)


class QuantDailyGatingTest(unittest.TestCase):
    def setUp(self) -> None:
        self._old = os.environ.pop("QUANT_HISTORY_ENABLED", None)
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        os.environ.pop("QUANT_HISTORY_ENABLED", None)
        if self._old is not None:
            os.environ["QUANT_HISTORY_ENABLED"] = self._old

    def test_flag_defaults_to_disabled(self) -> None:
        self.assertFalse(_quant_history_enabled())
        for value in ("1", "true", "Yes", "on"):
            os.environ["QUANT_HISTORY_ENABLED"] = value
            self.assertTrue(_quant_history_enabled())

    def test_daily_run_does_not_write_history_by_default(self) -> None:
        with patch(
            "src.repositories.quant_history_repo.QuantHistoryRepository"
        ) as repo_cls:
            _pipeline()._persist_quant_daily(_result(), _trend())

        repo_cls.assert_not_called()

    def test_daily_run_writes_history_when_enabled(self) -> None:
        os.environ["QUANT_HISTORY_ENABLED"] = "true"
        with patch(
            "src.repositories.quant_history_repo.QuantHistoryRepository"
        ) as repo_cls:
            _pipeline()._persist_quant_daily(_result(), _trend())

        repo_cls.return_value.upsert_quant_daily.assert_called_once()

    def test_outlook_still_renders_without_persisting(self) -> None:
        result = _result()
        with patch(
            "src.repositories.quant_history_repo.QuantHistoryRepository"
        ) as repo_cls:
            _pipeline()._apply_outlook(result, _trend())

        self.assertIn("outlook", result.dashboard or {})
        repo_cls.assert_not_called()

    def test_outlook_persists_when_enabled(self) -> None:
        os.environ["QUANT_HISTORY_ENABLED"] = "true"
        result = _result()
        with patch(
            "src.repositories.quant_history_repo.QuantHistoryRepository"
        ) as repo_cls:
            _pipeline()._apply_outlook(result, _trend())

        repo_cls.return_value.save_forecast.assert_called_once()


if __name__ == "__main__":
    unittest.main()
