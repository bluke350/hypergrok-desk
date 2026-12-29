#!/usr/bin/env python3
"""Offline tests for the auto-desk signal and breakout helpers."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from paper_desk.auto import analyze, analyze_breakout  # noqa: E402


class AutoSignalTests(unittest.TestCase):
    def test_breakout_requires_enough_history(self) -> None:
        self.assertIsNone(analyze_breakout([{"close": 100.0}] * 10))

    def test_breakout_long_and_short(self) -> None:
        base = [{"close": 100.0 + (i % 3) * 0.1} for i in range(30)]
        up = base + [{"close": 103.0}]
        down = base + [{"close": 97.0}]
        self.assertEqual(analyze_breakout(up)["signal"], "long")
        self.assertEqual(analyze_breakout(down)["signal"], "short")

    def test_ema_trend_and_strength(self) -> None:
        candles = [{"close": 90.0 + i * 0.1} for i in range(60)]
        result = analyze(candles)
        self.assertEqual(result["trend"], "long")
        self.assertGreater(result["strength"], 0)
        # A steady trend has persisted for many consecutive EMA-side bars.
        self.assertGreaterEqual(result["trend_age"], 20)
        self.assertGreaterEqual(analyze_breakout(candles)["trend_age"], 1)


if __name__ == "__main__":
    unittest.main()
