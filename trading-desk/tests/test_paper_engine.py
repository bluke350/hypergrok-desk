#!/usr/bin/env python3
"""Offline tests for the paper-trading engine. No network and no keys."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from paper_desk.auto import AutoTrader, analyze  # noqa: E402
from paper_desk.engine import MAX_LEVERAGE, PaperEngine, PaperError  # noqa: E402


class FakeMarket:
    def __init__(self) -> None:
        self.price = 100.0
        self.bid = 100.0
        self.ask = 100.0
        self.bid_size = 10_000.0
        self.ask_size = 10_000.0
        self.candle_data: list[dict] = []
        self.universe_rows: list[dict] = []

    def set_price(self, price: float) -> None:
        self.price = float(price)
        self.bid = self.price
        self.ask = self.price

    def set_book(self, bid: float, ask: float) -> None:
        self.bid = float(bid)
        self.ask = float(ask)
        self.price = (self.bid + self.ask) / 2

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
            "bids": [(self.bid, self.bid_size)],
            "asks": [(self.ask, self.ask_size)],
        }

    def candles(self, coin: str, interval: str, hours: int = 24) -> list[dict]:
        return list(self.candle_data)

    def universe(self) -> list[dict]:
        return list(self.universe_rows)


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
        self.assertEqual(state["orders"], [])

    def test_limit_buy_rests_then_fills_when_ask_crosses(self) -> None:
        result = self.engine.place_limit_order("BTC", "buy", 1_000, 95)
        self.assertIsNone(result["fill"])
        self.assertEqual(result["order"]["status"], "working")
        state = self.engine.state()
        self.assertEqual(len(state["orders"]), 1)
        self.assertAlmostEqual(state["account"]["reserved_notional"], 1_000.0)
        self.assertAlmostEqual(state["account"]["buying_power"], 29_000.0)

        self.market.set_book(94, 94.5)
        fills = self.engine.check_pending_orders()
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0]["order"]["status"], "filled")
        self.assertAlmostEqual(fills[0]["fill"]["price"], 94.5)
        self.assertAlmostEqual(fills[0]["position"]["entry"], 94.5)
        self.assertEqual(self.engine.state()["orders"], [])

    def test_limit_sell_rests_then_fills_when_bid_crosses(self) -> None:
        result = self.engine.place_limit_order("BTC", "sell", 1_000, 105)
        self.assertIsNone(result["fill"])
        self.market.set_book(106, 106.5)
        fills = self.engine.check_pending_orders()
        self.assertEqual(len(fills), 1)
        self.assertAlmostEqual(fills[0]["fill"]["price"], 106.0)
        self.assertEqual(fills[0]["position"]["side"], "short")

    def test_marketable_limit_fills_immediately(self) -> None:
        result = self.engine.place_limit_order("BTC", "buy", 1_000, 105)
        self.assertIsNotNone(result["fill"])
        self.assertEqual(result["order"]["status"], "filled")
        self.assertAlmostEqual(result["fill"]["price"], 100.0)
        self.assertEqual(self.engine.state()["orders"], [])

    def test_cancel_limit_releases_reserved_power(self) -> None:
        result = self.engine.place_limit_order("BTC", "buy", 1_000, 95)
        cancelled = self.engine.cancel_order(result["order"]["id"])
        self.assertEqual(cancelled["order"]["status"], "cancelled")
        state = self.engine.state()
        self.assertEqual(state["orders"], [])
        self.assertAlmostEqual(state["account"]["reserved_notional"], 0.0)
        self.assertAlmostEqual(state["account"]["buying_power"], 30_000.0)

    def test_pending_limit_reserves_capacity(self) -> None:
        self.engine.place_limit_order("BTC", "buy", 1_000, 95)
        with self.assertRaisesRegex(PaperError, "paper limit"):
            self.engine.place_order("BTC", "buy", 29_500)

    def test_limit_order_persists_between_instances(self) -> None:
        self.engine.place_limit_order("BTC", "buy", 1_000, 95)
        reloaded = PaperEngine(
            Path(self.temp.name) / "paper-state.json",
            self.market,
            clock=lambda: 1_700_000_100.0,
        )
        orders = reloaded.state()["orders"]
        self.assertEqual(len(orders), 1)
        self.assertAlmostEqual(orders[0]["limit_price"], 95.0)

    def test_limit_stop_must_be_on_correct_side_of_limit(self) -> None:
        with self.assertRaisesRegex(PaperError, "below the limit price"):
            self.engine.place_limit_order("BTC", "buy", 1_000, 95, stop_loss=96)

    def test_auto_is_disabled_by_default_and_validates_config(self) -> None:
        state = self.engine.state()
        self.assertFalse(state["auto"]["enabled"])
        self.assertEqual(state["auto"]["leverage"], MAX_LEVERAGE)
        with self.assertRaisesRegex(PaperError, "allowed markets"):
            self.engine.set_auto(True, coin="DOGE")
        with self.assertRaisesRegex(PaperError, "interval"):
            self.engine.set_auto(True, interval="3m")
        with self.assertRaisesRegex(PaperError, "strategy"):
            self.engine.set_auto(True, strategy="scalp")
        self.engine.set_auto(True, coin="ETH", strategy="breakout", interval="5m")
        self.assertTrue(self.engine.state()["auto"]["enabled"])
        self.assertEqual(self.engine.state()["auto"]["coin"], "ETH")

    def test_ema_analysis_finds_crossovers(self) -> None:
        self.assertIsNone(analyze([{"close": 100.0}] * 10))
        down_then_up = [100 - i * 0.3 for i in range(40)] + [92 + i * 1.0 for i in range(5)]
        up_then_down = [100 + i * 0.3 for i in range(40)] + [108 - i * 1.0 for i in range(5)]
        self.assertEqual(analyze([{"close": c} for c in down_then_up])["signal"], "long")
        self.assertEqual(analyze([{"close": c} for c in up_then_down])["signal"], "short")

    def test_auto_step_enters_with_full_paper_buying_power(self) -> None:
        self.market.candle_data = [{"close": 90.0 + i * 0.1} for i in range(60)]
        self.market.set_price(self.market.candle_data[-1]["close"])
        self.engine.set_auto(True, coin="BTC", interval="1m")
        result = AutoTrader(self.engine, self.market).step()
        self.assertIsNotNone(result["opened"])
        state = self.engine.state()
        position = state["positions"][0]
        self.assertEqual(position["side"], "long")
        self.assertEqual(position["leverage"], MAX_LEVERAGE)
        self.assertAlmostEqual(position["notional"], 30_000.0, delta=1.0)
        self.assertEqual(state["auto"]["last_action"]["side"], "long")
        self.assertEqual(state["auto"]["last_signal"], "BTC long")

    def test_auto_dex_universe_trades_an_alt_perp(self) -> None:
        self.market.universe_rows = [
            {
                "name": "WIF",
                "mark": 2.0,
                "volume_24h": 5_000_000.0,
                "change_24h": 12.0,
                "max_leverage": 10,
                "sz_decimals": 2,
            }
        ]
        self.market.candle_data = [{"close": 2.0 + i * 0.01} for i in range(60)]
        self.market.set_price(self.market.candle_data[-1]["close"])
        self.market.ask_size = 20_000.0
        self.market.bid_size = 20_000.0
        self.engine.set_auto(True, coin="DEX", strategy="breakout")
        result = AutoTrader(self.engine, self.market).step()
        self.assertIsNotNone(result["opened"])
        state = self.engine.state()
        self.assertEqual(state["positions"][0]["coin"], "WIF")
        self.assertLessEqual(state["positions"][0]["notional"], 10_000.0)
        self.assertEqual(state["auto"]["active_coin"], "WIF")
        self.assertEqual(state["auto"]["last_action"]["strategy"], "breakout")

    def test_daily_pnl_and_csv(self) -> None:
        self.engine.place_order("BTC", "buy", 1_000)
        self.market.set_price(110)
        self.engine.close_position("BTC")
        rows = self.engine.daily_pnl()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["date"], "2023-11-14")
        self.assertEqual(rows[0]["fills"], 2)
        self.assertAlmostEqual(rows[0]["realized_pnl"], 100.0)
        self.assertAlmostEqual(rows[0]["fees"], 0.945)
        self.assertAlmostEqual(rows[0]["net_pnl"], 99.055)
        csv_text = self.engine.daily_pnl_csv()
        self.assertIn("date,fills,volume_usd", csv_text)
        self.assertIn("2023-11-14", csv_text)


if __name__ == "__main__":
    unittest.main()
