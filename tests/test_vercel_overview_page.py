# -*- coding: utf-8 -*-
"""Vercel overview page: single read-only view of holdings, quant factors and trend."""

from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import app as vercel_app

VIEW_TOKEN = "view-secret"

HOLDINGS = {
    "as_of": "2026-12-04",
    "holdings": [
        {"symbol": "600519", "name": "贵州茅台", "quantity": 100, "avg_cost": 1500.0},
        {"symbol": "000001", "name": "平安银行", "quantity": 2000, "cost_price": 11.0},
    ],
}

FACTORS = [
    {
        "code": "600519",
        "trade_date": "2026-12-05",
        "close": 1520.0,
        "quant_composite_score": 62.5,
        "quant_regime": "trending",
        "atr_pct": 2.1,
        "hv_20_annualized_pct": 21.4,
        "dist_from_high_60_pct": -3.2,
        "roc_20_pct": 4.8,
        "adx_14": 27.1,
    },
    {
        "code": "000001",
        "trade_date": "2026-12-05",
        "close": 11.2,
        "quant_composite_score": 38.0,
        "quant_regime": "ranging",
        "atr_pct": 1.4,
    },
]

RUNS = [
    {
        "_run_id": "run-2",
        "run_number": 2,
        "generated_at": "2026-12-05T00:10:00",
        "records": [
            {"code": "600519", "sentiment_score": 60},
            {"code": "000001", "sentiment_score": 40},
        ],
    },
    {
        "_run_id": "run-1",
        "run_number": 1,
        "generated_at": "2026-12-04T00:10:00",
        "records": [{"code": "600519", "sentiment_score": 55}],
    },
]


ROTATION = [
    {
        "sector": "机器人",
        "trade_date": "2026-12-05",
        "pct_1d": 1.2,
        "pct_5d": 4.6,
        "net_inflow_yi": 12.3,
        "rank": 1,
        "rank_prev": 4,
        "rank_change": 3,
        "phase": "accelerating",
    },
    {
        "sector": "白酒",
        "trade_date": "2026-12-05",
        "pct_1d": -0.8,
        "pct_5d": -3.1,
        "net_inflow_yi": -6.4,
        "rank": 9,
        "rank_prev": 3,
        "rank_change": -6,
        "phase": "fading",
    },
]


class OverviewPageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(vercel_app.app)
        self.env = patch.dict(os.environ, {"HISTORY_VIEW_TOKEN": VIEW_TOKEN}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        self._load_latest_rotation = vercel_app.load_latest_rotation

    def test_requires_view_token(self) -> None:
        with patch.object(vercel_app, "kv_configured", return_value=True):
            self.assertEqual(self.client.get("/overview").status_code, 403)

    def test_requires_kv(self) -> None:
        with patch.object(vercel_app, "kv_configured", return_value=False):
            response = self.client.get(f"/overview?token={VIEW_TOKEN}")
        self.assertEqual(response.status_code, 503)

    def test_renders_holdings_quant_and_trend(self) -> None:
        with (
            patch.object(vercel_app, "kv_configured", return_value=True),
            patch.object(vercel_app, "load_holdings", return_value=HOLDINGS),
            patch.object(
                vercel_app, "load_latest_quant_snapshot", return_value=("2026-12-05", FACTORS)
            ),
            patch.object(vercel_app, "load_history_runs", return_value=RUNS),
            patch.object(vercel_app, "load_rotation_snapshot", return_value=("", [])),
        ):
            response = self.client.get(f"/overview?token={VIEW_TOKEN}")
        self.assertEqual(response.status_code, 200)
        body = response.text
        self.assertIn("总览", body)
        self.assertIn("贵州茅台", body)
        self.assertIn("2026-12-05", body)
        self.assertIn("62.5", body)
        self.assertIn("polyline", body)  # sparkline rendered from run scores
        self.assertIn("<td>50</td>", body)  # (60 + 40) / 2
        self.assertIn("history", body)

    def test_renders_empty_state_without_fakes(self) -> None:
        with (
            patch.object(vercel_app, "kv_configured", return_value=True),
            patch.object(vercel_app, "load_holdings", return_value=None),
            patch.object(vercel_app, "load_latest_quant_snapshot", return_value=("", [])),
            patch.object(vercel_app, "load_history_runs", return_value=[]),
            patch.object(vercel_app, "load_rotation_snapshot", return_value=("", [])),
        ):
            response = self.client.get(f"/overview?token={VIEW_TOKEN}")
        self.assertEqual(response.status_code, 200)
        body = response.text
        self.assertIn("还没有持仓快照", body)
        self.assertIn("还没有量化快照", body)
        self.assertIn("还没有板块轮动快照", body)
        self.assertIn("还没有归档记录", body)
        self.assertNotIn("polyline", body)

    def test_renders_rotation_table_with_phase_labels(self) -> None:
        with (
            patch.object(vercel_app, "kv_configured", return_value=True),
            patch.object(vercel_app, "load_holdings", return_value=HOLDINGS),
            patch.object(
                vercel_app, "load_latest_quant_snapshot", return_value=("2026-12-05", FACTORS)
            ),
            patch.object(vercel_app, "load_history_runs", return_value=[]),
            patch.object(
                vercel_app, "load_rotation_snapshot", return_value=("2026-12-05", ROTATION)
            ),
        ):
            response = self.client.get(f"/overview?token={VIEW_TOKEN}")
        self.assertEqual(response.status_code, 200)
        body = response.text
        self.assertIn("板块轮动", body)
        self.assertIn("<td>机器人</td>", body)
        self.assertIn("+3", body)
        self.assertIn("加速", body)
        self.assertIn("退潮", body)
        self.assertIn("12.3", body)
        self.assertIn("快照 2026-12-05", body)

    def test_renders_dash_for_missing_rank_change(self) -> None:
        rows = [
            {"sector": "券商", "pct_1d": None, "pct_5d": None,
             "net_inflow_yi": None, "rank": 1, "rank_prev": None,
             "rank_change": None, "phase": "diverging"}
        ]
        with (
            patch.object(vercel_app, "kv_configured", return_value=True),
            patch.object(vercel_app, "load_holdings", return_value=None),
            patch.object(vercel_app, "load_latest_quant_snapshot", return_value=("", [])),
            patch.object(vercel_app, "load_history_runs", return_value=[]),
            patch.object(
                vercel_app, "load_rotation_snapshot", return_value=("2026-12-05", rows)
            ),
        ):
            response = self.client.get(f"/overview?token={VIEW_TOKEN}")
        body = response.text
        self.assertIn("<td>券商</td>", body)
        self.assertIn("分歧", body)
        self.assertNotIn("None", body)

    def test_renders_composite_score_from_archive_payload(self) -> None:
        archive_factors = [
            {
                "code": "600519",
                "trade_date": "2026-12-04",
                "close": 1520.0,
                "composite_score": 63.4,
                "quant_regime": "trending",
                "atr_pct": 2.1,
            }
        ]
        with (
            patch.object(vercel_app, "kv_configured", return_value=True),
            patch.object(vercel_app, "load_holdings", return_value=HOLDINGS),
            patch.object(
                vercel_app,
                "load_latest_quant_snapshot",
                return_value=("2026-12-04", archive_factors),
            ),
            patch.object(vercel_app, "load_history_runs", return_value=[]),
            patch.object(vercel_app, "load_rotation_snapshot", return_value=("", [])),
        ):
            response = self.client.get(f"/overview?token={VIEW_TOKEN}")
        self.assertEqual(response.status_code, 200)
        body = response.text
        self.assertIn("63.4", body)  # composite_score from the archive export
        self.assertNotIn('f"<td>-</td>', body)

    def test_load_latest_rotation_reads_snapshot_body(self) -> None:
        body = json.dumps({"trade_date": "2026-12-05", "rotation": ROTATION}, ensure_ascii=False)

        with (
            patch.object(vercel_app, "kv_configured", return_value=True),
            patch.object(vercel_app, "_kv_command", return_value=["2026-12-05"]),
            patch.object(vercel_app, "_kv_get", return_value=body),
        ):
            rows = self._load_latest_rotation()
        self.assertEqual([item["sector"] for item in rows], ["机器人", "白酒"])

    def test_shows_metric_legend_and_localized_regime(self) -> None:
        factors = [dict(FACTORS[0], quant_regime="trending_bearish")]
        with (
            patch.object(vercel_app, "kv_configured", return_value=True),
            patch.object(vercel_app, "load_holdings", return_value=HOLDINGS),
            patch.object(
                vercel_app, "load_latest_quant_snapshot", return_value=("2026-12-05", factors)
            ),
            patch.object(vercel_app, "load_history_runs", return_value=[]),
            patch.object(vercel_app, "load_rotation_snapshot", return_value=("", [])),
        ):
            response = self.client.get(f"/overview?token={VIEW_TOKEN}")
        body = response.text
        self.assertIn("指标说明", body)
        self.assertIn("趋势走弱", body)
        self.assertIn("title='trending_bearish'", body)

    def test_emits_vercel_analytics_only_on_the_platform(self) -> None:
        with (
            patch.object(vercel_app, "kv_configured", return_value=True),
            patch.object(vercel_app, "load_holdings", return_value=None),
            patch.object(vercel_app, "load_latest_quant_snapshot", return_value=("", [])),
            patch.object(vercel_app, "load_history_runs", return_value=[]),
            patch.object(vercel_app, "load_rotation_snapshot", return_value=("", [])),
        ):
            with patch.dict(os.environ, {"VERCEL": "1"}, clear=False):
                hosted = self.client.get(f"/overview?token={VIEW_TOKEN}").text
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("VERCEL", None)
                local = self.client.get(f"/overview?token={VIEW_TOKEN}").text

        self.assertIn('src="/_vercel/insights/script.js"', hosted)
        self.assertIn('src="/_vercel/speed-insights/script.js"', hosted)
        self.assertNotIn("_vercel/insights", local)

    def test_load_latest_quant_snapshot_reads_newest_day(self) -> None:
        snapshot = json.dumps({"trade_date": "2026-12-05", "factors": FACTORS})
        with (
            patch.object(vercel_app, "kv_configured", return_value=True),
            patch.object(vercel_app, "_kv_command", return_value=["2026-12-05"]) as kv_cmd,
            patch.object(vercel_app, "_kv_get", return_value=snapshot),
        ):
            trade_date, factors = vercel_app.load_latest_quant_snapshot()
        kv_cmd.assert_called_once_with(["ZREVRANGE", vercel_app._QUANT_INDEX_KEY, "0", "0"])
        self.assertEqual(trade_date, "2026-12-05")
        self.assertEqual([item["code"] for item in factors], ["000001", "600519"])


if __name__ == "__main__":
    unittest.main()
