#!/usr/bin/env python3
"""Offline tests for the scouting agent. No network, paper only."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from paper_desk.engine import PaperEngine
from paper_desk.scout_agent import scan_once, load_status
from test_paper_engine import FakeMarket


class ScoutAgentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.market = FakeMarket()
        self.engine = PaperEngine(Path(self.temp.name) / "paper-state.json", self.market, starting_equity=10_000.0)
        self.status_path = Path(self.temp.name) / "scout-agent.json"

    def test_ranks_movers_and_excludes_held_coin(self):
        self.market.universe_rows = [
            {"name": "MOVER", "mark": 1.0, "volume_24h": 1_000_000.0, "change_24h": 22.0, "max_leverage": 10, "sz_decimals": 2},
            {"name": "HELD", "mark": 2.0, "volume_24h": 2_000_000.0, "change_24h": 30.0, "max_leverage": 10, "sz_decimals": 2},
            {"name": "FLAT", "mark": 3.0, "volume_24h": 500_000.0, "change_24h": 0.2, "max_leverage": 10, "sz_decimals": 2},
        ]
        self.engine.allow_coin("HELD")
        self.engine.place_order("HELD", "buy", 100.0)
        status = scan_once(self.engine, self.market, status_path=self.status_path)
        coins = [f["coin"] for f in status["findings"]]
        self.assertIn("MOVER", coins)
        self.assertNotIn("HELD", coins)
        self.assertEqual(status["held"], ["HELD"])

    def test_no_trade_side_effects(self):
        self.market.universe_rows = [
            {"name": "RUNNER", "mark": 5.0, "volume_24h": 900_000.0, "change_24h": 18.0, "max_leverage": 10, "sz_decimals": 2},
        ]
        before = self.engine.state()
        scan_once(self.engine, self.market, status_path=self.status_path)
        after = self.engine.state()
        self.assertEqual(after["positions"], before["positions"])
        self.assertEqual(after["fills"], before["fills"])
        self.assertEqual(after["auto"]["enabled"], before["auto"]["enabled"])

    def test_fresh_cross_enriched_on_top_mover(self):
        self.market.universe_rows = [
            {"name": "XMR", "mark": 100.0, "volume_24h": 3_000_000.0, "change_24h": 12.0, "max_leverage": 10, "sz_decimals": 2},
        ]
        # 1m steady uptrend, 5m ends on an EMA cross (same shape as flip-guard test)
        uptrend = [{"close": 100.0 + index * 0.2} for index in range(200)]
        cross_tail = uptrend + [{"close": 139.8 - float(k) * 2.0} for k in range(1, 5)]
        self.market.candle_data = uptrend
        original = self.market.candles

        def candles(coin, interval, hours=24):
            return list(cross_tail) if interval == "5m" else original(coin, interval, hours)

        self.market.candles = candles  # type: ignore[method-assign]
        status = scan_once(self.engine, self.market, status_path=self.status_path)
        self.assertTrue(status["findings"])
        finding = status["findings"][0]
        self.assertEqual(finding["coin"], "XMR")
        self.assertEqual(finding.get("fresh_cross", {}).get("interval"), "5m")

    def test_error_resilience_records_status(self):
        class BadMarket(FakeMarket):
            def universe(self):
                raise RuntimeError("boom")

        status = scan_once(self.engine, BadMarket(), status_path=self.status_path)
        self.assertIn("boom", status["last_error"])
        self.assertTrue(status["checked_at"])
        # Status file is still readable.
        loaded = load_status(self.status_path)
        self.assertIn("boom", loaded["last_error"])


if __name__ == "__main__":
    unittest.main()
