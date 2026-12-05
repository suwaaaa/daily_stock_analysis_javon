# -*- coding: utf-8 -*-
"""Outlook service: deterministic scenario probabilities and their summary."""

from __future__ import annotations

import unittest

from src.services.outlook_service import MODEL_VERSION, build_outlook, summarize_outlook


def _quant(**overrides):
    base = {
        "composite_score": 70,
        "atr_pct": 2.0,
        "max_drawdown_60_pct": -8.0,
        "dist_from_high_60_pct": -3.0,
        "roc_5_pct": 1.2,
        "roc_20_pct": 4.0,
        "roc_60_pct": 9.0,
        "mfi_14": 55.0,
        "adx_14": 28.0,
        "quant_regime": "trend",
        "atr_stop_loss_long": 1380.0,
        "sufficient_data": True,
    }
    base.update(overrides)
    return base


class BuildOutlookTest(unittest.TestCase):
    def test_returns_none_without_enough_input(self) -> None:
        self.assertIsNone(build_outlook({}, price=100.0))
        self.assertIsNone(build_outlook({"composite_score": 60}, price=None))
        self.assertIsNone(build_outlook(_quant(sufficient_data=False), price=100.0))

    def test_probabilities_are_normalized(self) -> None:
        outlook = build_outlook(_quant(), price=100.0, trade_date="2026-12-05")

        self.assertIsNotNone(outlook)
        probabilities = outlook["probabilities"]
        self.assertEqual(set(probabilities), {"up", "flat", "down"})
        self.assertAlmostEqual(sum(probabilities.values()), 1.0, places=6)
        for value in probabilities.values():
            self.assertGreaterEqual(value, 0.0)
            self.assertLessEqual(value, 1.0)
        self.assertEqual(outlook["model_version"], MODEL_VERSION)
        self.assertEqual(outlook["horizon_days"], 20)

    def test_bullish_factors_raise_up_probability(self) -> None:
        bullish = build_outlook(_quant(composite_score=85, roc_20_pct=8.0), price=100.0)
        bearish = build_outlook(
            _quant(composite_score=20, roc_20_pct=-8.0, mfi_14=85.0, quant_regime="downtrend"),
            price=100.0,
        )

        self.assertGreater(bullish["probabilities"]["up"], bearish["probabilities"]["up"])
        self.assertGreater(bullish["probabilities"]["up"], 0.5)

    def test_support_resistance_are_ordered_around_price(self) -> None:
        outlook = build_outlook(_quant(), price=100.0)

        self.assertLess(outlook["support"], 100.0)
        self.assertGreater(outlook["resistance"], 100.0)
        self.assertLess(outlook["support"], outlook["resistance"])
        self.assertTrue(outlook["trigger"])
        self.assertTrue(outlook["invalidation"])

    def test_bars_and_adx_drive_confidence(self) -> None:
        short = build_outlook(_quant(bars_analyzed=20), price=100.0)
        long = build_outlook(_quant(bars_analyzed=130), price=100.0)

        self.assertEqual(short["confidence"], "low")
        self.assertEqual(long["confidence"], "high")


class SummarizeOutlookTest(unittest.TestCase):
    def test_zh_summary_mentions_probabilities_and_levels(self) -> None:
        outlook = build_outlook(_quant(), price=100.0)
        text = summarize_outlook(outlook, "zh")

        self.assertIn("偏多", text)
        self.assertIn("%", text)
        self.assertIn("支撑", text)

    def test_en_summary_uses_english_labels(self) -> None:
        outlook = build_outlook(_quant(), price=100.0, language="en")
        text = summarize_outlook(outlook, "en")

        self.assertIn("Bullish", text)
        self.assertIn("Resistance", text)

    def test_invalid_input_returns_empty(self) -> None:
        self.assertEqual(summarize_outlook(None), "")
        self.assertEqual(summarize_outlook({"probabilities": {"up": None}}), "")


if __name__ == "__main__":
    unittest.main()
