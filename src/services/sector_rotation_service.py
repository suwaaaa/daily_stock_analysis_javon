# -*- coding: utf-8 -*-
"""A-share sector rotation snapshot.

The daily analysis already talks about sector flow as free text, but there is no
stored series to reason about rotation across days. This module is the manual
entry point (``main.py --sector-rotation``) that reads one day of sector board
performance plus sector fund flow, ranks the boards, derives a simple phase
label from the change against the previous snapshot, and persists the result in
``sector_rotation_daily``.

Everything is best-effort: a missing data source raises
:class:`RotationUnavailable` so callers can print a clear message instead of
writing zeros, and persistence failures never break the CLI.
"""

from __future__ import annotations

import logging
import time
from datetime import date, datetime
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

from src.repositories.quant_history_repo import QuantHistoryRepository, parse_trade_date

logger = logging.getLogger(__name__)

#: Phase codes kept stable and English; the UI/report layer maps them to labels.
PHASE_ACCELERATING = "accelerating"
PHASE_FADING = "fading"
PHASE_ACCUMULATING = "accumulating"
PHASE_DIVERGING = "diverging"

#: A rank move of at least this many places counts as a real rotation shift.
PHASE_RANK_SHIFT = 3


class RotationUnavailable(RuntimeError):
    """Raised when no sector data source could be read."""


def _as_float(value: Any) -> Optional[float]:
    try:
        if value is None or value == "":
            return None
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:  # NaN
        return None
    return number


def _pick_column(columns: Sequence[str], *needles: str) -> Optional[str]:
    lowered = {str(column): str(column) for column in columns}
    for column in lowered:
        if all(needle in column for needle in needles):
            return column
    return None


_FETCH_ATTEMPTS = 2
_FETCH_RETRY_DELAY_SECONDS = 1.0


def _fetch_with_retry(label: str, fetch: Callable[[], Any], attempts: int = _FETCH_ATTEMPTS) -> Any:
    """Call *fetch* a few times before giving up; East Money throttles shared runner IPs."""
    last_error: Optional[BaseException] = None
    for attempt in range(1, max(1, attempts) + 1):
        try:
            return fetch()
        except Exception as exc:  # pragma: no cover - network dependent
            last_error = exc
            logger.warning("%s failed (attempt %s/%s): %s", label, attempt, attempts, exc)
            if attempt < attempts:
                time.sleep(_FETCH_RETRY_DELAY_SECONDS)
    raise RotationUnavailable(f"{label} unavailable: {last_error}") from last_error


def _eastmoney_rows(ak) -> List[Dict[str, Any]]:
    """East Money industry board: 1-day move plus 5/10-day moves and inflow."""
    rows: Dict[str, Dict[str, Any]] = {}
    source_count = 0

    try:
        board = _fetch_with_retry("Sector board fetch", ak.stock_board_industry_name_em)
    except RotationUnavailable as exc:
        logger.warning("Sector board rows unavailable: %s", exc)
        board = None

    if board is not None and not getattr(board, "empty", True):
        columns = list(board.columns)
        name_col = _pick_column(columns, "板块名称") or _pick_column(columns, "名称")
        pct_col = _pick_column(columns, "涨跌幅")
        if name_col and pct_col:
            source_count += 1
            for _, row in board.iterrows():
                name = str(row.get(name_col) or "").strip()
                if not name:
                    continue
                rows[name] = {"sector": name, "pct_1d": _as_float(row.get(pct_col))}

    for indicator, key in (("5日", "pct_5d"), ("10日", "pct_20d")):
        try:
            flow = _fetch_with_retry(
                f"Sector fund flow ({indicator})",
                lambda: ak.stock_sector_fund_flow_rank(indicator=indicator, sector_type="行业资金流"),
            )
        except RotationUnavailable as exc:
            logger.warning("%s", exc)
            continue
        if flow is None or getattr(flow, "empty", True):
            continue
        columns = list(flow.columns)
        name_col = _pick_column(columns, "名称") or _pick_column(columns, "板块名称")
        pct_col = _pick_column(columns, f"{indicator}涨跌幅")
        inflow_col = _pick_column(columns, "主力净流入", "净额")
        if not name_col:
            continue
        source_count += 1
        for _, row in flow.iterrows():
            name = str(row.get(name_col) or "").strip()
            if not name:
                continue
            entry = rows.setdefault(name, {"sector": name, "pct_1d": None})
            if pct_col and entry.get(key) is None:
                entry[key] = _as_float(row.get(pct_col))
            if indicator == "5日" and inflow_col and entry.get("net_inflow_yi") is None:
                inflow = _as_float(row.get(inflow_col))
                # AkShare reports yuan; the stored series uses 亿元.
                entry["net_inflow_yi"] = inflow / 1e8 if inflow is not None else None

    if not source_count or not rows:
        raise RotationUnavailable("East Money board rows are empty")
    return list(rows.values())


def _frame_rows(frame, name_candidates: Sequence[str]) -> List[Dict[str, Any]]:
    """Shape a sector frame as 1-day rows; only 涨跌幅 is taken from price-only sources."""
    if frame is None or getattr(frame, "empty", True):
        return []
    columns = list(frame.columns)
    name_col = None
    for needle in name_candidates:
        name_col = _pick_column(columns, needle)
        if name_col:
            break
    pct_col = _pick_column(columns, "涨跌幅")
    if not name_col or not pct_col:
        return []
    rows: List[Dict[str, Any]] = []
    for _, row in frame.iterrows():
        name = str(row.get(name_col) or "").strip()
        if not name:
            continue
        rows.append({"sector": name, "pct_1d": _as_float(row.get(pct_col))})
    return rows


def _sina_rows(ak) -> List[Dict[str, Any]]:
    """Sina industry board: reachable from CI runners where East Money blocks.

    Sina only exposes a 1-day move, so 5/10-day legs and inflow stay unknown
    instead of being fabricated.
    """
    frame = _fetch_with_retry("Sina sector board", lambda: ak.stock_sector_spot(indicator="新浪行业"))
    return _frame_rows(frame, ("板块", "名称"))


def _ths_rows(ak) -> List[Dict[str, Any]]:
    """THS industry board, third choice when both other sources are blocked."""
    frame = _fetch_with_retry("THS sector board", ak.stock_board_industry_name_ths)
    return _frame_rows(frame, ("板块", "名称"))


def default_fetch_sector_rows() -> List[Dict[str, Any]]:
    """Read one day of sector performance, preferring the richest source.

    East Money supplies 1/5/10-day moves and main-fund inflow; Sina and THS are
    price-only fallbacks so shared CI runners still get a rotation snapshot.
    Rows shaped as ``{"sector", "pct_1d", "pct_5d", "pct_20d",
    "net_inflow_yi"}``; unsupported fields stay ``None`` rather than ``0``.
    """
    try:
        import akshare as ak
    except Exception as exc:  # pragma: no cover - dependency guard
        raise RotationUnavailable(f"AkShare is not available: {exc}") from exc

    errors: List[str] = []
    for label, fetch in (("East Money", _eastmoney_rows), ("Sina", _sina_rows), ("THS", _ths_rows)):
        try:
            rows = fetch(ak)
        except RotationUnavailable as exc:
            logger.warning("%s sector source unavailable: %s", label, exc)
            errors.append(f"{label}: {exc}")
            continue
        if rows:
            logger.info("Sector rotation source: %s (%s rows)", label, len(rows))
            return rows
        errors.append(f"{label}: returned no rows")
    raise RotationUnavailable("No sector data source returned rows (" + "; ".join(errors) + ")")


def _compound(pcts: Sequence[float]) -> float:
    """Compound a sequence of daily percentage moves into one percentage."""
    factor = 1.0
    for pct in pcts:
        factor *= 1.0 + pct / 100.0
    return (factor - 1.0) * 100.0


def _filled_leg(
    row: Dict[str, Any],
    history: Dict[str, Dict[str, Optional[float]]],
    dates: List[str],
    sessions: int,
) -> Optional[float]:
    """Recompound *sessions* daily moves ending today for one sector."""
    pct_1d = _as_float(row.get("pct_1d"))
    if pct_1d is None or len(dates) + 1 < sessions:
        return None
    sector = str(row.get("sector") or "").strip()
    series = [pct_1d]
    for day in dates[: sessions - 1]:
        value = history.get(day, {}).get(sector)
        if value is None:
            return None
        series.append(value)
    return _compound(series)


def fill_rolling_legs(
    rows: Iterable[Dict[str, Any]],
    history: Iterable[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Fill missing 5/10-day legs from stored snapshots of the same sector.

    Source values always win; only ``None`` legs are recompounded from our own
    daily history. A gap in the history leaves the leg ``None`` (rendered "-")
    instead of guessing across missing sessions.
    """
    per_date: Dict[str, Dict[str, Optional[float]]] = {}
    for item in history:
        day = str(item.get("trade_date") or "")[:10]
        if not day:
            continue
        per_date.setdefault(day, {})[str(item.get("sector") or "").strip()] = _as_float(
            item.get("pct_1d")
        )
    dates = sorted(per_date.keys(), reverse=True)
    filled: List[Dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        if _as_float(item.get("pct_5d")) is None:
            item["pct_5d"] = _filled_leg(item, per_date, dates, 5)
        if _as_float(item.get("pct_20d")) is None:
            item["pct_20d"] = _filled_leg(item, per_date, dates, 10)
        filled.append(item)
    return filled


def _momentum(row: Dict[str, Any]) -> float:
    """Blend of the 5-day and 1-day moves; missing legs fall back to the other."""
    pct_5d = _as_float(row.get("pct_5d"))
    pct_1d = _as_float(row.get("pct_1d"))
    if pct_5d is not None and pct_1d is not None:
        return 0.7 * pct_5d + 0.3 * pct_1d
    if pct_5d is not None:
        return pct_5d
    if pct_1d is not None:
        return pct_1d
    return 0.0


def compute_rotation(
    rows: Iterable[Dict[str, Any]],
    previous_ranks: Optional[Dict[str, int]] = None,
) -> List[Dict[str, Any]]:
    """Rank sectors by momentum and label each phase against the last snapshot."""
    prepared: List[Dict[str, Any]] = []
    for row in rows:
        sector = str(row.get("sector") or "").strip()
        if not sector:
            continue
        item = {
            "sector": sector[:64],
            "pct_1d": _as_float(row.get("pct_1d")),
            "pct_5d": _as_float(row.get("pct_5d")),
            "pct_20d": _as_float(row.get("pct_20d")),
            "net_inflow_yi": _as_float(row.get("net_inflow_yi")),
        }
        item["momentum"] = _momentum(item)
        prepared.append(item)

    prepared.sort(key=lambda item: item["momentum"], reverse=True)
    previous = previous_ranks or {}
    for index, item in enumerate(prepared, start=1):
        item["rank"] = index
        prev = previous.get(item["sector"])
        item["rank_prev"] = prev
        if prev is None:
            item["rank_change"] = None
            item["phase"] = PHASE_DIVERGING if item["momentum"] <= 0 else PHASE_ACCUMULATING
            continue
        change = prev - index  # positive means it climbed the table
        item["rank_change"] = change
        pct_5d = item["pct_5d"] or 0.0
        inflow = item["net_inflow_yi"]
        if change >= PHASE_RANK_SHIFT and pct_5d > 0:
            item["phase"] = PHASE_ACCELERATING
        elif change <= -PHASE_RANK_SHIFT and pct_5d < 0:
            item["phase"] = PHASE_FADING
        elif inflow is not None and inflow > 0 and (item["pct_1d"] or 0) <= 0:
            item["phase"] = PHASE_ACCUMULATING
        else:
            item["phase"] = PHASE_DIVERGING
    return prepared


def run_sector_rotation(
    *,
    as_of: Optional[str] = None,
    repo: Optional[QuantHistoryRepository] = None,
    fetcher: Optional[Callable[[], List[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Collect, rank and persist one rotation snapshot.

    Raises :class:`RotationUnavailable` when no source can be read; callers are
    expected to surface that as "data unavailable" rather than fabricate rows.
    """
    repository = repo or QuantHistoryRepository()
    trade_date = parse_trade_date(as_of) or date.today()
    raw_rows = (fetcher or default_fetch_sector_rows)()
    previous = {
        str(item.get("sector")): int(item["rank"])
        for item in repository.rotation_before(trade_date)
        if isinstance(item, dict) and item.get("rank") is not None
    }

    history = repository.recent_rotation_moves(trade_date, days=10)
    raw_rows = fill_rolling_legs(raw_rows, history)

    ranked = compute_rotation(raw_rows, previous)
    written = repository.upsert_sector_rotation(trade_date, ranked)
    stats = {
        "trade_date": trade_date.strftime("%Y-%m-%d"),
        "sectors": len(ranked),
        "written": written,
        "top": ranked[0]["sector"] if ranked else None,
        "bottom": ranked[-1]["sector"] if ranked else None,
        "available": written > 0,
    }
    logger.info(
        "Sector rotation completed: date=%s sectors=%s written=%s",
        stats["trade_date"], stats["sectors"], stats["written"],
    )
    return stats
