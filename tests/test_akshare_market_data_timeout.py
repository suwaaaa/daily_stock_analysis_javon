# -*- coding: utf-8 -*-
"""Regression tests for bounded AkShare market-data calls.

GitHub Actions failed in market review because AkShare Sina index quotes and
sector/hot-stock endpoints hung on unbounded HTTP requests. These tests pin the
timeout wrapper usage for every market-review call site.
"""

import sys
from types import SimpleNamespace

import pandas as pd

from tests.litellm_stub import ensure_litellm_stub

ensure_litellm_stub()

from data_provider.akshare_fetcher import AkshareFetcher


def _install_fake_akshare(monkeypatch, **attrs):
    monkeypatch.setitem(sys.modules, "akshare", SimpleNamespace(**attrs))


def _fake_timeout_factory(calls, handler):
    def fake_call(func, *args, timeout=None, call_name="akshare", **kwargs):
        calls.append((func, timeout, call_name, args, kwargs))
        return handler(func, args, kwargs)

    return fake_call


def test_get_main_indices_wraps_sina_quotes_with_timeout(monkeypatch) -> None:
    calls = []
    index_df = pd.DataFrame(
        {
            "代码": ["sh000001", "sz399001"],
            "最新价": [3250.0, 10500.0],
            "昨收": [3230.0, 10400.0],
            "涨跌额": [20.0, 100.0],
            "涨跌幅": [0.62, 0.96],
            "今开": [3240.0, 10450.0],
            "最高": [3260.0, 10550.0],
            "最低": [3220.0, 10380.0],
            "成交量": [100.0, 200.0],
            "成交额": [300.0, 400.0],
        }
    )
    sina_api = object()
    _install_fake_akshare(monkeypatch, stock_zh_index_spot_sina=sina_api)
    monkeypatch.setattr(
        "data_provider.akshare_fetcher._akshare_call_with_timeout",
        _fake_timeout_factory(calls, lambda func, args, kwargs: index_df),
    )

    fetcher = AkshareFetcher(sleep_min=0, sleep_max=0)
    fetcher._market_data_call_timeout = 5
    rows = fetcher.get_main_indices(region="cn")

    assert calls == [(sina_api, 5, "ak.stock_zh_index_spot_sina", (), {})]
    assert rows and {row["code"] for row in rows} == {"sh000001", "sz399001"}
    assert rows[0]["name"] == "上证指数"


def test_get_sector_rankings_uses_timeout_for_eastmoney_and_sina(monkeypatch) -> None:
    calls = []
    sina_df = pd.DataFrame({"板块": ["银行", "煤炭"], "涨跌幅": [1.5, -0.5]})
    eastmoney_api = object()
    sina_api = object()
    _install_fake_akshare(
        monkeypatch,
        stock_board_industry_name_em=eastmoney_api,
        stock_sector_spot=sina_api,
    )

    def handler(func, args, kwargs):
        if func is eastmoney_api:
            raise TimeoutError("eastmoney timeout")
        return sina_df

    monkeypatch.setattr(
        "data_provider.akshare_fetcher._akshare_call_with_timeout",
        _fake_timeout_factory(calls, handler),
    )

    fetcher = AkshareFetcher(sleep_min=0, sleep_max=0)
    fetcher._market_data_call_timeout = 6
    result = fetcher.get_sector_rankings(n=1)

    assert [(func, timeout, call_name, kwargs) for func, timeout, call_name, _args, kwargs in calls] == [
        (eastmoney_api, 6, "ak.stock_board_industry_name_em", {}),
        (sina_api, 6, "ak.stock_sector_spot", {"indicator": "行业"}),
    ]
    assert result is not None
    top, bottom = result
    assert top[0]["name"] == "银行"
    assert bottom[0]["name"] == "煤炭"


def test_get_concept_rankings_wraps_eastmoney_with_timeout(monkeypatch) -> None:
    calls = []
    concept_df = pd.DataFrame({"板块名称": ["AI芯片", "煤炭概念"], "涨跌幅": [3.0, -1.0]})
    concept_api = object()
    _install_fake_akshare(monkeypatch, stock_board_concept_name_em=concept_api)
    monkeypatch.setattr(
        "data_provider.akshare_fetcher._akshare_call_with_timeout",
        _fake_timeout_factory(calls, lambda func, args, kwargs: concept_df),
    )

    fetcher = AkshareFetcher(sleep_min=0, sleep_max=0)
    fetcher._market_data_call_timeout = 7
    top, bottom = fetcher.get_concept_rankings(n=1)

    assert calls == [(concept_api, 7, "ak.stock_board_concept_name_em", (), {})]
    assert top[0]["name"] == "AI芯片"
    assert bottom[0]["name"] == "煤炭概念"


def test_get_hot_stocks_wraps_every_source_with_timeout(monkeypatch) -> None:
    calls = []
    follow_api = object()
    up_api = object()
    rank_api = object()
    _install_fake_akshare(
        monkeypatch,
        stock_hot_rank_em=rank_api,
        stock_hot_up_em=up_api,
        stock_hot_follow_xq=follow_api,
    )

    def handler(func, args, kwargs):
        if func is rank_api:
            raise TimeoutError("rank timeout")
        if func is up_api:
            raise TimeoutError("up timeout")
        return pd.DataFrame({"股票代码": ["SZ002475"], "股票简称": ["立讯精密"], "最新价": [47.06]})

    monkeypatch.setattr(
        "data_provider.akshare_fetcher._akshare_call_with_timeout",
        _fake_timeout_factory(calls, handler),
    )

    fetcher = AkshareFetcher(sleep_min=0, sleep_max=0)
    fetcher._market_data_call_timeout = 8
    rows = fetcher.get_hot_stocks(n=1)

    assert [(timeout, call_name, kwargs) for _func, timeout, call_name, _args, kwargs in calls] == [
        (8, "ak.stock_hot_rank_em", {}),
        (8, "ak.stock_hot_up_em", {}),
        (8, "ak.stock_hot_follow_xq", {"symbol": "最热门"}),
    ]
    assert rows and rows[0]["source"] == "雪球关注榜"


def test_get_limit_up_pool_wraps_date_query_with_timeout(monkeypatch) -> None:
    calls = []
    pool_api = object()
    pool_df = pd.DataFrame({"代码": ["600519"], "名称": ["贵州茅台"], "涨跌幅": [10.0], "最新价": [1700.0]})
    _install_fake_akshare(monkeypatch, stock_zt_pool_em=pool_api)
    monkeypatch.setattr(
        "data_provider.akshare_fetcher._akshare_call_with_timeout",
        _fake_timeout_factory(calls, lambda func, args, kwargs: pool_df),
    )

    fetcher = AkshareFetcher(sleep_min=0, sleep_max=0)
    fetcher._market_data_call_timeout = 9
    rows = fetcher.get_limit_up_pool(date="20261231", n=1)

    assert calls == [(pool_api, 9, "ak.stock_zt_pool_em", (), {"date": "20261231"})]
    assert rows and rows[0]["code"] == "600519"


def test_get_main_indices_returns_none_when_timeout_raised(monkeypatch) -> None:
    calls = []
    sina_api = object()
    _install_fake_akshare(monkeypatch, stock_zh_index_spot_sina=sina_api)

    def handler(func, args, kwargs):
        raise TimeoutError("sina timeout")

    monkeypatch.setattr(
        "data_provider.akshare_fetcher._akshare_call_with_timeout",
        _fake_timeout_factory(calls, handler),
    )

    fetcher = AkshareFetcher(sleep_min=0, sleep_max=0)
    fetcher._market_data_call_timeout = 3
    assert fetcher.get_main_indices(region="cn") is None
    assert calls == [(sina_api, 3, "ak.stock_zh_index_spot_sina", (), {})]
