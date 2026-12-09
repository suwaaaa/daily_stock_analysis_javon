# -*- coding: utf-8 -*-
"""Vercel live quote page: server-rendered quotes for holdings and quant codes."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import app as vercel_app


def _sample_line(
    symbol: str = "sh600519",
    name: str = "贵州茅台",
    code: str = "600519",
    price: float = 1523.0,
    prev: float = 1502.0,
    open_price: float = 1510.0,
    high: float = 1529.5,
    low: float = 1503.1,
    change: float = 21.0,
    pct: float = 1.4,
    volume: float = 31394.0,
    amount_wan: float = 476774.0,
    quote_time: str = "20261209161449",
) -> str:
    parts = [
        "1",
        name,
        code,
        f"{price:.2f}",
        f"{prev:.2f}",
        f"{open_price:.2f}",
        f"{volume:.0f}",
        "0",
        "0",
    ]
    parts += [f"{price:.2f}", "1"] * 10
    parts += [""]
    parts.append(quote_time)
    parts += [
        f"{change:.2f}",
        f"{pct:.2f}",
        f"{high:.2f}",
        f"{low:.2f}",
        "",
        f"{volume:.0f}",
        f"{amount_wan:.0f}",
    ]
    assert len(parts) == 38, len(parts)
    return f'v_{symbol}="{"~".join(parts)}";'


ROWS = [
    {
        "symbol": "sh600519",
        "code": "600519",
        "name": "贵州茅台",
        "price": 1523.0,
        "prev_close": 1502.0,
        "open": 1510.0,
        "high": 1529.5,
        "low": 1503.1,
        "change": 21.0,
        "pct": 1.4,
        "volume_hand": 31394.0,
        "amount_wan": 476774.0,
        "quote_time": "20261209161449",
    },
]


class QuoteSymbolTests(unittest.TestCase):
    def test_maps_exchange_prefixes(self) -> None:
        cases = {
            "600519": "sh600519",
            "560860": "sh560860",
            "000001": "sz000001",
            "159915": "sz159915",
            "830799": "bj830799",
            "sh600519": "sh600519",
            "sz000001": "sz000001",
        }
        for code, expected in cases.items():
            self.assertEqual(vercel_app._quote_symbol(code), expected, code)

    def test_rejects_unusable_codes(self) -> None:
        for code in ["", "abc", "60051", "6005190"]:
            self.assertEqual(vercel_app._quote_symbol(code), "", code)


class ParseQuoteTests(unittest.TestCase):
    def test_parses_name_price_and_time(self) -> None:
        rows = vercel_app._parse_tencent_quotes(_sample_line())
        item = rows["sh600519"]
        self.assertEqual(item["name"], "贵州茅台")
        self.assertEqual(item["code"], "600519")
        self.assertAlmostEqual(item["price"], 1523.0)
        self.assertAlmostEqual(item["pct"], 1.4)
        self.assertAlmostEqual(item["high"], 1529.5)
        self.assertEqual(item["quote_time"], "20261209161449")

    def test_ignores_incomplete_lines(self) -> None:
        text = 'v_sh600519="1~贵州茅台~600519~1523.00";\nrandom noise'
        self.assertEqual(vercel_app._parse_tencent_quotes(text), {})


class LivePageTests(unittest.TestCase):
    def _client(self) -> TestClient:
        return TestClient(vercel_app.app)

    def test_renders_rows_for_requested_codes(self) -> None:
        with patch.object(vercel_app, "_verify_history_view", lambda request: None), patch.object(
            vercel_app, "_live_codes_from_store", lambda: ["600519", "000001"]
        ), patch.object(vercel_app, "load_live_quotes", lambda codes: (ROWS, "")):
            response = self._client().get("/live")
        self.assertEqual(response.status_code, 200)
        body = response.text
        self.assertIn("贵州茅台", body)
        self.assertIn("1523.00", body)
        self.assertIn("1.40%", body)
        self.assertIn("12-09 16:14:49", body)  # quote time formatted
        self.assertIn("000001", body)  # missing symbol still occupies a row
        self.assertIn("refresh", body)

    def test_reports_source_failure_without_fake_numbers(self) -> None:
        with patch.object(vercel_app, "_verify_history_view", lambda request: None), patch.object(
            vercel_app, "_live_codes_from_store", lambda: ["600519"]
        ), patch.object(
            vercel_app, "load_live_quotes", lambda codes: ([], "quote request failed: ConnectError")
        ):
            response = self._client().get("/live")
        self.assertEqual(response.status_code, 200)
        self.assertIn("行情源暂时不可达", response.text)

    def test_empty_state_when_no_codes(self) -> None:
        with patch.object(vercel_app, "_verify_history_view", lambda request: None), patch.object(
            vercel_app, "_live_codes_from_store", lambda: []
        ):
            response = self._client().get("/live")
        self.assertEqual(response.status_code, 200)
        self.assertIn("还没有可展示的标的", response.text)


class LiveApiTests(unittest.TestCase):
    def _client(self) -> TestClient:
        return TestClient(vercel_app.app)

    def test_returns_rows(self) -> None:
        with patch.object(vercel_app, "_verify_history_view", lambda request: None), patch.object(
            vercel_app, "load_live_quotes", lambda codes: (ROWS, "")
        ):
            response = self._client().get("/api/live/quotes?codes=600519")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["rows"][0]["name"], "贵州茅台")

    def test_returns_502_when_source_fails(self) -> None:
        with patch.object(vercel_app, "_verify_history_view", lambda request: None), patch.object(
            vercel_app, "load_live_quotes", lambda codes: ([], "quote request failed: ConnectError")
        ):
            response = self._client().get("/api/live/quotes?codes=600519")
        self.assertEqual(response.status_code, 502)
        self.assertIn("quote request failed", response.json()["detail"])


if __name__ == "__main__":
    unittest.main()
