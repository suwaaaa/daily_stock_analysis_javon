# -*- coding: utf-8 -*-
"""Manual quant runs: factor backfill, idempotent re-runs and settlement."""

from __future__ import annotations

import os
import tempfile
import unittest
import pandas as pd

from src.config import Config
from src.repositories.quant_history_repo import QuantHistoryRepository
from src.services.quant_run_service import (
    run_quant_batch,
    settle_due_forecasts,
    settle_outcome,
)
from src.storage import DatabaseManager


def _bars(count: int = 80, start: float = 100.0, step: float = 1.0) -> pd.DataFrame:
    dates = pd.bdate_range("2026-09-01", periods=count)
    closes = [start + step * index for index in range(count)]
    return pd.DataFrame(
        {
            "date": dates,
            "open": closes,
            "high": [value * 1.01 for value in closes],
            "low": [value * 0.99 for value in closes],
            "close": closes,
            "volume": [1_000_000 for _ in closes],
        }
    )


class QuantRunServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_path = os.environ.get("DATABASE_PATH")
        os.environ["DATABASE_PATH"] = os.path.join(self._tmp.name, "quant-run.db")
        Config.reset_instance()
        DatabaseManager.reset_instance()
        self.repo = QuantHistoryRepository(DatabaseManager.get_instance())

    def tearDown(self) -> None:
        DatabaseManager.reset_instance()
        Config.reset_instance()
        if self._old_path is None:
            os.environ.pop("DATABASE_PATH", None)
        else:
            os.environ["DATABASE_PATH"] = self._old_path
        self._tmp.cleanup()

    def _run(self, bars, **kwargs):
        kwargs.setdefault("days", 12)
        return run_quant_batch(
            ["600519"],
            bars_loader=lambda code, days: bars,
            repo=self.repo,
            settle=kwargs.pop("settle", False),
            **kwargs,
        )

    def test_backfill_writes_one_row_per_trading_day(self) -> None:
        stats = self._run(_bars())

        self.assertEqual(stats["series_written"], 12)
        self.assertEqual(stats["errors"], 0)
        series = self.repo.list_quant_series("600519")
        self.assertEqual(len(series), 12)
        self.assertIsNotNone(series[-1]["atr_pct"])

    def test_rerun_is_idempotent(self) -> None:
        self._run(_bars())
        stats = self._run(_bars())

        self.assertEqual(stats["series_written"], 12)
        self.assertEqual(len(self.repo.list_quant_series("600519")), 12)

    def test_short_history_is_skipped_not_written(self) -> None:
        stats = self._run(_bars(count=10))

        self.assertEqual(stats["series_written"], 0)
        self.assertEqual(stats["series_skipped"], 1)
        self.assertEqual(self.repo.list_quant_series("600519"), [])

    def test_missing_bars_count_as_error(self) -> None:
        stats = run_quant_batch(
            ["600519"], days=12, bars_loader=lambda code, days: None, repo=self.repo, settle=False
        )

        self.assertEqual(stats["errors"], 1)
        self.assertEqual(stats["series_written"], 0)

    def test_as_of_caps_the_backfill(self) -> None:
        bars = _bars()
        cutoff = str(bars["date"].iloc[-6].date())
        stats = self._run(bars, as_of=cutoff)

        series = self.repo.list_quant_series("600519")
        self.assertTrue(series)
        self.assertTrue(all(row["trade_date"] <= cutoff for row in series))
        self.assertEqual(len(series), stats["series_written"])

    def test_settlement_fills_matured_forecasts(self) -> None:
        bars = _bars()
        start = str(bars["date"].iloc[0].date())
        ref_close = float(bars["close"].iloc[0])
        self.assertTrue(
            self.repo.save_forecast(
                start,
                "600519",
                {
                    "horizon_days": 5,
                    "probabilities": {"up": 0.6, "flat": 0.25, "down": 0.15},
                    "confidence": "中",
                    "model_version": "outlook-v1",
                },
                ref_close=ref_close,
            )
        )

        stats = settle_due_forecasts(
            as_of=str(bars["date"].iloc[-1].date()),
            bars_loader=lambda code, days: bars,
            repo=self.repo,
        )

        self.assertEqual(stats["settled"], 1)
        self.assertEqual(self.repo.list_unsettled_forecasts(), [])
        settled = self.repo.list_forecasts(code="600519")[0]
        self.assertIsNotNone(settled["settled_close"])
        self.assertGreater(settled["realized_return_pct"], 0)
        self.assertTrue(settled["hit"])

    def test_settlement_skips_immature_horizon(self) -> None:
        bars = _bars(count=25)
        start = str(bars["date"].iloc[-2].date())
        self.assertTrue(
            self.repo.save_forecast(
                start,
                "600519",
                {
                    "horizon_days": 20,
                    "probabilities": {"up": 0.5, "flat": 0.3, "down": 0.2},
                    "model_version": "outlook-v1",
                },
                ref_close=float(bars["close"].iloc[-2]),
            )
        )

        stats = settle_due_forecasts(
            as_of=str(bars["date"].iloc[-1].date()),
            bars_loader=lambda code, days: bars,
            repo=self.repo,
        )

        self.assertEqual(stats["settled"], 0)
        self.assertEqual(stats["skipped"], 1)

    def test_settle_outcome_banding(self) -> None:
        probs = {"up": 0.6, "flat": 0.25, "down": 0.15}
        self.assertTrue(settle_outcome(probs, 3.2))
        self.assertFalse(settle_outcome(probs, -3.2))
        self.assertFalse(settle_outcome(probs, 0.4))
        self.assertIsNone(settle_outcome(probs, None))
        self.assertIsNone(settle_outcome({}, 3.2))


if __name__ == "__main__":
    unittest.main()
