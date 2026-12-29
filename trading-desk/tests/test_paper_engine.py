#!/usr/bin/env python3
"""Offline tests for the paper-trading engine. No network and no keys."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from paper_desk.auto import AutoTrader, MAJORS, analyze  # noqa: E402
from paper_desk.engine import MAX_LEVERAGE, MAX_POSITIONS, PaperEngine, PaperError  # noqa: E402
from paper_desk.market import HyperliquidMarket  # noqa: E402


class FakeMarket:
    def __init__(self) -> None:
        self.price = 100.0
        self.bid = 100.0
        self.ask = 100.0
        self.bid_size = 10_000.0
        self.ask_size = 10_000.0
        self.candle_data: list[dict] = []
        self.candles_by_coin: dict[str, list[dict]] = {}
        self.universe_rows: list[dict] = []
        self.listing_ages: dict[str, float] = {}
        self.listing_calls = 0
        self.positions_by_address: dict[str, tuple[list[dict], float]] = {}
        self.positions_error: Exception | None = None

    def set_price(self, price: float) -> None:
        self.price = float(price)
        self.bid = self.price
        self.ask = self.price

    def user_positions(self, address: str):
        if self.positions_error is not None:
            raise self.positions_error
        return self.positions_by_address.get(address.lower(), ([], 0.0))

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
        return list(self.candles_by_coin.get(coin, self.candle_data))

    def universe(self) -> list[dict]:
        return list(self.universe_rows)

    def listing_age_days(self, coin: str) -> float | None:
        self.listing_calls += 1
        return self.listing_ages.get(coin)


class PaperEngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.market = FakeMarket()
        # These engine-math tests exercise $1k+ notionals, so they pin the
        # large-capital fixture explicitly; the product default is $100
        # (see test_default_starting_equity_is_100 below).
        self.engine = PaperEngine(
            Path(self.temp.name) / "paper-state.json",
            self.market,
            starting_equity=10_000.0,
            clock=lambda: 1_700_000_000.0,
        )

    def test_starts_flat_with_paper_equity(self) -> None:
        state = self.engine.state()
        self.assertEqual(state["account"]["equity"], 10_000.0)
        self.assertEqual(state["positions"], [])
        self.assertEqual(state["fills"], [])

    def test_default_starting_equity_is_1000(self) -> None:
        # The product default (no explicit capital) is a $1000 paper account:
        # $3000 buying power at the 3x cap, and reset() returns to $1000.
        with tempfile.TemporaryDirectory() as temp:
            engine = PaperEngine(Path(temp) / "paper-state.json", FakeMarket())
            state = engine.state()
            self.assertEqual(state["account"]["starting_equity"], 1000.0)
            self.assertEqual(state["account"]["equity"], 1000.0)
            self.assertEqual(state["account"]["buying_power"], 3000.0)
            engine.reset()
            self.assertEqual(engine.state()["account"]["equity"], 1000.0)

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

    def test_rejects_eleventh_position(self) -> None:
        coins = ["BTC", "ETH", "SOL", "HYPE"] + [f"C{i}" for i in range(MAX_POSITIONS - 4)]
        for coin in coins:
            if coin not in {"BTC", "ETH", "SOL", "HYPE"}:
                self.engine.allow_coin(coin)
        for coin in coins:
            self.engine.place_order(coin, "buy", 100)
        extra = "EXTRA"
        self.engine.allow_coin(extra)
        with self.assertRaisesRegex(PaperError, f"at most {MAX_POSITIONS} positions"):
            self.engine.place_order(extra, "buy", 100)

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
            starting_equity=10_000.0,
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
            starting_equity=10_000.0,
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
        with self.assertRaisesRegex(PaperError, "sizing"):
            self.engine.set_auto(True, sizing="yolo")
        with self.assertRaisesRegex(PaperError, "max drawdown"):
            self.engine.set_auto(True, max_drawdown_pct=95)
        self.engine.set_auto(True, coin="ETH", strategy="breakout", interval="5m")
        self.assertTrue(self.engine.state()["auto"]["enabled"])
        self.assertEqual(self.engine.state()["auto"]["coin"], "ETH")

    def test_stale_auto_revision_is_rejected(self) -> None:
        first = self.engine.set_auto(True, coin="BTC", strategy="ema")
        self.assertEqual(first["revision"], 1)
        with self.assertRaisesRegex(PaperError, "changed elsewhere"):
            self.engine.set_auto(
                True, coin="ETH", strategy="auto", expected_revision=0
            )
        self.assertEqual(self.engine.auto_config()["coin"], "BTC")
        second = self.engine.set_auto(
            True, coin="ETH", strategy="auto", expected_revision=first["revision"]
        )
        self.assertEqual(second["revision"], 2)
        repeat = self.engine.set_auto(
            True, coin="ETH", strategy="auto", expected_revision=2
        )
        self.assertEqual(repeat["revision"], 2)

    def test_ema_analysis_finds_crossovers(self) -> None:
        self.assertIsNone(analyze([{"close": 100.0}] * 10))
        down_then_up = [100 - i * 0.3 for i in range(40)] + [92 + i * 1.0 for i in range(5)]
        up_then_down = [100 + i * 0.3 for i in range(40)] + [108 - i * 1.0 for i in range(5)]
        self.assertEqual(analyze([{"close": c} for c in down_then_up])["signal"], "long")
        self.assertEqual(analyze([{"close": c} for c in up_then_down])["signal"], "short")

    def test_auto_major_entry_deploys_50pct_buying_power(self) -> None:
        # Normal sizing targets ~50% of paper buying power, so $10k equity
        # * 3x = $30k BP -> $15k target. With the 75 bps major stop the 1%
        # risk backstop binds first: $10k * 1% / 75bps = $13,333 notional.
        self.market.candle_data = [{"close": 90.0 + i * 0.1} for i in range(60)]
        self.market.set_price(self.market.candle_data[-1]["close"])
        self.engine.set_auto(True, coin="BTC", interval="1m")
        import paper_desk.auto as auto_mod
        old_cross = auto_mod.FRESH_CROSS_ONLY
        auto_mod.FRESH_CROSS_ONLY = False
        try:
            result = AutoTrader(self.engine, self.market).step()
        finally:
            auto_mod.FRESH_CROSS_ONLY = old_cross
        self.assertIsNotNone(result["opened"])
        state = self.engine.state()
        position = state["positions"][0]
        self.assertEqual(position["side"], "long")
        self.assertAlmostEqual(position["notional"], 13_333.33, delta=1.0)
        # Risk backstop binds: $13,333 on $10k equity = 1.33x effective leverage.
        self.assertAlmostEqual(position["leverage"], 1.3333, delta=0.01)
        entry = next(fill for fill in state["fills"] if fill["kind"] == "open")
        self.assertEqual(entry["meta"]["stop_bps"], 75.0)
        self.assertEqual(entry["meta"]["take_bps"], 150.0)
        self.assertEqual(state["auto"]["last_signal"], "BTC long")

    def test_auto_major_on_100_account_deploys_50pct_buying_power(self) -> None:
        # Live $100 desk: 50% target is $150, but the 1% risk backstop at
        # a 75 bps stop caps majors at $100 * 1% / 75bps = $133.33.
        with tempfile.TemporaryDirectory() as temp:
            market = FakeMarket()
            market.candle_data = [{"close": 90.0 + i * 0.1} for i in range(60)]
            market.set_price(market.candle_data[-1]["close"])
            engine = PaperEngine(Path(temp) / "paper-state.json", market, starting_equity=100.0)
            self.assertEqual(engine.state()["account"]["equity"], 100.0)
            engine.set_auto(True, coin="BTC", interval="1m", sizing="normal")
            import paper_desk.auto as auto_mod
            old_cross = auto_mod.FRESH_CROSS_ONLY
            auto_mod.FRESH_CROSS_ONLY = False
            try:
                result = AutoTrader(engine, market).step()
            finally:
                auto_mod.FRESH_CROSS_ONLY = old_cross
            self.assertIsNotNone(result["opened"])
            position = engine.state()["positions"][0]
            self.assertAlmostEqual(position["notional"], 133.33, delta=1.0)
            self.assertAlmostEqual(position["leverage"], 1.3333, delta=0.01)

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

    def test_every_universe_includes_majors_dex_and_new(self) -> None:
        self.market.universe_rows = [
            {
                "name": "WIF",
                "mark": 2.0,
                "volume_24h": 5_000_000.0,
                "change_24h": 12.0,
                "max_leverage": 10,
                "sz_decimals": 2,
            },
            {
                "name": "FRESH",
                "mark": 3.0,
                "volume_24h": 400_000.0,
                "change_24h": 20.0,
                "max_leverage": 10,
                "sz_decimals": 2,
            },
        ]
        self.market.listing_ages = {"WIF": 100.0, "FRESH": 2.5}

        coins, modes, pending, warnings = AutoTrader(
            self.engine, self.market
        )._universe("EVERY")

        self.assertEqual(coins[:2], ["WIF", "FRESH"])
        self.assertIn("BTC", coins)
        self.assertIn("WIF", coins)
        self.assertEqual(modes["WIF"], "DEX")
        self.assertIn("FRESH", coins)
        self.assertEqual(modes["FRESH"], "NEW")
        self.assertEqual(pending, 0)
        self.assertEqual(warnings, [])

    def test_every_universe_opens_new_listing_with_new_rules(self) -> None:
        self.market.universe_rows = [
            {
                "name": "WIF",
                "mark": 2.0,
                "volume_24h": 5_000_000.0,
                "change_24h": 12.0,
                "max_leverage": 10,
                "sz_decimals": 2,
            },
            {
                "name": "FRESH",
                "mark": 3.0,
                "volume_24h": 400_000.0,
                "change_24h": 20.0,
                "max_leverage": 10,
                "sz_decimals": 2,
            },
        ]
        self.market.listing_ages = {"WIF": 100.0, "FRESH": 2.5}
        self.market.candles_by_coin = {
            "WIF": [{"close": 2.0 + index * 0.001} for index in range(60)],
            "FRESH": [{"close": 3.0 + index * 0.02} for index in range(60)],
        }
        self.market.set_price(self.market.candles_by_coin["FRESH"][-1]["close"])
        self.market.ask_size = 200_000.0
        self.market.bid_size = 200_000.0
        self.engine.set_auto(True, coin="EVERY", strategy="breakout")

        result = AutoTrader(self.engine, self.market).step()

        self.assertIsNotNone(result["opened"])
        state = self.engine.state()
        self.assertEqual(state["positions"][0]["coin"], "FRESH")
        self.assertEqual(state["positions"][0]["profile"], "new")
        self.assertEqual(
            state["auto"]["new_listings"]["coins"],
            [{"coin": "FRESH", "age_days": 2.5}],
        )
        entry = next(fill for fill in state["fills"] if fill["kind"] == "open")
        self.assertEqual(entry["meta"]["profile"], "new")
        self.assertEqual(entry["meta"]["stop_bps"], 100.0)

    def test_new_listing_universe_keeps_only_recent_perps(self) -> None:
        self.market.universe_rows = [
            {
                "name": "OLD",
                "mark": 50.0,
                "volume_24h": 8_000_000.0,
                "change_24h": 1.0,
                "max_leverage": 20,
                "sz_decimals": 2,
            },
            {
                "name": "FRESH",
                "mark": 3.0,
                "volume_24h": 400_000.0,
                "change_24h": 20.0,
                "max_leverage": 10,
                "sz_decimals": 2,
            },
            {
                "name": "DUST",
                "mark": 1.0,
                "volume_24h": 1_000.0,
                "change_24h": 5.0,
                "max_leverage": 10,
                "sz_decimals": 2,
            },
        ]
        self.market.listing_ages = {"OLD": 240.0, "FRESH": 2.5, "DUST": 1.0}
        self.market.candle_data = [{"close": 3.0 + i * 0.02} for i in range(60)]
        self.market.set_price(self.market.candle_data[-1]["close"])
        self.market.ask_size = 200_000.0
        self.market.bid_size = 200_000.0
        self.engine.set_auto(True, coin="NEW", strategy="breakout")

        trader = AutoTrader(self.engine, self.market)
        coins, pending = trader._new_listing_universe()
        self.assertEqual(coins, ["FRESH"])
        self.assertEqual(pending, 0)
        self.assertEqual(trader._last_candidates, [{"coin": "FRESH", "age_days": 2.5}])

        result = trader.step()
        self.assertIsNotNone(result["opened"])
        state = self.engine.state()
        self.assertEqual(state["positions"][0]["coin"], "FRESH")
        self.assertEqual(state["auto"]["coin"], "NEW")
        self.assertEqual(
            state["auto"]["new_listings"]["coins"],
            [{"coin": "FRESH", "age_days": 2.5}],
        )
        self.assertEqual(state["auto"]["new_listings"]["pending"], 0)
        entry = next(fill for fill in state["fills"] if fill["kind"] == "open")
        self.assertEqual(entry["meta"]["profile"], "new")
        self.assertEqual(entry["meta"]["stop_bps"], 100.0)

    def test_new_listing_mode_does_not_trade_a_stale_active_major(self) -> None:
        self.market.universe_rows = [
            {
                "name": "FRESH",
                "mark": 3.0,
                "volume_24h": 400_000.0,
                "change_24h": 20.0,
                "max_leverage": 10,
                "sz_decimals": 2,
            }
        ]
        self.market.listing_ages = {"FRESH": 3.0}
        self.market.candles_by_coin = {
            "BTC": [{"close": 100.0 + i * 1.0} for i in range(60)],
            "FRESH": [{"close": 3.0 + i * 0.001} for i in range(60)],
        }
        self.market.set_price(self.market.candles_by_coin["FRESH"][-1]["close"])
        self.market.ask_size = 200_000.0
        self.market.bid_size = 200_000.0
        self.engine.set_auto(True, coin="NEW")
        # Simulates a stale pointer left behind by a manual close.
        self.engine.update_auto(active_coin="BTC")
        import paper_desk.auto as auto_mod
        old_cross, old_htf = auto_mod.FRESH_CROSS_ONLY, auto_mod.HTF_TREND_FILTER
        auto_mod.FRESH_CROSS_ONLY = False
        auto_mod.HTF_TREND_FILTER = False
        try:
            result = AutoTrader(self.engine, self.market).step()
        finally:
            auto_mod.FRESH_CROSS_ONLY = old_cross
            auto_mod.HTF_TREND_FILTER = old_htf

        self.assertIsNotNone(result["opened"])
        state = self.engine.state()
        self.assertEqual(state["positions"][0]["coin"], "FRESH")
        self.assertEqual(state["auto"]["active_coin"], "FRESH")

    def test_new_listing_age_cache_survives_restart(self) -> None:
        self.market.universe_rows = [
            {
                "name": "FRESH",
                "mark": 3.0,
                "volume_24h": 400_000.0,
                "change_24h": 20.0,
                "max_leverage": 10,
                "sz_decimals": 2,
            }
        ]
        self.market.listing_ages = {"FRESH": 2.5}
        first = AutoTrader(self.engine, self.market)
        self.assertEqual(first._new_listing_universe()[0], ["FRESH"])
        calls = self.market.listing_calls
        self.assertEqual(calls, 1)

        restarted = AutoTrader(self.engine, self.market)
        self.assertEqual(restarted._new_listing_universe()[0], ["FRESH"])
        self.assertEqual(self.market.listing_calls, calls)

    def test_aggressive_sizing_uses_higher_risk_budget(self) -> None:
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
        self.engine.set_auto(True, coin="DEX", strategy="breakout", sizing="aggressive")
        self.assertEqual(self.engine.state()["auto"]["sizing"], "aggressive")

        result = AutoTrader(self.engine, self.market).step()
        self.assertIsNotNone(result["opened"])
        state = self.engine.state()
        position = state["positions"][0]
        # Aggressive targets 90% of buying power ($27k on the $10k fixture),
        # but the 3% risk backstop reins it in: $10k * 3% / 200bps (150 stop
        # + 50 gap buffer) = $15k risk cap, which binds below the depth cap.
        self.assertAlmostEqual(position["notional"], 15_000.0, delta=1.0)
        self.assertLessEqual(position["notional"], 15_000.0 + 1.0)
        # $15k notional on $10k equity = 1.5x effective leverage.
        self.assertAlmostEqual(position["leverage"], 1.5, delta=0.01)
        self.assertEqual(state["auto"]["last_action"]["sizing"], "aggressive")
        entry = next(fill for fill in state["fills"] if fill["kind"] == "open")
        self.assertEqual(entry["meta"]["stop_bps"], 150.0)
        self.assertEqual(entry["meta"]["take_bps"], 300.0)

    def test_kill_switch_pauses_auto_cancels_orders_and_flattens(self) -> None:
        self.engine.place_order("BTC", "buy", 500)
        self.engine.place_order("ETH", "sell", 500)
        self.engine.place_limit_order("SOL", "buy", 200, 80)
        self.engine.set_auto(True, coin="DEX", sizing="aggressive")

        result = self.engine.kill_switch()

        self.assertFalse(result["auto"]["enabled"])
        self.assertEqual(len(result["closed"]), 2)
        self.assertEqual(len(result["cancelled_orders"]), 1)
        self.assertEqual(result["errors"], [])
        state = self.engine.state()
        self.assertEqual(state["positions"], [])
        self.assertEqual(state["orders"], [])
        self.assertFalse(state["auto"]["enabled"])
        self.assertIsNone(state["auto"]["active_coin"])
        self.assertEqual(state["auto"]["last_signal"], "kill switch")
        self.assertEqual(state["fills"][0]["kind"], "kill_switch")
        self.assertEqual(len(state["fills"]), 4)

    def test_protective_close_takes_partial_book_and_keeps_remainder(self) -> None:
        self.engine.place_order("BTC", "buy", 1_000, stop_loss=95)
        self.market.bid_size = 4
        self.market.set_book(89, 90)

        closed = self.engine.check_triggers()

        self.assertEqual(len(closed), 1)
        self.assertAlmostEqual(closed[0]["fill"]["size"], 4.0)
        self.assertEqual(closed[0]["fill"]["kind"], "stop_loss")
        state = self.engine.state()
        self.assertEqual(len(state["positions"]), 1)
        self.assertAlmostEqual(state["positions"][0]["size"], 6.0)
        self.assertEqual(self.engine.last_trigger_errors, [])

    def test_failed_protective_close_does_not_raise(self) -> None:
        self.engine.place_order("BTC", "buy", 1_000, stop_loss=95)
        self.market.bid_size = 0
        self.market.set_book(89, 90)

        closed = self.engine.check_triggers()

        self.assertEqual(closed, [])
        self.assertEqual(len(self.engine.last_trigger_errors), 1)
        self.assertIn("liquidity", self.engine.last_trigger_errors[0]["error"])
        self.assertEqual(len(self.engine.state()["positions"]), 1)

    def test_drawdown_guard_pauses_and_flattens(self) -> None:
        self.engine.set_auto(True, coin="BTC", max_drawdown_pct=10)
        self.engine.place_order("BTC", "buy", 30_000)
        self.assertIsNone(self.engine.note_auto_equity(self.engine.account()["equity"]))

        self.market.set_price(88)
        result = self.engine.note_auto_equity(self.engine.account()["equity"])

        self.assertIsNotNone(result)
        self.assertEqual(len(result["closed"]), 1)
        state = self.engine.state()
        self.assertFalse(state["auto"]["enabled"])
        self.assertIn("drawdown", state["auto"]["paused_reason"])
        self.assertGreater(state["auto"]["paused_drawdown_pct"], 10.0)
        self.assertEqual(state["positions"], [])
        self.assertEqual(state["fills"][0]["kind"], "drawdown_pause")

        self.engine.set_auto(True, coin="BTC")
        armed = self.engine.state()["auto"]
        self.assertIsNone(armed["paused_reason"])
        self.assertIsNone(armed["equity_peak"])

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


class FeedHealthTests(unittest.TestCase):
    """The public read client must report staleness instead of failing silently."""

    def test_starts_stalled_before_any_read(self) -> None:
        health = HyperliquidMarket().feed_health()
        self.assertFalse(health["ok"])
        self.assertTrue(health["stalled"])
        self.assertIsNone(health["last_success_at"])
        self.assertEqual(health["reads"], 0)

    def test_success_clears_the_error_and_ages_from_the_read(self) -> None:
        market = HyperliquidMarket()
        market._record(error="boom")
        self.assertEqual(market.feed_health()["last_error"], "boom")
        market._record(ok=True)
        health = market.feed_health()
        self.assertTrue(health["ok"])
        self.assertFalse(health["stalled"])
        self.assertIsNone(health["last_error"])
        self.assertLess(health["age_seconds"], 5.0)
        self.assertEqual(health["reads"], 1)

    def test_dns_failure_detection_ignores_other_errors(self) -> None:
        import socket

        self.assertTrue(
            HyperliquidMarket._is_dns_error(
                socket.gaierror(-2, "Name or service not known")
            )
        )
        self.assertFalse(HyperliquidMarket._is_dns_error(TimeoutError("timed out")))
