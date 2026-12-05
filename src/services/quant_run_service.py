# -*- coding: utf-8 -*-
"""On-demand quant history runs.

The daily analysis only captures today's factor snapshot, so the SQLite series
needs an explicit backfill once someone actually wants a multi-week view or a
hit-rate for the stored outlook. This module is that entry point: it rebuilds
the factor series from the bars already on disk (falling back to the normal
history loader) and settles every forecast whose horizon has elapsed.

Both operations are manual by design — they are triggered by ``main.py
--quant`` or by the ``quant`` mode of the analysis workflow, never by the
scheduled daily run. Every failure is per instrument and best-effort: a broken
code contributes to ``errors`` and the batch continues.
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

import pandas as pd

from src.quant_factors import compute_quant_factors
from src.repositories.quant_history_repo import (
    QUANT_DAILY_COLUMNS,
    QuantHistoryRepository,
    parse_trade_date,
)

logger = logging.getLogger(__name__)

#: Factor keys as serialized by ``QuantFactorResult.to_dict()``.
FACTOR_SOURCE_KEYS = {
    "close": "current_price",
    "atr_pct": "atr_pct",
    "hv_20_annualized_pct": "hv_20_annualized_pct",
    "max_drawdown_60_pct": "max_drawdown_60_pct",
    "dist_from_high_60_pct": "dist_from_high_60_pct",
    "roc_5_pct": "roc_5_pct",
    "roc_20_pct": "roc_20_pct",
    "roc_60_pct": "roc_60_pct",
    "mfi_14": "mfi_14",
    "adx_14": "adx_14",
    "quant_regime": "quant_regime",
    "composite_score": "quant_composite_score",
}

#: Realized move (percent) that separates an "up"/"down" outcome from "flat".
FLAT_BAND_PCT = 2.0

BarsLoader = Callable[[str, int], Optional[pd.DataFrame]]


def _default_bars_loader(code: str, min_days: int) -> Optional[pd.DataFrame]:
    """Load bars DB-first with the regular provider fallback."""
    from src.services.history_loader import load_history_df

    frame, _source = load_history_df(code, days=max(int(min_days), 120))
    return frame


def _frame_rows(frame: Any) -> List[Dict[str, Any]]:
    """Normalize a history frame into ascending OHLCV dicts with ISO dates."""
    if frame is None:
        return []
    if not isinstance(frame, pd.DataFrame):
        frame = pd.DataFrame(frame)
    if frame.empty:
        return []
    work = frame.copy()
    if "trade_date" in work.columns and "date" not in work.columns:
        work["date"] = work["trade_date"]
    if "date" not in work.columns:
        return []
    work["trade_date"] = pd.to_datetime(work["date"], errors="coerce").dt.strftime(
        "%Y-%m-%d"
    )
    work = work.dropna(subset=["trade_date", "close"]).sort_values("trade_date")
    rows: List[Dict[str, Any]] = []
    for record in work.to_dict("records"):
        rows.append(
            {
                "trade_date": str(record["trade_date"]),
                "open": record.get("open"),
                "high": record.get("high"),
                "low": record.get("low"),
                "close": record.get("close"),
                "volume": record.get("volume"),
            }
        )
    return rows


def _factor_payload(factors: Dict[str, Any]) -> Dict[str, Any]:
    """Map a factor dict onto the persisted column names."""
    payload: Dict[str, Any] = {}
    for column in QUANT_DAILY_COLUMNS:
        source = FACTOR_SOURCE_KEYS.get(column, column)
        if source in factors:
            payload[column] = factors.get(source)
    return payload


def settle_outcome(probabilities: Dict[str, Any], realized_pct: Optional[float]) -> Optional[bool]:
    """Return whether the most likely scenario matched the realized move."""
    if not isinstance(probabilities, dict) or realized_pct is None:
        return None
    probs = {
        "up": probabilities.get("up"),
        "flat": probabilities.get("flat"),
        "down": probabilities.get("down"),
    }
    numeric = {key: float(value) for key, value in probs.items() if value is not None}
    if not numeric:
        return None
    predicted = max(numeric, key=lambda key: numeric[key])
    if realized_pct >= FLAT_BAND_PCT:
        actual = "up"
    elif realized_pct <= -FLAT_BAND_PCT:
        actual = "down"
    else:
        actual = "flat"
    return predicted == actual


def settle_due_forecasts(
    *,
    as_of: Optional[str] = None,
    bars_loader: Optional[BarsLoader] = None,
    repo: Optional[QuantHistoryRepository] = None,
) -> Dict[str, int]:
    """Fill the realized outcome for every forecast whose horizon has elapsed."""
    repository = repo or QuantHistoryRepository()
    loader = bars_loader or _default_bars_loader
    cutoff = parse_trade_date(as_of) or date.today()
    stats = {"settled": 0, "skipped": 0, "errors": 0}

    pending = repository.list_unsettled_forecasts()
    cache: Dict[str, List[Dict[str, Any]]] = {}
    for row in pending:
        code = str(row.get("code") or "").strip()
        forecast_date = parse_trade_date(row.get("trade_date"))
        forecast_id = row.get("id")
        if not code or forecast_date is None or forecast_id is None:
            stats["skipped"] += 1
            continue
        try:
            if code not in cache:
                cache[code] = _frame_rows(loader(code, 260))
            bars = cache[code]
            index = next(
                (
                    position
                    for position, bar in enumerate(bars)
                    if bar["trade_date"] >= forecast_date.strftime("%Y-%m-%d")
                ),
                None,
            )
            horizon = int(row.get("horizon_days") or 20)
            if index is None or index + horizon >= len(bars):
                stats["skipped"] += 1
                continue
            matured_on = bars[index + horizon]["trade_date"]
            if parse_trade_date(matured_on) is None or parse_trade_date(matured_on) > cutoff:
                stats["skipped"] += 1
                continue
            settled_close = bars[index + horizon]["close"]
            ref_close = row.get("ref_close")
            realized = None
            try:
                if ref_close:
                    realized = round((float(settled_close) - float(ref_close)) / float(ref_close) * 100.0, 4)
            except (TypeError, ValueError):
                realized = None
            hit = settle_outcome(
                {
                    "up": row.get("prob_up"),
                    "flat": row.get("prob_flat"),
                    "down": row.get("prob_down"),
                },
                realized,
            )
            if repository.settle_forecast(int(forecast_id), settled_close, hit=hit):
                stats["settled"] += 1
            else:
                stats["skipped"] += 1
        except Exception as exc:  # pragma: no cover - defensive per-row guard
            logger.warning("Failed to settle forecast %s: %s", forecast_id, exc)
            stats["errors"] += 1
    return stats


def run_quant_batch(
    codes: Iterable[str],
    *,
    days: int = 60,
    as_of: Optional[str] = None,
    settle: bool = True,
    bars_loader: Optional[BarsLoader] = None,
    repo: Optional[QuantHistoryRepository] = None,
) -> Dict[str, Any]:
    """Backfill the factor series for *codes* and settle matured forecasts."""
    repository = repo or QuantHistoryRepository()
    loader = bars_loader or _default_bars_loader
    window = max(1, int(days or 60))
    cutoff = parse_trade_date(as_of)
    stats: Dict[str, Any] = {
        "codes": 0,
        "series_written": 0,
        "series_skipped": 0,
        "settled": 0,
        "settle_skipped": 0,
        "errors": 0,
        "days": window,
        "as_of": cutoff.strftime("%Y-%m-%d") if cutoff else None,
    }

    for raw in codes or []:
        code = str(raw or "").strip()
        if not code:
            continue
        stats["codes"] += 1
        try:
            bars = _frame_rows(loader(code, max(window * 2, 160)))
            if cutoff is not None:
                bars = [
                    bar for bar in bars
                    if bar["trade_date"] <= cutoff.strftime("%Y-%m-%d")
                ]
            if not bars:
                stats["errors"] += 1
                continue
            if len(bars) < 20:
                stats["series_skipped"] += 1
                continue
            start = max(19, len(bars) - window)
            for index in range(start, len(bars)):
                window_frame = pd.DataFrame(bars[: index + 1])
                factors = compute_quant_factors(window_frame, code).to_dict()
                if not factors.get("sufficient_data"):
                    stats["series_skipped"] += 1
                    continue
                payload = _factor_payload(factors)
                payload["close"] = bars[index]["close"]
                if repository.upsert_quant_daily(bars[index]["trade_date"], code, payload):
                    stats["series_written"] += 1
                else:
                    stats["series_skipped"] += 1
        except Exception as exc:  # pragma: no cover - per-code guard
            logger.warning("Quant batch failed for %s: %s", code, exc)
            stats["errors"] += 1

    if settle:
        settled = settle_due_forecasts(
            as_of=as_of,
            bars_loader=loader,
            repo=repository,
        )
        stats["settled"] = settled.get("settled", 0)
        stats["settle_skipped"] = settled.get("skipped", 0)
        stats["errors"] += settled.get("errors", 0)

    logger.info(
        "Quant batch finished: codes=%s written=%s skipped=%s settled=%s errors=%s",
        stats["codes"],
        stats["series_written"],
        stats["series_skipped"],
        stats["settled"],
        stats["errors"],
    )
    return stats
