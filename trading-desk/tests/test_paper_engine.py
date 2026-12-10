#!/usr/bin/env python3
"""Offline tests for the paper-trading engine. No network and no keys."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from paper_desk.engine import MAX_LEVERAGE, PaperEngine, PaperError  # noqa: E402


class FakeMarket:
    def __init__(self) -> None:
        self.price = 100.0
        self.bid_size = 10_000.0
        self.ask_size = 10_000.0

    def set_price(self, price: float) -> None:
        self.price = float(price)

    def snapshot(self, coins: list[str]) -> dict[str, dict]:
        return {
            coin: {
                "coin": coin,
                "mid": self.price,
                "mark": self.price,
                "oracle": self.price,
                "change_24h": 0.0,
                "funding_hourly": 0.0,
                "funding_annualized": 0.0,
                "open_interest": 0.0,
                "open_interest_usd": 0.0,
                "volume_24h": 0.0,
                "spread_bps": 0.0,
                "sz_decimals": 2,
                "max_leverage": 40,
            }
            for coin in coins
        }

    def book(self, coin: str) -> dict:
        return {
            "coin": coin,
            "bids": [(self.price, self.bid_size)],
            "asks": [(self.price, self.ask_size)],
        }


class PaperEngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.market = FakeMarket()
        self.engine = PaperEngine(
            Path(self.temp.name) / "paper-state.json",
            self.market,
            clock=lambda: 1_700_000_000.0,
        )

    def test_starts_flat_with_paper_equity(self) -> None:
        state = self.engine.state()
        self.assertEqual(state["account"]["equity"], 10_000.0)
        self.assertEqual(state["positions"], [])
        self.assertEqual(state["fills"], [])

    def test_market_buy_fills_and_marks(self) -> None:
        result = self.engine.place_order("BTC", "buy", 1_000)
        self.assertAlmostEqual(result["position"]["size"], 10.0)
        self.assertAlmostEqual(result["account"]["equity"], 9_999.55)

        self.market.set_price(110)
        state = self.engine.state()
        self.assertAlmostEqual(state["positions"][0]["unrealized_pnl"], 100.0)
        self.assertAlmostEqual(state["account"]["equity"], 10_099.55)

    def test_close_realizes_pnl_and_charges_fee(self) -> None:
        self.engine.place_order("BTC", "buy", 1_000)
        self.market.set_price(110)
        result = self.engine.close_position("BTC")
        self.assertEqual(result["fill"]["kind"], "manual")
        self.assertAlmostEqual(result["fill"]["realized_pnl"], 100.0)
        self.assertAlmostEqual(result["account"]["cash"], 10_099.055)
        self.assertEqual(result["account"]["positions_open"], 0)

    def test_short_profits_when_price_falls(self) -> None:
        self.engine.place_order("BTC", "sell", 1_000)
        self.market.set_price(90)
        state = self.engine.state()
        self.assertAlmostEqual(state["positions"][0]["unrealized_pnl"], 100.0)
        result = self.engine.close_position("BTC")
        self.assertAlmostEqual(result["fill"]["realized_pnl"], 100.0)

    def test_stop_loss_closes_long(self) -> None:
        self.engine.place_order("BTC", "buy", 1_000, stop_loss=95)
        self.market.set_price(94)
        closed = self.engine.check_triggers()
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["fill"]["kind"], "stop_loss")
        self.assertAlmostEqual(closed[0]["fill"]["realized_pnl"], -60.0)
        self.assertEqual(self.engine.state()["positions"], [])

    def test_take_profit_closes_long(self) -> None:
        self.engine.place_order("BTC", "buy", 1_000, take_profit=110)
        self.market.set_price(111)
        closed = self.engine.check_triggers()
        self.assertEqual(closed[0]["fill"]["kind"], "take_profit")
        self.assertAlmostEqual(closed[0]["fill"]["realized_pnl"], 110.0)

    def test_stop_loss_closes_short(self) -> None:
        self.engine.place_order("BTC", "sell", 1_000, stop_loss=105)
        self.market.set_price(106)
        closed = self.engine.check_triggers()
        self.assertEqual(closed[0]["fill"]["kind"], "stop_loss")
        self.assertAlmostEqual(closed[0]["fill"]["realized_pnl"], -60.0)

    def test_rejects_order_above_paper_leverage(self) -> None:
        with self.assertRaisesRegex(PaperError, "paper limit"):
            self.engine.place_order("BTC", "buy", 30_001)

    def test_rejects_fourth_position(self) -> None:
        for coin in ("BTC", "ETH", "SOL"):
            self.engine.place_order(coin, "buy", 100)
        with self.assertRaisesRegex(PaperError, "at most 3 positions"):
            self.engine.place_order("HYPE", "buy", 100)

    def test_rejects_stop_on_wrong_side(self) -> None:
        with self.assertRaisesRegex(PaperError, "stop loss must sit below"):
            self.engine.place_order("BTC", "buy", 1_000, stop_loss=105)

    def test_rejects_order_larger_than_visible_book(self) -> None:
        self.market.ask_size = 5
        with self.assertRaisesRegex(PaperError, "visible book covers only"):
            self.engine.place_order("BTC", "buy", 1_000)

    def test_rejects_bad_inputs(self) -> None:
        with self.assertRaisesRegex(PaperError, "minimum paper order"):
            self.engine.place_order("BTC", "buy", 5)
        with self.assertRaisesRegex(PaperError, "leverage"):
            self.engine.place_order("BTC", "buy", 100, leverage=MAX_LEVERAGE + 1)
        with self.assertRaisesRegex(PaperError, "allowed markets"):
            self.engine.place_order("DOGE", "buy", 100)
        with self.assertRaisesRegex(PaperError, "side"):
            self.engine.place_order("BTC", "hold", 100)

    def test_state_persists_between_instances(self) -> None:
        self.engine.place_order("BTC", "buy", 1_000)
        reloaded = PaperEngine(
            Path(self.temp.name) / "paper-state.json",
            self.market,
            clock=lambda: 1_700_000_100.0,
        )
        state = reloaded.state()
        self.assertEqual(len(state["positions"]), 1)
        self.assertAlmostEqual(state["positions"][0]["size"], 10.0)

    def test_reset_returns_to_paper_equity(self) -> None:
        self.engine.place_order("BTC", "buy", 1_000)
        self.engine.reset()
        state = self.engine.state()
        self.assertEqual(state["account"]["equity"], 10_000.0)
        self.assertEqual(state["positions"], [])
        self.assertEqual(state["fills"], [])


if __name__ == "__main__":
    unittest.main()
