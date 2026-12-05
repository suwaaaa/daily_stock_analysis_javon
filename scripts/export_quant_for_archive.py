#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Export one day of quant history and POST it to the Vercel archive.

The GitHub Actions runner that backfills the quant series is ephemeral, so the
rows disappear with the job. This script reads the latest ``quant_factor_daily``
and ``outlook_forecasts`` snapshot from the local SQLite database and pushes it
to ``/api/quant/sync``, which stores it in Upstash next to the analysis archive.

Usage:
    python scripts/export_quant_for_archive.py --url https://<app>/api/quant/sync --days 60
    python scripts/export_quant_for_archive.py --url ... --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

MAX_PAYLOAD_BYTES = 512 * 1024
QUANT_FIELDS = (
    "close",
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
    "composite_score",
)

ROTATION_FIELDS = (
    "pct_1d",
    "pct_5d",
    "pct_20d",
    "net_inflow_yi",
    "rank",
    "rank_prev",
    "rank_change",
    "phase",
)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="导出量化因子历史并推送到 Vercel 归档")
    parser.add_argument(
        "--url",
        default=os.getenv("QUANT_SYNC_URL", "") or os.getenv("HISTORY_SYNC_URL", ""),
        help="量化归档接口地址（默认由 HISTORY_SYNC_URL 推导）",
    )
    parser.add_argument("--token", default=os.getenv("HISTORY_SYNC_TOKEN", ""), help="归档接口 Token")
    parser.add_argument("--date", default="", help="只导出指定交易日（默认最近一天）")
    parser.add_argument("--days", type=int, default=60, help="导出最近 N 个交易日（默认 60）")
    parser.add_argument("--limit", type=int, default=400, help="最多导出的标的数量")
    parser.add_argument("--dry-run", action="store_true", help="只打印摘要，不发送")
    return parser.parse_args()


def _sync_url(raw: str) -> str:
    """Derive the quant sync endpoint from the configured history sync URL."""
    value = (raw or "").strip().rstrip("/")
    if not value:
        return ""
    if value.endswith("/api/quant/sync"):
        return value
    if value.endswith("/api/history/sync"):
        return value[: -len("/api/history/sync")] + "/api/quant/sync"
    return value + "/api/quant/sync"


def _round(value: Any, digits: int = 4) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


def _load_snapshot(target_date: str, days: int, limit: int) -> Dict[str, Any]:
    from src.repositories.quant_history_repo import QuantHistoryRepository

    repo = QuantHistoryRepository()
    with repo.db.session_scope() as session:
        from src.storage import (
            OutlookForecastRecord,
            QuantFactorDailyRecord,
            SectorRotationDailyRecord,
        )

        date_query = session.query(QuantFactorDailyRecord.trade_date)
        if target_date:
            date_query = date_query.filter(
                QuantFactorDailyRecord.trade_date == target_date
            )
        newest = date_query.order_by(QuantFactorDailyRecord.trade_date.desc()).first()
        if newest is None:
            return {"trade_date": "", "factors": [], "forecasts": []}
        day = newest[0]

        factor_rows = (
            session.query(QuantFactorDailyRecord)
            .filter(QuantFactorDailyRecord.trade_date == day)
            .order_by(QuantFactorDailyRecord.code.asc())
            .limit(max(1, int(limit)))
            .all()
        )
        factors: List[Dict[str, Any]] = []
        for row in factor_rows:
            record: Dict[str, Any] = {
                "code": row.code,
                "trade_date": row.trade_date.strftime("%Y-%m-%d"),
            }
            for field in QUANT_FIELDS:
                value = getattr(row, field, None)
                record[field] = value if field == "quant_regime" else _round(value)
            factors.append(record)

        forecast_rows = (
            session.query(OutlookForecastRecord)
            .filter(OutlookForecastRecord.trade_date == day)
            .order_by(OutlookForecastRecord.code.asc())
            .limit(max(1, int(limit)))
            .all()
        )
        forecasts: List[Dict[str, Any]] = []
        for row in forecast_rows:
            forecasts.append(
                {
                    "code": row.code,
                    "trade_date": row.trade_date.strftime("%Y-%m-%d"),
                    "horizon_days": row.horizon_days,
                    "ref_close": _round(row.ref_close),
                    "probabilities": {
                        "up": _round(row.prob_up),
                        "flat": _round(row.prob_flat),
                        "down": _round(row.prob_down),
                    },
                    "support": _round(row.support),
                    "resistance": _round(row.resistance),
                    "trigger": row.trigger_condition,
                    "invalidation": row.invalidation_condition,
                    "confidence": row.confidence,
                    "model_version": row.model_version,
                    "settled_close": _round(row.settled_close),
                    "realized_return_pct": _round(row.realized_return_pct),
                    "hit": row.hit,
                }
            )
        # Board data can lag the K-line by a session, so the rotation day is
        # picked independently instead of being filtered by the factor day.
        rotation_day_row = (
            session.query(SectorRotationDailyRecord.trade_date)
            .order_by(SectorRotationDailyRecord.trade_date.desc())
            .first()
        )
        rotation_day = rotation_day_row[0] if rotation_day_row else None
        return {
            "trade_date": day.strftime("%Y-%m-%d"),
            "days": days,
            "factors": factors,
            "forecasts": forecasts,
            "rotation": _rotation_rows(session, SectorRotationDailyRecord, rotation_day)
            if rotation_day
            else [],
            "rotation_date": rotation_day.strftime("%Y-%m-%d") if rotation_day else "",
        }


def _rotation_rows(session: Any, record: Any, day: Any) -> List[Dict[str, Any]]:
    """Read the sector rotation snapshot for *day* (empty when not collected)."""
    try:
        rows = (
            session.query(record)
            .filter(record.trade_date == day)
            .order_by(record.rank.asc())
            .limit(200)
            .all()
        )
    except Exception:  # pragma: no cover - table missing in older databases
        return []
    payload: List[Dict[str, Any]] = []
    for row in rows:
        item: Dict[str, Any] = {
            "sector": row.sector,
            "trade_date": row.trade_date.strftime("%Y-%m-%d"),
        }
        for field in ROTATION_FIELDS:
            value = getattr(row, field, None)
            if field == "phase":
                item[field] = value
            elif field in ("rank", "rank_prev", "rank_change"):
                item[field] = int(value) if value is not None else None
            else:
                item[field] = _round(value)
        payload.append(item)
    return payload


def build_payload(snapshot: Dict[str, Any], *, commit: str = "") -> Dict[str, Any]:
    return {
        "trade_date": snapshot.get("trade_date"),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "commit": commit,
        "factors": snapshot.get("factors") or [],
        "forecasts": snapshot.get("forecasts") or [],
        "rotation": snapshot.get("rotation") or [],
        "rotation_date": snapshot.get("rotation_date") or "",
    }


def _post_json(url: str, token: str, payload: Dict[str, Any]) -> int:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": f"Bearer {token}",
            "User-Agent": "dsa-quant-archive/1",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return int(response.status)


def main() -> int:
    args = _parse_args()
    commit = (os.getenv("GITHUB_SHA", "") or "")[:12]

    try:
        snapshot = _load_snapshot(args.date.strip(), args.days, args.limit)
    except Exception as exc:  # pragma: no cover - environment dependent
        print(f"quant export skipped: cannot read database ({type(exc).__name__}: {exc})")
        return 0

    if not snapshot.get("trade_date") or not snapshot.get("factors"):
        print("quant export skipped: no quant factor rows found")
        return 0

    payload = build_payload(snapshot, commit=commit)
    size = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    if size > MAX_PAYLOAD_BYTES:
        print(f"quant export failed: payload too large ({size} bytes)")
        return 1

    print(
        f"quant export: date={payload['trade_date']} "
        f"factors={len(payload['factors'])} forecasts={len(payload['forecasts'])} "
        f"size={size} bytes"
    )
    if args.dry_run:
        print(json.dumps(payload, ensure_ascii=False)[:1500])
        return 0

    url = _sync_url(args.url)
    token = (args.token or "").strip()
    if not url:
        print("quant export skipped: HISTORY_SYNC_URL is not configured")
        return 0
    if not token:
        print("quant export failed: HISTORY_SYNC_TOKEN is not configured")
        return 1

    try:
        status = _post_json(url, token, payload)
    except urllib.error.HTTPError as exc:
        print(f"quant export failed: HTTP {exc.code}")
        return 1
    except Exception as exc:
        print(f"quant export failed: {type(exc).__name__}: {exc}")
        return 1

    print(f"quant export ok: HTTP {status}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
