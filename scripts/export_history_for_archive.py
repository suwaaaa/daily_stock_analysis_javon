#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Export recent analysis history and POST it to the Vercel read-only archive.

The daily analysis runs on an ephemeral GitHub Actions runner, so its SQLite
database disappears with the job. This script is the bridge: it reads the rows
written during the current run, builds a compact versioned payload and sends it
to the Vercel app, which stores it in Upstash and renders a private history page.

Usage:
    python scripts/export_history_for_archive.py --url https://<app>/api/history/sync --hours 24
    python scripts/export_history_for_archive.py --url ... --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

SCHEMA_VERSION = 2
MAX_PAYLOAD_BYTES = 512 * 1024
SUMMARY_LIMIT = 600

QUANT_KEYS = (
    "atr_pct",
    "hv_20_annualized_pct",
    "max_drawdown_60_pct",
    "dist_from_high_60_pct",
    "roc_5_pct",
    "roc_20_pct",
    "roc_60_pct",
    "mfi_14",
    "adx_14",
    "quant_regime",
    "quant_composite_score",
)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="导出当日分析历史并推送到 Vercel 归档")
    parser.add_argument("--url", default=os.getenv("HISTORY_SYNC_URL", ""), help="归档接口地址")
    parser.add_argument("--token", default=os.getenv("HISTORY_SYNC_TOKEN", ""), help="归档接口 Token")
    parser.add_argument("--hours", type=int, default=24, help="只导出最近 N 小时写入的记录")
    parser.add_argument("--limit", type=int, default=80, help="最多导出的记录数")
    parser.add_argument("--dry-run", action="store_true", help="只打印摘要，不发送")
    return parser.parse_args()


def _json_object(raw: Optional[str]) -> Dict[str, Any]:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _truncate(value: Any, limit: int = SUMMARY_LIMIT) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return text[:limit]


def _pick_quant(record: Dict[str, Any], dashboard: Dict[str, Any]) -> Dict[str, Any]:
    data = dashboard.get("data_perspective")
    data = data if isinstance(data, dict) else {}
    quant = data.get("quant")
    if not isinstance(quant, dict) or not quant:
        quant = record.get("quant_factors") if isinstance(record.get("quant_factors"), dict) else {}
    return {key: quant[key] for key in QUANT_KEYS if quant.get(key) is not None}


def _pick_outlook(dashboard: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Compact the deterministic outlook so the archive page can show it.

    ``None`` (not ``{}``) means the run produced no forecast, which the page
    renders as ``-`` instead of a zeroed scenario.
    """
    outlook = dashboard.get("outlook")
    if not isinstance(outlook, dict) or not outlook:
        return None
    probabilities = outlook.get("probabilities")
    if not isinstance(probabilities, dict):
        return None
    picked: Dict[str, Any] = {
        "horizon_days": outlook.get("horizon_days"),
        "probabilities": {
            key: probabilities.get(key) for key in ("up", "flat", "down")
        },
        "support": outlook.get("support"),
        "resistance": outlook.get("resistance"),
        "trigger": _truncate(outlook.get("trigger"), 160),
        "invalidation": _truncate(outlook.get("invalidation"), 160),
        "confidence": outlook.get("confidence"),
        "model_version": outlook.get("model_version"),
    }
    return picked


def build_record(row: Any) -> Dict[str, Any]:
    """Convert one AnalysisHistory row into a compact archive record."""
    raw_result = _json_object(getattr(row, "raw_result", None))
    dashboard = raw_result.get("dashboard")
    dashboard = dashboard if isinstance(dashboard, dict) else {}
    core = dashboard.get("core_conclusion") if isinstance(dashboard.get("core_conclusion"), dict) else {}
    data = dashboard.get("data_perspective") if isinstance(dashboard.get("data_perspective"), dict) else {}
    battle = dashboard.get("battle_plan") if isinstance(dashboard.get("battle_plan"), dict) else {}

    context = _json_object(getattr(row, "context_snapshot", None))
    enhanced = context.get("enhanced_context") if isinstance(context.get("enhanced_context"), dict) else {}
    trend = enhanced.get("trend_analysis") if isinstance(enhanced.get("trend_analysis"), dict) else {}

    position_advice = core.get("position_advice") if isinstance(core.get("position_advice"), dict) else {}
    sniper = battle.get("sniper_points") if isinstance(battle.get("sniper_points"), dict) else {}

    created_at = getattr(row, "created_at", None)
    return {
        "record_id": int(getattr(row, "id", 0) or 0),
        "query_id": getattr(row, "query_id", None),
        "code": getattr(row, "code", ""),
        "name": getattr(row, "name", None),
        "report_type": getattr(row, "report_type", None),
        "created_at": created_at.isoformat(timespec="seconds") if created_at else None,
        "sentiment_score": getattr(row, "sentiment_score", None),
        "trend_prediction": getattr(row, "trend_prediction", None),
        "operation_advice": getattr(row, "operation_advice", None),
        "action": raw_result.get("action"),
        "action_label": raw_result.get("action_label"),
        "analysis_summary": _truncate(getattr(row, "analysis_summary", None)),
        "sniper": {
            key: sniper.get(key)
            for key in ("ideal_buy", "stop_loss", "take_profit")
            if sniper.get(key) is not None
        },
        "technical": {
            "trend_status": data.get("trend_status"),
            "volume_analysis": data.get("volume_analysis"),
            "chip_structure": data.get("chip_structure"),
        },
        "quant": _pick_quant(trend, dashboard),
        "outlook": _pick_outlook(dashboard),
        "position_advice": _truncate(position_advice.get("has_position"), 300),
    }


def build_payload(rows: List[Any], *, run_id: str, run_number: str, commit: str) -> Dict[str, Any]:
    records = [build_record(row) for row in rows]
    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "run_number": run_number,
        "commit": commit,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "records": records,
    }


def _load_rows(hours: int, limit: int) -> List[Any]:
    from src.config import Config
    from src.storage import AnalysisHistory, DatabaseManager

    Config.get_instance()
    db = DatabaseManager.get_instance()
    since = datetime.now() - timedelta(hours=max(1, int(hours)))
    session = db.get_session()
    try:
        return (
            session.query(AnalysisHistory)
            .filter(AnalysisHistory.created_at >= since)
            .order_by(AnalysisHistory.created_at.desc())
            .limit(max(1, min(int(limit), 200)))
            .all()
        )
    finally:
        session.close()


def _post_json(url: str, token: str, payload: Dict[str, Any]) -> int:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": f"Bearer {token}",
            "User-Agent": "dsa-history-archive/1",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return int(response.status)


def main() -> int:
    args = _parse_args()
    run_id = os.getenv("GITHUB_RUN_ID", "") or "manual"
    run_number = os.getenv("GITHUB_RUN_NUMBER", "") or ""
    commit = (os.getenv("GITHUB_SHA", "") or "")[:12]

    try:
        rows = _load_rows(args.hours, args.limit)
    except Exception as exc:  # pragma: no cover - environment dependent
        print(f"history export skipped: cannot read database ({type(exc).__name__}: {exc})")
        return 0

    if not rows:
        print(f"history export skipped: no rows in the last {args.hours}h")
        return 0

    payload = build_payload(rows, run_id=run_id, run_number=run_number, commit=commit)
    size = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    while size > MAX_PAYLOAD_BYTES and len(payload["records"]) > 1:
        payload["records"].pop()
        size = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    print(
        f"history export: {len(payload['records'])} record(s), "
        f"run={run_id}, size={size} bytes"
    )
    if args.dry_run:
        print(json.dumps(payload, ensure_ascii=False)[:2000])
        return 0

    url = (args.url or "").strip()
    token = (args.token or "").strip()
    if not url:
        print("history export skipped: HISTORY_SYNC_URL is not configured")
        return 0
    if not token:
        print("history export failed: HISTORY_SYNC_TOKEN is not configured")
        return 1

    try:
        status = _post_json(url, token, payload)
    except urllib.error.HTTPError as exc:
        print(f"history export failed: HTTP {exc.code}")
        return 1
    except Exception as exc:
        print(f"history export failed: {type(exc).__name__}: {exc}")
        return 1

    print(f"history export ok: HTTP {status}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
