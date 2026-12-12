"""Page-view counts for the self-hosted web backend.

Vercel injects ``/_vercel/insights/*`` only when the app runs on Vercel, so the
local/tablet backend never reports to that dashboard. This module keeps a small
aggregate counter in the same SQLite file the rest of the app uses
(``DATABASE_PATH``) so `GET /stats` can show how often each page is opened.

Design notes:
- One row per (day, path); the middleware increments `hits`, so the table stays
  small even after months of use.
- Rows older than `_RETENTION_DAYS` are dropped on write; no background job.
- Failures must never break a page request: the middleware catches exceptions and
  logs at debug level.
"""

from __future__ import annotations

import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

TABLE_NAME = "web_page_views"
_RETENTION_DAYS = 180
_MAX_PATH_LENGTH = 200
_FALSE_VALUES = {"0", "false", "no", "off"}


def analytics_enabled() -> bool:
    """Return whether page views are counted (`WEB_ANALYTICS_ENABLED`, default on)."""
    return os.getenv("WEB_ANALYTICS_ENABLED", "true").strip().lower() not in _FALSE_VALUES


def database_path() -> Path:
    return Path(os.getenv("DATABASE_PATH", "./data/stock_analysis.db"))


def normalize_path(path: str) -> str:
    """Collapse a request path into the key we store (no query, no trailing slash)."""
    raw = (path or "").split("?", 1)[0].strip()
    if not raw:
        return "/"
    if not raw.startswith("/"):
        raw = "/" + raw
    while "//" in raw:
        raw = raw.replace("//", "/")
    if len(raw) > 1 and raw.endswith("/"):
        raw = raw.rstrip("/") or "/"
    return raw[:_MAX_PATH_LENGTH]


def _connect() -> sqlite3.Connection:
    path = database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(str(path), timeout=10)


def resolve_timezone() -> Optional[tzinfo]:
    """Day buckets follow `WEB_ANALYTICS_TIMEZONE`, then `NOTIFICATION_TIMEZONE`."""
    for name in (
        os.getenv("WEB_ANALYTICS_TIMEZONE"),
        os.getenv("NOTIFICATION_TIMEZONE"),
    ):
        candidate = (name or "").strip()
        if not candidate:
            continue
        try:
            return ZoneInfo(candidate)
        except Exception:
            continue
    return None


def _now() -> datetime:
    zone = resolve_timezone()
    return datetime.now(zone) if zone is not None else datetime.now()


def _day_text(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d")


def record_page_view(path: str, when: Optional[datetime] = None) -> None:
    """Increment today's counter for `path` and drop rows past the retention window."""
    moment = when or _now()
    day = _day_text(moment)
    key = normalize_path(path)
    cutoff = _day_text(moment - timedelta(days=_RETENTION_DAYS))
    with closing(_connect()) as connection:
        with connection:
            connection.execute(
                f"CREATE TABLE IF NOT EXISTS {TABLE_NAME} ("
                "path TEXT NOT NULL, day TEXT NOT NULL, hits INTEGER NOT NULL, "
                "last_seen REAL NOT NULL, PRIMARY KEY (day, path))"
            )
            connection.execute(
                f"INSERT INTO {TABLE_NAME} (path, day, hits, last_seen) VALUES (?, ?, 1, ?) "
                "ON CONFLICT(day, path) DO UPDATE SET hits = hits + 1, last_seen = excluded.last_seen",
                (key, day, time.time()),
            )
            connection.execute(f"DELETE FROM {TABLE_NAME} WHERE day < ?", (cutoff,))


def _zero_summary(days: int) -> Dict[str, Any]:
    return {
        "enabled": analytics_enabled(),
        "window_days": days,
        "today": 0,
        "window_hits": 0,
        "total_hits": 0,
        "days": [],
        "pages": [],
        "database": str(database_path()),
        "timezone": str(resolve_timezone() or "local"),
    }


def summarize_page_views(days: int = 7, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Aggregate counts for the last `days` calendar days (today included)."""
    window = max(1, min(int(days), 90))
    moment = now or _now()
    today = _day_text(moment)
    start = _day_text(moment - timedelta(days=window - 1))
    summary = _zero_summary(window)
    with closing(_connect()) as connection:
        try:
            day_rows = connection.execute(
                f"SELECT day, SUM(hits) FROM {TABLE_NAME} WHERE day >= ? GROUP BY day ORDER BY day",
                (start,),
            ).fetchall()
            page_rows = connection.execute(
                f"SELECT path, SUM(hits) FROM {TABLE_NAME} WHERE day >= ? "
                "GROUP BY path ORDER BY SUM(hits) DESC, path LIMIT 12",
                (start,),
            ).fetchall()
            total_row = connection.execute(
                f"SELECT COALESCE(SUM(hits), 0) FROM {TABLE_NAME}"
            ).fetchone()
        except sqlite3.OperationalError:
            # Table does not exist yet: nothing has been counted.
            return summary

    by_day = {str(day): int(hits) for day, hits in day_rows}
    series: List[Dict[str, Any]] = []
    for offset in range(window - 1, -1, -1):
        day = _day_text(moment - timedelta(days=offset))
        series.append({"day": day, "hits": by_day.get(day, 0)})

    summary.update(
        {
            "today": by_day.get(today, 0),
            "window_hits": sum(by_day.values()),
            "total_hits": int(total_row[0]) if total_row else 0,
            "days": series,
            "pages": [{"path": str(path), "hits": int(hits)} for path, hits in page_rows],
        }
    )
    return summary
