# -*- coding: utf-8 -*-
"""Vercel FastAPI entrypoint for scheduled daily stock analysis."""

from __future__ import annotations

import hmac
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

from fastapi import FastAPI, HTTPException, Query, Request

logger = logging.getLogger(__name__)

_TMP_ROOT = Path(os.getenv("DSA_TMP_ROOT", "/tmp/dsa"))
_RUN_LOCK = threading.Lock()
_FS_PATCHED = False


def _is_vercel_runtime() -> bool:
    """Return True when executing in Vercel's serverless environment."""
    return bool(os.getenv("VERCEL") or os.getenv("VERCEL_ENV"))


def _prepare_serverless_env() -> None:
    """Redirect writable runtime paths to /tmp on Vercel's read-only filesystem."""
    if not _is_vercel_runtime():
        return

    for subdir in ("home", "logs", "reports", "data", "cache"):
        (_TMP_ROOT / subdir).mkdir(parents=True, exist_ok=True)

    os.environ.setdefault("HOME", str(_TMP_ROOT / "home"))
    os.environ.setdefault("ENV_FILE", str(_TMP_ROOT / ".env"))
    os.environ.setdefault("DATABASE_PATH", str(_TMP_ROOT / "data" / "stock_analysis.db"))
    os.environ.setdefault("LOG_DIR", str(_TMP_ROOT / "logs"))
    os.environ.setdefault("SCHEDULE_ENABLED", "false")
    os.environ.setdefault("WEBUI_ENABLED", "false")
    os.environ.setdefault("USE_PROXY", "false")
    os.environ.setdefault("STOCK_INDEX_REMOTE_UPDATE_ENABLED", "false")


def _patch_readonly_paths() -> None:
    """Redirect module-level report and cache writes under /tmp when on Vercel."""
    global _FS_PATCHED
    if _FS_PATCHED or not _is_vercel_runtime():
        return

    reports_dir = _TMP_ROOT / "reports"
    cache_dir = _TMP_ROOT / "cache"
    reports_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)

    from src.core.pipeline import StockAnalysisPipeline
    from src.notification import NotificationService
    from src.services import name_to_code_resolver, stock_index_remote_service

    def _tmp_save_report(self, content: str, filename: str | None = None) -> str:
        if filename is None:
            filename = f"report_{datetime.now().strftime('%Y%m%d')}.md"
        reports_dir.mkdir(parents=True, exist_ok=True)
        filepath = reports_dir / filename
        filepath.write_text(content, encoding="utf-8")
        logger.info("Daily report saved to: %s", filepath)
        return str(filepath)

    NotificationService.save_report_to_file = _tmp_save_report  # type: ignore[method-assign]
    StockAnalysisPipeline._report_output_dir = staticmethod(lambda: reports_dir)  # type: ignore[method-assign]
    name_to_code_resolver._AKSHARE_DISK_CACHE_PATH = cache_dir / "akshare_name_map.json"
    stock_index_remote_service.DEFAULT_STOCK_INDEX_CACHE_PATH = cache_dir / "stocks.index.json"
    _FS_PATCHED = True


def _verify_cron_auth(request: Request) -> None:
    """Validate Authorization: Bearer <CRON_SECRET> on scheduled/manual trigger."""
    cron_secret = os.getenv("CRON_SECRET", "").strip()
    auth_header = request.headers.get("authorization", "")
    expected = f"Bearer {cron_secret}"
    if not cron_secret or not hmac.compare_digest(auth_header, expected):
        raise HTTPException(status_code=401, detail="Unauthorized")


_prepare_serverless_env()

app = FastAPI(
    title="Daily Stock Analysis (Vercel Cron)",
    version="1.0.0",
)


@app.get("/")
def root() -> Dict[str, Any]:
    """Return service metadata without exposing secrets."""
    raw_stocks = os.getenv("STOCK_LIST", "")
    watchlist = [s.strip() for s in raw_stocks.split(",") if s.strip()]
    return {
        "service": "daily_stock_analysis",
        "status": "ok",
        "schedule": "30 14 * * * (Asia/Shanghai)",
        "watchlist_count": len(watchlist),
        "vercel_env": os.getenv("VERCEL_ENV", "local"),
    }


@app.get("/health")
@app.get("/api/health")
def health() -> Dict[str, str]:
    """Health check endpoint."""
    return {
        "status": "ok",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.api_route("/api/cron/daily-analysis", methods=["POST", "GET"])
def run_daily_analysis_cron(
    request: Request,
    force: bool = Query(default=False, description="Bypass trading-day check when true"),
) -> Dict[str, Any]:
    """Execute one full stock analysis + market review + notification push run."""
    _verify_cron_auth(request)
    if not _RUN_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Analysis run already in progress")

    started_at = time.monotonic()
    try:
        _prepare_serverless_env()
        _patch_readonly_paths()

        import main as cli_main
        from src.config import Config

        Config.reset_instance()
        argv = ["--force-run"] if force else []
        exit_code = cli_main.main(argv)
        duration_sec = round(time.monotonic() - started_at, 2)
        if exit_code != 0:
            raise HTTPException(
                status_code=500,
                detail=f"Analysis exited with code {exit_code} after {duration_sec}s",
            )
        return {
            "status": "ok",
            "exit_code": exit_code,
            "forced": force,
            "duration_seconds": duration_sec,
            "finished_at": datetime.now(timezone.utc).isoformat(),
        }
    finally:
        _RUN_LOCK.release()
