# -*- coding: utf-8 -*-
"""Persistence for daily quant factors, sector rotation and outlook forecasts.

The daily analysis used to keep only the latest run in SQLite, so there was no
time series to calibrate against or to reason about a multi-week rotation. This
repository is the additive storage layer behind those needs:

* :class:`~src.storage.QuantFactorDailyRecord` — one row per instrument per day
* :class:`~src.storage.SectorRotationDailyRecord` — one row per sector per day
* :class:`~src.storage.OutlookForecastRecord` — every emitted forecast plus the
  realized outcome once the horizon elapses

All writes use (trade_date, key) upserts so a re-run on the same day refreshes
the row instead of duplicating it, and every public method fails open: callers
in the analysis pipeline must never break because persistence is unavailable.
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any, Dict, Iterable, List, Optional

from src.storage import (
    DatabaseManager,
    OutlookForecastRecord,
    QuantFactorDailyRecord,
    SectorRotationDailyRecord,
)

logger = logging.getLogger(__name__)

QUANT_DAILY_COLUMNS = (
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

ROTATION_COLUMNS = (
    "pct_1d",
    "pct_5d",
    "pct_20d",
    "net_inflow_yi",
    "rank",
    "rank_prev",
    "rank_change",
    "phase",
)


def parse_trade_date(value: Any) -> Optional[date]:
    """Normalize a date-like value into a ``datetime.date`` or ``None``."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not value:
        return None
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def _coerce_float(value: Any) -> Optional[float]:
    try:
        if value is None or isinstance(value, bool):
            return None
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _coerce_int(value: Any) -> Optional[int]:
    number = _coerce_float(value)
    if number is None:
        return None
    return int(round(number))


class QuantHistoryRepository:
    """DB access layer for the daily quant/rotation/outlook time series."""

    def __init__(self, db_manager: Optional[DatabaseManager] = None):
        self.db = db_manager or DatabaseManager.get_instance()

    # ------------------------------------------------------------------ quant
    def upsert_quant_daily(
        self,
        trade_date: Any,
        code: str,
        payload: Dict[str, Any],
    ) -> bool:
        """Insert or refresh one instrument's factor snapshot for a day."""
        day = parse_trade_date(trade_date)
        if day is None or not code:
            return False
        values: Dict[str, Any] = {"trade_date": day, "code": str(code)}
        for column in QUANT_DAILY_COLUMNS:
            # A partial payload must not wipe columns captured by an earlier run
            # of the same day (e.g. a retry that only refreshed prices).
            if column not in payload:
                continue
            raw = payload.get(column)
            if column == "quant_regime":
                values[column] = str(raw)[:32] if raw not in (None, "") else None
            elif column == "composite_score":
                values[column] = _coerce_int(raw)
            else:
                values[column] = _coerce_float(raw)
        try:
            with self.db.session_scope() as session:
                self._upsert(
                    session,
                    QuantFactorDailyRecord,
                    ("trade_date", "code"),
                    values,
                )
            return True
        except Exception as exc:  # pragma: no cover - defensive fail-open
            logger.warning("Failed to persist quant daily row: %s", exc)
            return False

    def list_quant_series(self, code: str, limit: int = 120) -> List[Dict[str, Any]]:
        """Return the most recent factor rows for one code, oldest first."""
        try:
            with self.db.session_scope() as session:
                rows = (
                    session.query(QuantFactorDailyRecord)
                    .filter(QuantFactorDailyRecord.code == str(code))
                    .order_by(QuantFactorDailyRecord.trade_date.desc())
                    .limit(max(1, int(limit)))
                    .all()
                )
                rows.reverse()
                return [self._row_to_dict(row) for row in rows]
        except Exception as exc:  # pragma: no cover - defensive fail-open
            logger.warning("Failed to read quant series: %s", exc)
            return []

    # --------------------------------------------------------------- rotation
    def upsert_sector_rotation(
        self,
        trade_date: Any,
        rows: Iterable[Dict[str, Any]],
    ) -> int:
        """Insert or refresh all sector rows for a day; returns rows written."""
        day = parse_trade_date(trade_date)
        if day is None:
            return 0
        written = 0
        try:
            with self.db.session_scope() as session:
                for row in rows:
                    sector = str(row.get("sector") or "").strip()
                    if not sector:
                        continue
                    values: Dict[str, Any] = {"trade_date": day, "sector": sector[:64]}
                    for column in ROTATION_COLUMNS:
                        raw = row.get(column)
                        if column == "phase":
                            values[column] = str(raw)[:16] if raw not in (None, "") else None
                        elif column in ("rank", "rank_prev", "rank_change"):
                            values[column] = _coerce_int(raw)
                        else:
                            values[column] = _coerce_float(raw)
                    self._upsert(
                        session,
                        SectorRotationDailyRecord,
                        ("trade_date", "sector"),
                        values,
                    )
                    written += 1
            return written
        except Exception as exc:  # pragma: no cover - defensive fail-open
            logger.warning("Failed to persist sector rotation: %s", exc)
            return 0

    def latest_rotation(
        self,
        trade_date: Optional[Any] = None,
        limit: int = 20,
    ) -> List[Dict[str, Any]]:
        """Return the newest rotation snapshot (optionally for one day)."""
        try:
            with self.db.session_scope() as session:
                day = parse_trade_date(trade_date)
                if day is None:
                    newest = (
                        session.query(SectorRotationDailyRecord.trade_date)
                        .order_by(SectorRotationDailyRecord.trade_date.desc())
                        .first()
                    )
                    if newest is None:
                        return []
                    day = newest[0]
                rows = (
                    session.query(SectorRotationDailyRecord)
                    .filter(SectorRotationDailyRecord.trade_date == day)
                    .order_by(SectorRotationDailyRecord.rank.asc())
                    .limit(max(1, int(limit)))
                    .all()
                )
                return [self._row_to_dict(row) for row in rows]
        except Exception as exc:  # pragma: no cover - defensive fail-open
            logger.warning("Failed to read sector rotation: %s", exc)
            return []

    def recent_rotation_moves(self, before: Any, days: int = 10) -> List[Dict[str, Any]]:
        """Return ``pct_1d`` rows for the newest *days* sessions before *before*.

        Price-only sources (Sina/THS) do not expose 5/10-day legs, so the service
        recompounds these stored daily moves instead of leaving the column blank
        forever. Ordered newest first, one dict per (date, sector) pair.
        """
        day = parse_trade_date(before)
        if day is None:
            return []
        try:
            with self.db.session_scope() as session:
                dates = [
                    row[0]
                    for row in session.query(SectorRotationDailyRecord.trade_date)
                    .filter(SectorRotationDailyRecord.trade_date < day)
                    .distinct()
                    .order_by(SectorRotationDailyRecord.trade_date.desc())
                    .limit(max(1, int(days)))
                    .all()
                ]
                if not dates:
                    return []
                rows = (
                    session.query(SectorRotationDailyRecord)
                    .filter(SectorRotationDailyRecord.trade_date.in_(dates))
                    .order_by(SectorRotationDailyRecord.trade_date.desc())
                    .all()
                )
                return [self._row_to_dict(row) for row in rows]
        except Exception as exc:  # pragma: no cover - defensive fail-open
            logger.warning("Failed to read sector rotation history: %s", exc)
            return []

    def rotation_before(self, trade_date: Any) -> List[Dict[str, Any]]:
        """Return the snapshot of the newest day strictly before *trade_date*."""
        day = parse_trade_date(trade_date)
        if day is None:
            return []
        try:
            with self.db.session_scope() as session:
                newest = (
                    session.query(SectorRotationDailyRecord.trade_date)
                    .filter(SectorRotationDailyRecord.trade_date < day)
                    .order_by(SectorRotationDailyRecord.trade_date.desc())
                    .first()
                )
                if newest is None:
                    return []
                rows = (
                    session.query(SectorRotationDailyRecord)
                    .filter(SectorRotationDailyRecord.trade_date == newest[0])
                    .order_by(SectorRotationDailyRecord.rank.asc())
                    .all()
                )
                return [self._row_to_dict(row) for row in rows]
        except Exception as exc:  # pragma: no cover - defensive fail-open
            logger.warning("Failed to read previous sector rotation: %s", exc)
            return []

    # ---------------------------------------------------------------- outlook
    def save_forecast(
        self,
        trade_date: Any,
        code: str,
        outlook: Dict[str, Any],
        ref_close: Any = None,
    ) -> bool:
        """Store one forecast; re-running the same day refreshes it."""
        day = parse_trade_date(trade_date)
        probabilities = outlook.get("probabilities") if isinstance(outlook, dict) else None
        if day is None or not code or not isinstance(probabilities, dict):
            return False
        close = _coerce_float(ref_close)
        if close is None:
            close = _coerce_float(outlook.get("ref_close"))
        values = {
            "trade_date": day,
            "code": str(code),
            "horizon_days": _coerce_int(outlook.get("horizon_days")) or 20,
            "ref_close": close,
            "prob_up": _coerce_float(probabilities.get("up")),
            "prob_flat": _coerce_float(probabilities.get("flat")),
            "prob_down": _coerce_float(probabilities.get("down")),
            "support": _coerce_float(outlook.get("support")),
            "resistance": _coerce_float(outlook.get("resistance")),
            "trigger_condition": self._trim(outlook.get("trigger"), 255),
            "invalidation_condition": self._trim(outlook.get("invalidation"), 255),
            "confidence": self._trim(outlook.get("confidence"), 16),
            "model_version": self._trim(outlook.get("model_version"), 32),
        }
        try:
            with self.db.session_scope() as session:
                self._upsert(
                    session,
                    OutlookForecastRecord,
                    ("trade_date", "code", "horizon_days"),
                    values,
                )
            return True
        except Exception as exc:  # pragma: no cover - defensive fail-open
            logger.warning("Failed to persist outlook forecast: %s", exc)
            return False

    def list_forecasts(self, code: Optional[str] = None, limit: int = 60) -> List[Dict[str, Any]]:
        """Return stored forecasts, newest first, for inspection or calibration."""
        try:
            with self.db.session_scope() as session:
                query = session.query(OutlookForecastRecord)
                if code:
                    query = query.filter(OutlookForecastRecord.code == str(code))
                rows = (
                    query.order_by(OutlookForecastRecord.trade_date.desc())
                    .limit(max(1, int(limit)))
                    .all()
                )
                return [self._row_to_dict(row) for row in rows]
        except Exception as exc:  # pragma: no cover - defensive fail-open
            logger.warning("Failed to read outlook forecasts: %s", exc)
            return []

    def list_unsettled_forecasts(self, limit: int = 500) -> List[Dict[str, Any]]:
        """Return forecasts whose outcome has not been filled yet, oldest first."""
        try:
            with self.db.session_scope() as session:
                rows = (
                    session.query(OutlookForecastRecord)
                    .filter(OutlookForecastRecord.settled_close.is_(None))
                    .order_by(OutlookForecastRecord.trade_date.asc())
                    .limit(max(1, int(limit)))
                    .all()
                )
                return [self._row_to_dict(row) for row in rows]
        except Exception as exc:  # pragma: no cover - defensive fail-open
            logger.warning("Failed to list unsettled outlook forecasts: %s", exc)
            return []

    def settle_forecast(
        self,
        forecast_id: int,
        settled_close: Any,
        hit: Optional[bool] = None,
    ) -> bool:
        """Fill the realized outcome of a matured forecast."""
        close = _coerce_float(settled_close)
        if close is None:
            return False
        try:
            with self.db.session_scope() as session:
                row = session.get(OutlookForecastRecord, int(forecast_id))
                if row is None:
                    return False
                row.settled_close = close
                realized = None
                if row.ref_close:
                    realized = round((close - row.ref_close) / row.ref_close * 100.0, 4)
                row.realized_return_pct = realized
                row.hit = hit
                row.settled_at = datetime.now()
            return True
        except Exception as exc:  # pragma: no cover - defensive fail-open
            logger.warning("Failed to settle outlook forecast: %s", exc)
            return False

    # ----------------------------------------------------------------- helpers
    @staticmethod
    def _trim(value: Any, limit: int) -> Optional[str]:
        if value in (None, ""):
            return None
        return str(value)[:limit]

    @staticmethod
    def _upsert(session, model, key_columns, values) -> None:
        """Portable (get-or-create + update) upsert usable on any backend."""
        filters = [getattr(model, column) == values[column] for column in key_columns]
        row = session.query(model).filter(*filters).first()
        if row is None:
            session.add(model(**values))
            return
        for column, value in values.items():
            setattr(row, column, value)

    @staticmethod
    def _row_to_dict(row) -> Dict[str, Any]:
        payload = {
            column.name: getattr(row, column.name)
            for column in row.__table__.columns
        }
        trade_date = payload.get("trade_date")
        if trade_date is not None:
            payload["trade_date"] = trade_date.strftime("%Y-%m-%d")
        return payload
