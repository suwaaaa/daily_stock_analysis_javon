# -*- coding: utf-8 -*-
"""Deterministic one-month scenario outlook built from the quant factors.

Why deterministic: the product promise is a *probability and conditional plan*,
not a price oracle. Every input here is already computed by
``src/quant_factors.py`` (ATR, ROC, MFI, ADX, regime, composite score), so the
outlook is reproducible, back-testable and cheap enough to run on every stock.

The output is intentionally small and JSON-safe::

    {
        "date": "2026-12-05",
        "horizon_days": 20,
        "ref_close": 1485.0,
        "probabilities": {"up": 0.52, "flat": 0.24, "down": 0.24},
        "scenarios": {"bull": {...}, "base": {...}, "bear": {...}},
        "support": 1425.0,
        "resistance": 1590.0,
        "trigger": "...",
        "invalidation": "...",
        "confidence": "medium",
        "model_version": "outlook-v1",
    }

Missing inputs degrade explicitly: when the price or the composite score is
unavailable the function returns ``None`` instead of inventing a number.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

MODEL_VERSION = "outlook-v1"
DEFAULT_HORIZON_DAYS = 20

_LABELS = {
    "zh": {
        "heading": "一个月展望",
        "up": "偏多",
        "flat": "震荡",
        "down": "偏空",
        "support": "支撑",
        "resistance": "阻力",
        "trigger": "触发",
        "invalidation": "失效",
        "confidence": "置信度",
        "confidence_high": "高",
        "confidence_medium": "中",
        "confidence_low": "低",
    },
    "en": {
        "heading": "One-month outlook",
        "up": "Bullish",
        "flat": "Range",
        "down": "Bearish",
        "support": "Support",
        "resistance": "Resistance",
        "trigger": "Trigger",
        "invalidation": "Invalidation",
        "confidence": "Confidence",
        "confidence_high": "high",
        "confidence_medium": "medium",
        "confidence_low": "low",
    },
}


def _num(value: Any) -> Optional[float]:
    """Coerce to a finite float, treating booleans and strings safely."""
    try:
        if value is None or isinstance(value, bool):
            return None
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _confidence_label(bars: Optional[float], adx: Optional[float]) -> str:
    """Confidence follows data depth and trend strength, never sentiment."""
    bars_value = _num(bars) or 0
    adx_value = _num(adx)
    if bars_value < 60:
        return "low"
    if bars_value >= 120 and adx_value is not None and adx_value >= 25:
        return "high"
    return "medium"


def build_outlook(
    quant: Dict[str, Any],
    *,
    price: Optional[float] = None,
    trade_date: Optional[str] = None,
    horizon_days: int = DEFAULT_HORIZON_DAYS,
    language: str = "zh",
) -> Optional[Dict[str, Any]]:
    """Build the scenario outlook for one instrument.

    Args:
        quant: quant factor mapping (as stored in ``data_perspective.quant``).
        price: reference close; falls back to ``quant["current_price"]``.
        trade_date: ISO date string stored alongside the forecast.
        horizon_days: trading days covered by the outlook (20 ≈ one month).
        language: label language carried inside the payload.

    Returns:
        The outlook payload, or ``None`` when price/score are unavailable.
    """
    if not isinstance(quant, dict) or not quant:
        return None
    if quant.get("sufficient_data") is False:
        return None

    ref_close = _num(price) or _num(quant.get("current_price"))
    score = _num(quant.get("quant_composite_score", quant.get("composite_score")))
    if not ref_close or ref_close <= 0 or score is None:
        return None

    score = _clamp(score, 0.0, 100.0)
    atr_pct = _num(quant.get("atr_pct")) or 0.0
    atr_pct = _clamp(atr_pct, 0.0, 30.0)
    roc_20 = _num(quant.get("roc_20_pct"))
    roc_60 = _num(quant.get("roc_60_pct"))
    mfi = _num(quant.get("mfi_14"))
    adx = _num(quant.get("adx_14"))
    dist_high = _num(quant.get("dist_from_high_60_pct"))
    regime = str(quant.get("quant_regime") or "").lower()

    # Base edge: composite score is a 0-100 conviction scale.
    prob_up = 0.25 + 0.5 * (score / 100.0)

    # Momentum confirmation should only nudge, never dominate the score.
    if roc_20 is not None and roc_20 > 0:
        prob_up += 0.02
    if roc_60 is not None:
        prob_up += 0.03 if roc_60 > 0 else -0.03
    if adx is not None and adx >= 25:
        prob_up += 0.02 if (roc_20 or 0) > 0 else -0.02
    if regime.startswith("trend"):
        prob_up += 0.02 if (roc_20 or 0) > 0 else -0.02
    elif regime.startswith("range"):
        prob_up -= 0.01

    # Mean reversion: extreme money flow is a contrarian risk, not a buy signal.
    if mfi is not None:
        if mfi >= 80:
            prob_up -= 0.05
        elif mfi <= 20:
            prob_up += 0.05

    if dist_high is not None:
        if dist_high >= -3:
            prob_up += 0.02
        elif dist_high <= -25:
            prob_up -= 0.02

    prob_up = _clamp(prob_up, 0.15, 0.80)
    prob_flat = _clamp(0.24 - abs(prob_up - 0.5) * 0.2, 0.15, 0.30)
    prob_down = max(0.05, 1.0 - prob_up - prob_flat)
    total = prob_up + prob_flat + prob_down
    prob_up, prob_flat, prob_down = (round(x / total, 4) for x in (prob_up, prob_flat, prob_down))

    resistance = _resistance(ref_close, dist_high, atr_pct)
    support = _support(quant, ref_close, atr_pct)
    if support is not None and resistance is not None and support >= resistance:
        # Degenerate range: widen the band instead of emitting nonsense levels.
        support = round(ref_close * (1 - 2 * atr_pct / 100.0), 4) or ref_close * 0.95
        if support >= resistance:
            resistance = round(ref_close * (1 + 2 * atr_pct / 100.0), 4)

    confidence = _confidence_label(quant.get("bars_analyzed"), adx)
    labels = _LABELS.get(language, _LABELS["zh"])

    bull_upside = _pct(resistance, ref_close)
    bear_upside = _pct(support, ref_close)

    return {
        "date": trade_date,
        "horizon_days": int(horizon_days),
        "ref_close": round(ref_close, 4),
        "probabilities": {"up": prob_up, "flat": prob_flat, "down": prob_down},
        "scenarios": {
            "bull": {"prob": prob_up, "target": resistance, "upside_pct": bull_upside},
            "base": {"prob": prob_flat, "target": round(ref_close, 4), "upside_pct": 0.0},
            "bear": {"prob": prob_down, "target": support, "upside_pct": bear_upside},
        },
        "support": support,
        "resistance": resistance,
        "trigger": _trigger(labels, resistance),
        "invalidation": _invalidation(labels, support),
        "confidence": confidence,
        "model_version": MODEL_VERSION,
        "language": language,
    }


def summarize_outlook(outlook: Dict[str, Any], language: str = "zh") -> str:
    """Render a one-line, notification-friendly summary of the outlook."""
    if not isinstance(outlook, dict):
        return ""
    labels = _LABELS.get(language, _LABELS["zh"])
    probabilities = outlook.get("probabilities") or {}
    up = _num(probabilities.get("up"))
    flat = _num(probabilities.get("flat"))
    down = _num(probabilities.get("down"))
    if up is None or flat is None or down is None:
        return ""

    parts = [
        f"{labels['up']} {up * 100:.0f}% / {labels['flat']} {flat * 100:.0f}% / "
        f"{labels['down']} {down * 100:.0f}%"
    ]
    resistance = _num(outlook.get("resistance"))
    support = _num(outlook.get("support"))
    if resistance is not None and support is not None:
        parts.append(f"{labels['resistance']} {resistance:.2f} / {labels['support']} {support:.2f}")
    trigger = str(outlook.get("trigger") or "").strip()
    if trigger:
        parts.append(f"{labels['trigger']}: {trigger}")
    invalidation = str(outlook.get("invalidation") or "").strip()
    if invalidation:
        parts.append(f"{labels['invalidation']}: {invalidation}")
    confidence = str(outlook.get("confidence") or "").strip()
    if confidence:
        parts.append(f"{labels['confidence']}: {labels.get('confidence_' + confidence, confidence)}")

    horizon = outlook.get("horizon_days")
    title = labels["heading"]
    if horizon:
        title = f"{title}({int(horizon)}D)"
    return f"🔮 {title}: " + "｜".join(parts)


def _resistance(price: float, dist_high: Optional[float], atr_pct: float) -> float:
    """Prefer the prior 60-day high; fall back to a 2×ATR extension."""
    if dist_high is not None and dist_high < 0:
        candidate = price / (1.0 + dist_high / 100.0)
        if candidate > price:
            return round(candidate, 4)
    return round(price * (1.0 + max(atr_pct, 1.0) * 2.0 / 100.0), 4)


def _support(quant: Dict[str, Any], price: float, atr_pct: float) -> Optional[float]:
    """Prefer the ATR long stop (2×ATR) and never exceed the reference price."""
    stop = _num(quant.get("atr_stop_loss_long"))
    if stop is not None and 0 < stop < price:
        return round(stop, 4)
    if atr_pct <= 0:
        return None
    return round(price * (1.0 - 2.0 * atr_pct / 100.0), 4)


def _pct(target: Optional[float], base: float) -> Optional[float]:
    if target is None or not base:
        return None
    return round((target - base) / base * 100.0, 4)


def _trigger(labels: Dict[str, str], resistance: Optional[float]) -> str:
    if resistance is None:
        return ""
    if labels is _LABELS["en"]:
        return (
            f"Close above {resistance:.2f} with volume ratio > 1.2 "
            f"for two sessions confirms the bullish leg"
        )
    return f"放量站上 {resistance:.2f}（量比>1.2 且连续 2 日收盘确认）"


def _invalidation(labels: Dict[str, str], support: Optional[float]) -> str:
    if support is None:
        return ""
    if labels is _LABELS["en"]:
        return f"A close below {support:.2f} invalidates the bullish setup"
    return f"收盘跌破 {support:.2f} 则看多逻辑失效"
