# -*- coding: utf-8 -*-
"""Vercel entrypoint that dispatches the daily analysis run to GitHub Actions.

Running the full analysis pipeline inside a serverless invocation does not fit the
platform limits. Measured on 2026-12-02: the run reached the 300s ceiling while
still working on the market review plus the first stock, so no report was produced.

This entrypoint therefore dispatches ``.github/workflows/00-daily-analysis.yml``
through the GitHub REST API and returns immediately. The analysis itself runs on
GitHub Actions, which has no comparable duration limit and keeps its own run
history and artifacts.
"""

from __future__ import annotations

import hmac
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict

import httpx
from fastapi import FastAPI, HTTPException, Query, Request

logger = logging.getLogger(__name__)

_GITHUB_API = "https://api.github.com"
_DEFAULT_WORKFLOW_FILE = "00-daily-analysis.yml"
_DEFAULT_REF = "main"


def _verify_cron_auth(request: Request) -> None:
    """Validate Authorization: Bearer <CRON_SECRET> on the scheduled trigger."""
    cron_secret = os.getenv("CRON_SECRET", "").strip()
    auth_header = request.headers.get("authorization", "")
    expected = f"Bearer {cron_secret}"
    if not cron_secret or not hmac.compare_digest(auth_header, expected):
        raise HTTPException(status_code=401, detail="Unauthorized")


def _setting(name: str) -> str:
    """Return a required setting, failing loudly instead of dispatching nowhere."""
    value = os.getenv(name, "").strip()
    if not value:
        raise HTTPException(status_code=500, detail=f"Missing required setting: {name}")
    return value


def _dispatch_daily_analysis(force_run: bool) -> Dict[str, Any]:
    """Trigger the analysis workflow on GitHub Actions."""
    token = _setting("GITHUB_DISPATCH_TOKEN")
    repository = _setting("GITHUB_REPOSITORY")
    workflow_file = os.getenv("GITHUB_WORKFLOW_FILE", "").strip() or _DEFAULT_WORKFLOW_FILE
    ref = os.getenv("GITHUB_DISPATCH_REF", "").strip() or _DEFAULT_REF

    url = f"{_GITHUB_API}/repos/{repository}/actions/workflows/{workflow_file}/dispatches"
    payload = {"ref": ref, "inputs": {"mode": "full", "force_run": force_run}}
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    try:
        response = httpx.post(url, json=payload, headers=headers, timeout=15.0)
    except httpx.HTTPError as exc:
        logger.error("GitHub dispatch request failed: %s", type(exc).__name__)
        raise HTTPException(
            status_code=502,
            detail=f"GitHub dispatch request failed: {type(exc).__name__}",
        ) from None

    # The GitHub dispatches endpoint answers 204 No Content on success.
    if response.status_code != 204:
        logger.error("GitHub dispatch rejected with HTTP %s", response.status_code)
        raise HTTPException(
            status_code=502,
            detail=f"GitHub dispatch rejected with HTTP {response.status_code}",
        )

    dispatched_at = datetime.now(timezone.utc).isoformat()
    logger.info(
        "Dispatched %s on %s@%s at %s", workflow_file, repository, ref, dispatched_at
    )
    return {
        "status": "dispatched",
        "repository": repository,
        "workflow": workflow_file,
        "ref": ref,
        "force_run": force_run,
        "dispatched_at": dispatched_at,
        "runs_url": f"https://github.com/{repository}/actions/workflows/{workflow_file}",
    }


app = FastAPI(
    title="Daily Stock Analysis (Vercel trigger)",
    version="2.0.0",
)


@app.get("/")
def root() -> Dict[str, Any]:
    """Return service metadata without exposing secrets."""
    return {
        "service": "daily_stock_analysis",
        "status": "ok",
        "role": "dispatches the analysis workflow on GitHub Actions",
        "repository": os.getenv("GITHUB_REPOSITORY", "").strip() or None,
        "workflow": os.getenv("GITHUB_WORKFLOW_FILE", "").strip() or _DEFAULT_WORKFLOW_FILE,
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
    force_run: bool = Query(default=False, description="Skip the trading-day check"),
) -> Dict[str, Any]:
    """Dispatch one full analysis run on GitHub Actions."""
    _verify_cron_auth(request)
    return _dispatch_daily_analysis(force_run)
