# -*- coding: utf-8 -*-
"""Page-view counting for the self-hosted backend (`/stats`)."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from api.app import create_app
from src.services import web_page_views


@pytest.fixture()
def view_db(tmp_path, monkeypatch):
    db_path = tmp_path / "views.db"
    monkeypatch.setenv("DATABASE_PATH", str(db_path))
    monkeypatch.delenv("WEB_ANALYTICS_ENABLED", raising=False)
    return db_path


@pytest.fixture()
def client(tmp_path, view_db):
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "index.html").write_text("<html><body>ok</body></html>", encoding="utf-8")
    with TestClient(create_app(static_dir=static_dir)) as test_client:
        yield test_client


def test_normalize_path_collapses_query_and_trailing_slash():
    assert web_page_views.normalize_path("/portfolio/?token=abc") == "/portfolio"
    assert web_page_views.normalize_path("//deep//link") == "/deep/link"
    assert web_page_views.normalize_path("") == "/"
    assert web_page_views.normalize_path("/") == "/"


def test_record_and_summarize_accumulates_per_page(view_db):
    web_page_views.record_page_view("/portfolio")
    web_page_views.record_page_view("/portfolio/")
    web_page_views.record_page_view("/chat")

    summary = web_page_views.summarize_page_views(days=7)

    assert summary["today"] == 3
    assert summary["window_hits"] == 3
    assert summary["total_hits"] == 3
    assert summary["pages"][0] == {"path": "/portfolio", "hits": 2}
    assert len(summary["days"]) == 7
    assert summary["days"][-1]["hits"] == 3


def test_window_excludes_old_days_but_total_keeps_them(view_db):
    now = datetime.now()
    web_page_views.record_page_view("/old", when=now - timedelta(days=10))
    web_page_views.record_page_view("/new", when=now)

    summary = web_page_views.summarize_page_views(days=7, now=now)

    assert summary["window_hits"] == 1
    assert summary["total_hits"] == 2
    assert [page["path"] for page in summary["pages"]] == ["/new"]


def test_rows_past_retention_are_dropped_on_write(view_db):
    now = datetime.now()
    web_page_views.record_page_view("/ancient", when=now - timedelta(days=200))
    web_page_views.record_page_view("/fresh", when=now)

    summary = web_page_views.summarize_page_views(days=7, now=now)

    assert summary["total_hits"] == 1


def test_summarize_without_table_returns_zeros(view_db):
    summary = web_page_views.summarize_page_views(days=7)

    assert summary["today"] == 0
    assert summary["total_hits"] == 0
    assert summary["pages"] == []


def test_middleware_counts_html_pages_only(client, view_db):
    assert client.get("/").status_code == 200
    assert client.get("/portfolio").status_code == 200
    assert client.get("/api/health").status_code == 200

    summary = web_page_views.summarize_page_views(days=7)

    assert summary["today"] == 2
    assert {page["path"] for page in summary["pages"]} == {"/", "/portfolio"}


def test_stats_page_is_not_counted(client, view_db):
    response = client.get("/stats")

    assert response.status_code == 200
    assert "访问统计" in response.text
    assert web_page_views.summarize_page_views(days=7)["today"] == 0


def test_summary_endpoint_returns_json(client):
    client.get("/portfolio")

    payload = client.get("/api/v1/web-analytics/summary?days=7").json()

    assert payload["today"] == 1
    assert payload["window_days"] == 7
    assert payload["pages"][0]["path"] == "/portfolio"


def test_disabled_flag_skips_counting(client, view_db, monkeypatch):
    monkeypatch.setenv("WEB_ANALYTICS_ENABLED", "false")

    client.get("/portfolio")

    assert web_page_views.summarize_page_views(days=7)["total_hits"] == 0


def test_day_bucket_follows_configured_timezone(view_db, monkeypatch):
    monkeypatch.setenv("WEB_ANALYTICS_TIMEZONE", "Asia/Shanghai")
    monkeypatch.delenv("NOTIFICATION_TIMEZONE", raising=False)

    assert web_page_views.resolve_timezone() is not None
    assert web_page_views.resolve_timezone().key == "Asia/Shanghai"
    assert web_page_views._now().utcoffset() == timedelta(hours=8)


def test_timezone_falls_back_to_notification_timezone(view_db, monkeypatch):
    monkeypatch.delenv("WEB_ANALYTICS_TIMEZONE", raising=False)
    monkeypatch.setenv("NOTIFICATION_TIMEZONE", "America/New_York")

    zone = web_page_views.resolve_timezone()

    assert zone is not None and zone.key == "America/New_York"


def test_unknown_timezone_keeps_local_days(view_db, monkeypatch):
    monkeypatch.setenv("WEB_ANALYTICS_TIMEZONE", "Not/AZone")

    summary = web_page_views.summarize_page_views(days=7)

    assert summary["timezone"] == "local"
