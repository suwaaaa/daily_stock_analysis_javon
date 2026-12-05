# -*- coding: utf-8 -*-
"""Quant history repository: upsert, series, rotation and forecast settlement."""

from __future__ import annotations

import os
import tempfile
import unittest

from src.config import Config
from src.repositories.quant_history_repo import QuantHistoryRepository
from src.storage import DatabaseManager


class QuantHistoryRepositoryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_path = os.environ.get("DATABASE_PATH")
        os.environ["DATABASE_PATH"] = os.path.join(self._tmp.name, "quant.db")
        Config.reset_instance()
        DatabaseManager.reset_instance()
        self.db = DatabaseManager.get_instance()
        self.repo = QuantHistoryRepository(self.db)

    def tearDown(self) -> None:
        DatabaseManager.reset_instance()
        Config.reset_instance()
        if self._old_path is None:
            os.environ.pop("DATABASE_PATH", None)
        else:
            os.environ["DATABASE_PATH"] = self._old_path
        self._tmp.cleanup()

    def test_quant_daily_upsert_is_idempotent(self) -> None:
        payload = {"close": 1500.0, "atr_pct": 2.1, "composite_score": 72}
        self.assertTrue(self.repo.upsert_quant_daily("2026-12-05", "600519", payload))
        self.assertTrue(
            self.repo.upsert_quant_daily("2026-12-05", "600519", {"close": 1510.0, "atr_pct": 2.3})
        )

        series = self.repo.list_quant_series("600519")
        self.assertEqual(len(series), 1)
        self.assertEqual(series[0]["close"], 1510.0)
        self.assertEqual(series[0]["atr_pct"], 2.3)
        self.assertEqual(series[0]["composite_score"], 72)

    def test_invalid_dates_are_rejected(self) -> None:
        self.assertFalse(self.repo.upsert_quant_daily("not-a-date", "600519", {"close": 1.0}))
        self.assertFalse(self.repo.upsert_quant_daily("2026-12-05", "", {"close": 1.0}))

    def test_sector_rotation_roundtrip(self) -> None:
        count = self.repo.upsert_sector_rotation(
            "2026-12-05",
            [
                {"sector": "半导体", "pct_1d": 1.8, "net_inflow_yi": 12.5, "rank": 1},
                {"sector": "银行", "pct_1d": -0.4, "net_inflow_yi": -3.2, "rank": 9},
            ],
        )

        self.assertEqual(count, 2)
        rows = self.repo.latest_rotation()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["sector"], "半导体")

    def test_forecast_roundtrip_and_settlement(self) -> None:
        outlook = {
            "horizon_days": 20,
            "probabilities": {"up": 0.52, "flat": 0.24, "down": 0.24},
            "support": 1380.0,
            "resistance": 1560.0,
            "trigger": "放量站上 1560",
            "invalidation": "跌破 1380",
            "confidence": "medium",
            "model_version": "outlook-v1",
        }
        self.assertTrue(self.repo.save_forecast("2026-12-05", "600519", outlook, ref_close=1500.0))

        forecasts = self.repo.list_forecasts("600519")
        self.assertEqual(len(forecasts), 1)
        forecast = forecasts[0]
        self.assertEqual(forecast["prob_up"], 0.52)
        self.assertEqual(forecast["ref_close"], 1500.0)

        self.assertTrue(self.repo.settle_forecast(forecast["id"], 1580.0, hit=True))
        settled = self.repo.list_forecasts("600519")[0]
        self.assertEqual(settled["settled_close"], 1580.0)
        self.assertTrue(settled["hit"])

    def test_save_forecast_without_outlook_is_skipped(self) -> None:
        self.assertFalse(self.repo.save_forecast("2026-12-05", "600519", {}))


if __name__ == "__main__":
    unittest.main()
