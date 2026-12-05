# -*- coding: utf-8 -*-
"""Sector rotation collection: ranking, phase labels and persistence."""

from __future__ import annotations

import os
import tempfile
import unittest

from src.config import Config
from src.repositories.quant_history_repo import QuantHistoryRepository
from src.services.sector_rotation_service import (
    PHASE_ACCELERATING,
    PHASE_DIVERGING,
    PHASE_FADING,
    RotationUnavailable,
    compute_rotation,
    fill_rolling_legs,
    run_sector_rotation,
)
from src.storage import DatabaseManager


def _row(sector: str, pct_1d=None, pct_5d=None, inflow=None) -> dict:
    return {
        "sector": sector,
        "pct_1d": pct_1d,
        "pct_5d": pct_5d,
        "net_inflow_yi": inflow,
    }


class ComputeRotationTest(unittest.TestCase):
    def test_ranks_by_blended_momentum(self) -> None:
        rows = [
            _row("银行", 1.0, 4.0),
            _row("半导体", -2.0, -6.0),
            _row("电力", 0.5, 1.5),
        ]
        ranked = compute_rotation(rows)
        self.assertEqual([item["sector"] for item in ranked], ["银行", "电力", "半导体"])
        self.assertEqual([item["rank"] for item in ranked], [1, 2, 3])
        self.assertGreater(ranked[0]["momentum"], ranked[-1]["momentum"])

    def test_missing_percentages_fall_back_to_available_leg(self) -> None:
        ranked = compute_rotation([_row("军工", pct_1d=None, pct_5d=2.0)])
        self.assertAlmostEqual(ranked[0]["momentum"], 2.0)
        self.assertIsNone(ranked[0]["pct_1d"])

    def test_phase_uses_rank_shift_and_inflow(self) -> None:
        rows = [
            _row("机器人", -0.5, 3.0),
            _row("电力", 0.5, 1.0),
            _row("煤炭", 0.3, 0.9),
            _row("地产", -1.0, 0.5, inflow=-1.0),
            _row("白酒", 0.5, -2.0),
        ]
        previous = {"机器人": 6, "白酒": 1, "地产": 3}
        ranked = {
            item["sector"]: item for item in compute_rotation(rows, previous)
        }
        self.assertEqual(ranked["机器人"]["phase"], PHASE_ACCELERATING)
        self.assertGreaterEqual(ranked["机器人"]["rank_change"], 3)
        self.assertEqual(ranked["白酒"]["phase"], PHASE_FADING)
        self.assertLessEqual(ranked["白酒"]["rank_change"], -3)
        self.assertEqual(ranked["地产"]["phase"], PHASE_DIVERGING)

    def test_accumulating_when_inflow_positive_but_price_flat(self) -> None:
        ranked = compute_rotation(
            [_row("券商", 0.0, -5.0, inflow=3.0), _row("保险", 3.0, 6.0)],
            {"券商": 2, "保险": 1},
        )
        by_sector = {item["sector"]: item for item in ranked}
        self.assertEqual(by_sector["券商"]["phase"], "accumulating")


class RunSectorRotationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_path = os.environ.get("DATABASE_PATH")
        os.environ["DATABASE_PATH"] = os.path.join(self._tmp.name, "rotation.db")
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

    def test_persists_rows_and_links_previous_rank(self) -> None:
        self.repo.upsert_sector_rotation(
            "2026-12-03",
            [
                {"sector": "银行", "rank": 1, "pct_5d": 2.0},
                {"sector": "券商", "rank": 4, "pct_5d": 1.0},
            ],
        )
        stats = run_sector_rotation(
            as_of="2026-12-04",
            repo=self.repo,
            fetcher=lambda: [
                _row("券商", 1.0, 5.0),
                _row("煤炭", 2.0, 4.0),
                _row("电力", 1.5, 3.0),
                _row("银行", -1.0, -3.0),
            ],
        )
        self.assertEqual(stats["trade_date"], "2026-12-04")
        self.assertEqual(stats["written"], 4)

        latest = {item["sector"]: item for item in self.repo.latest_rotation()}
        self.assertEqual(latest["券商"]["rank"], 1)
        self.assertEqual(latest["券商"]["rank_prev"], 4)
        self.assertEqual(latest["券商"]["rank_change"], 3)
        self.assertEqual(latest["券商"]["phase"], PHASE_ACCELERATING)
        self.assertEqual(latest["银行"]["rank"], 4)
        self.assertEqual(latest["银行"]["phase"], PHASE_FADING)

    def test_unavailable_source_raises_instead_of_writing_zeros(self) -> None:
        def broken_fetcher():
            raise RotationUnavailable("no source")

        with self.assertRaises(RotationUnavailable):
            run_sector_rotation(as_of="2026-12-04", repo=self.repo, fetcher=broken_fetcher)


if __name__ == "__main__":
    unittest.main()

class SectorSourceFallbackTest(unittest.TestCase):
    """East Money is blocked on shared CI runners; Sina/THS must carry the snapshot."""

    def test_falls_back_to_sina_when_eastmoney_is_blocked(self) -> None:
        import sys
        import types
        from unittest import mock

        import pandas as pd

        from src.services.sector_rotation_service import default_fetch_sector_rows

        fake = types.SimpleNamespace()

        def _blocked():
            raise ConnectionError("RemoteDisconnected")

        fake.stock_board_industry_name_em = _blocked
        fake.stock_sector_fund_flow_rank = _blocked
        fake.stock_sector_spot = lambda indicator: pd.DataFrame(
            [{"板块": "银行", "涨跌幅": 1.2}, {"板块": "半导体", "涨跌幅": -0.8}]
        )
        fake.stock_board_industry_name_ths = _blocked

        with mock.patch.dict(sys.modules, {"akshare": fake}):
            rows = default_fetch_sector_rows()

        ranked = compute_rotation(rows)
        self.assertEqual([item["sector"] for item in ranked], ["银行", "半导体"])
        self.assertIsNone(ranked[0]["pct_5d"])
        self.assertIsNone(ranked[0]["net_inflow_yi"])

class RollingLegBackfillTest(unittest.TestCase):
    """Sina/THS only expose 1-day moves; stored snapshots recompound the rest."""

    def _history(self, days: int, pct: float = 1.0) -> list:
        return [
            {"trade_date": f"2026-12-{day:02d}", "sector": "银行", "pct_1d": pct}
            for day in range(1, days + 1)
        ]

    def test_recompounds_five_sessions_including_today(self) -> None:
        history = self._history(4)
        rows = fill_rolling_legs([_row("银行", pct_1d=1.0)], history)
        self.assertAlmostEqual(rows[0]["pct_5d"], 5.101, places=3)

    def test_leaves_leg_blank_until_enough_sessions(self) -> None:
        rows = fill_rolling_legs([_row("银行", pct_1d=1.0)], self._history(2))
        self.assertIsNone(rows[0]["pct_5d"])
        self.assertIsNone(rows[0]["pct_20d"])

    def test_source_value_wins_over_recompounded_one(self) -> None:
        rows = fill_rolling_legs([_row("银行", pct_1d=1.0, pct_5d=3.3)], self._history(4))
        self.assertAlmostEqual(rows[0]["pct_5d"], 3.3)

    def test_missing_session_leaves_leg_blank(self) -> None:
        history = self._history(4)
        history[2]["sector"] = "半导体"
        rows = fill_rolling_legs([_row("银行", pct_1d=1.0)], history)
        self.assertIsNone(rows[0]["pct_5d"])

