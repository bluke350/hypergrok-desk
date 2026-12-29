#!/usr/bin/env python3
"""Offline tests for forward review, the strategy agent and the OOS watch."""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from paper_desk import oos_watch, review  # noqa: E402
from paper_desk.auto import AutoTrader  # noqa: E402
from paper_desk.engine import PaperEngine, ResetConflict  # noqa: E402
from paper_desk.server import (  # noqa: E402
    Handler,
    auto_rejection_record,
    health_payload,
    reset_rejection_record,
)
from paper_desk.strategy_agent import choose_strategy  # noqa: E402
from test_paper_engine import FakeMarket  # noqa: E402


class ReviewTests(unittest.TestCase):
    def test_tagged_round_trip_uses_both_fees(self) -> None:
        fills = [
            {
                "coin": "XTEN",
                "side": "buy",
                "size": 10.0,
                "price": 100.0,
                "fee": 0.45,
                "ts": "2026-12-10T16:00:00Z",
                "kind": "open",
                "meta": {"profile": "new"},
            },
            {
                "coin": "XTEN",
                "side": "sell",
                "size": 10.0,
                "price": 110.0,
                "fee": 0.495,
                "ts": "2026-12-10T16:15:00Z",
                "kind": "take_profit",
                "realized_pnl": 100.0,
            },
        ]
        trades = review.closed_trades(fills)
        self.assertEqual(len(trades), 1)
        self.assertAlmostEqual(trades[0]["net"], 100.0 - 0.45 - 0.495)
        self.assertEqual(trades[0]["profile"], "new")

        snapshot = review.snapshot(fills, equity=10_000.0)
        self.assertEqual(snapshot["summary"]["trades"], 1)
        self.assertEqual(snapshot["verdict"], "insufficient_sample")
        self.assertAlmostEqual(
            snapshot["delta"], snapshot["summary"]["net"] - snapshot["expected"]
        )

    def test_untagged_round_trip_is_not_counted(self) -> None:
        fills = [
            {
                "coin": "XTEN",
                "side": "buy",
                "size": 1.0,
                "price": 100.0,
                "fee": 0.045,
                "ts": "2026-12-10T16:00:00Z",
                "kind": "open",
                "meta": {"profile": "dex"},
            },
            {
                "coin": "XTEN",
                "side": "sell",
                "size": 1.0,
                "price": 101.0,
                "fee": 0.045,
                "ts": "2026-12-10T16:15:00Z",
                "kind": "manual",
                "realized_pnl": 1.0,
            },
        ]
        snapshot = review.snapshot(fills)
        self.assertEqual(snapshot["summary"]["trades"], 0)
        self.assertEqual(snapshot["verdict"], "insufficient_sample")


class StrategyAgentTests(unittest.TestCase):
    def _score(self, candles, strategy, **_kwargs):
        value = 80.0 if strategy == "breakout" else 10.0
        return {"score_bps": value, "raw_bps": value, "bars": 100, "flips": 2, "fee_bps": 18}

    def test_keeps_current_without_a_clear_edge(self) -> None:
        candles = [{"close": 100.0 + index} for index in range(150)]
        with patch("paper_desk.strategy_agent.score_strategy", side_effect=self._score):
            result = choose_strategy({"BTC": candles}, current="breakout")
        self.assertEqual(result["strategy"], "breakout")
        self.assertFalse(result["changed"])

    def test_switches_when_pick_wins_by_the_hysteresis(self) -> None:
        candles = [{"close": 100.0 + index} for index in range(150)]
        with patch("paper_desk.strategy_agent.score_strategy", side_effect=self._score):
            result = choose_strategy({"BTC": candles}, current="ema")
        self.assertEqual(result["strategy"], "breakout")
        self.assertTrue(result["changed"])

    def test_stands_aside_when_both_scores_are_negative(self) -> None:
        def negative(_candles, strategy, **_kwargs):
            value = -80.0 if strategy == "ema" else -40.0
            return {"score_bps": value, "raw_bps": value, "bars": 100, "flips": 2, "fee_bps": 18}

        candles = [{"close": 100.0 + index} for index in range(150)]
        with patch("paper_desk.strategy_agent.score_strategy", side_effect=negative):
            result = choose_strategy({"BTC": candles}, current="ema")
        self.assertEqual(result["strategy"], "flat")
        self.assertTrue(result["changed"])
        self.assertIn("standing aside", result["reason"])

    def test_leaving_flat_needs_the_minimum_edge(self) -> None:
        def marginal(_candles, strategy, **_kwargs):
            value = 5.0 if strategy == "ema" else 10.0
            return {"score_bps": value, "raw_bps": value, "bars": 100, "flips": 2, "fee_bps": 18}

        candles = [{"close": 100.0 + index} for index in range(150)]
        with patch("paper_desk.strategy_agent.score_strategy", side_effect=marginal):
            result = choose_strategy({"BTC": candles}, current="flat")
        self.assertEqual(result["strategy"], "flat")
        self.assertFalse(result["changed"])

        with patch("paper_desk.strategy_agent.score_strategy", side_effect=self._score):
            result = choose_strategy({"BTC": candles}, current="flat")
        self.assertEqual(result["strategy"], "breakout")
        self.assertTrue(result["changed"])


class OOSWatchTests(unittest.TestCase):
    def test_due_coins_are_newer_than_reference_and_old_enough(self) -> None:
        ages = {"XTEN": 44.6, "FRESH": 15.2, "MID": 30.0, "TODAY": 3.0}
        self.assertEqual(
            oos_watch.due_coins(ages), [("FRESH", 15.2), ("MID", 30.0)]
        )
        self.assertEqual(oos_watch.due_coins({"FRESH": 15.2}), [])

    def test_status_round_trip_and_completion_flag(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "oos-watch.json"
            status = oos_watch.load_status(path)
            self.assertEqual(status["runs"], {})
            status["runs"]["FRESH"] = {"windows": {"early": {"15m": {"ok": True}}}}
            oos_watch.save_status(status, path)
            loaded = oos_watch.load_status(path)
            self.assertTrue(oos_watch._run_completed(loaded["runs"]["FRESH"], "early", "15m"))
            self.assertFalse(oos_watch._run_completed(loaded["runs"]["FRESH"], "early", "1h"))


class AutoStrategyTests(unittest.TestCase):
    def test_agent_mode_is_valid_and_pick_persists(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            engine = PaperEngine(Path(temp) / "paper-state.json", None)
            auto = engine.set_auto(True, strategy="auto")
            self.assertEqual(auto["strategy"], "auto")
            engine.update_auto(
                strategy_pick="breakout",
                strategy_reason="test",
                strategy_scores={"ema": 1.0, "breakout": 30.0},
                strategy_reviewed_at="2026-12-10T18:00:00Z",
            )
            config = engine.auto_config()
            self.assertEqual(config["strategy_pick"], "breakout")
            self.assertEqual(config["strategy_scores"]["breakout"], 30.0)

            engine.set_auto(True, interval="5m")
            self.assertIsNone(engine.auto_config()["strategy_pick"])

    def test_auto_step_records_an_agent_pick(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            market = FakeMarket()
            market.candle_data = [{"close": 100.0 + index * 0.2} for index in range(200)]
            market.set_price(market.candle_data[-1]["close"])
            market.ask_size = 100_000.0
            market.bid_size = 100_000.0
            engine = PaperEngine(Path(temp) / "paper-state.json", market)
            engine.set_auto(True, coin="BTC", strategy="auto", interval="1m")
            import paper_desk.auto as auto_mod
            old_cross = auto_mod.FRESH_CROSS_ONLY
            auto_mod.FRESH_CROSS_ONLY = False
            try:
                result = AutoTrader(engine, market).step()
            finally:
                auto_mod.FRESH_CROSS_ONLY = old_cross
            self.assertIsNotNone(result["opened"])
            config = engine.auto_config()
            self.assertEqual(config["strategy"], "auto")
            self.assertIn(config["strategy_pick"], {"ema", "breakout"})
            self.assertTrue(config["strategy_reviewed_at"])
            self.assertEqual(config["last_action"]["strategy"], config["strategy_pick"])

    def test_flat_agent_pick_blocks_new_entries(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            market = FakeMarket()
            market.candle_data = [{"close": 100.0 + index * 0.2} for index in range(200)]
            market.set_price(market.candle_data[-1]["close"])
            market.ask_size = 100_000.0
            market.bid_size = 100_000.0
            engine = PaperEngine(Path(temp) / "paper-state.json", market)
            engine.set_auto(True, coin="BTC", strategy="auto", interval="1m")
            reviewed = (
                dt.datetime.now(dt.timezone.utc)
                .isoformat(timespec="seconds")
                .replace("+00:00", "Z")
            )
            engine.update_auto(strategy_pick="flat", strategy_reviewed_at=reviewed)
            result = AutoTrader(engine, market).step()
            self.assertIsNone(result["opened"])
            config = engine.auto_config()
            self.assertEqual(config["strategy_pick"], "flat")
            self.assertEqual(config["last_signal"], "stand aside · no edge")


class FlipGuardTests(unittest.TestCase):
    """DEX/MAJOR flips follow the signal cross; COPY positions never auto-flip."""

    def _setup(self, temp, *, candles, age_minutes=0, profile="dex"):
        market = FakeMarket()
        path = Path(temp) / "paper-state.json"
        engine = PaperEngine(path, market, starting_equity=10_000.0)
        engine.set_auto(True, coin="BTC", strategy="ema", interval="1m")
        engine.place_order(
            "BTC", "buy", 1_000,
            stop_loss=50.0, take_profit=200.0,
            meta={"profile": profile, "strategy": "ema"},
        )
        engine.update_auto(active_coin="BTC")
        if age_minutes:
            data = json.loads(path.read_text(encoding="utf-8"))
            opened = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=age_minutes)
            data["positions"]["BTC"]["opened_at"] = opened.isoformat(timespec="seconds").replace("+00:00", "Z")
            if profile == "copy":
                data["positions"]["BTC"]["profile"] = "copy"
            path.write_text(json.dumps(data), encoding="utf-8")
            engine = PaperEngine(path, market, starting_equity=10_000.0)
        market.candle_data = candles
        market.set_price(candles[-1]["close"])
        return engine, market

    def _uptrend(self, tail):
        base = [{"close": 100.0 + index * 0.2} for index in range(200)]
        return base + [{"close": value} for value in tail]

    def test_position_mode_copy_wins_even_on_majors(self) -> None:
        self.assertEqual(AutoTrader._position_mode("ETH", {"profile": "copy"}, {}), "COPY")
        self.assertEqual(AutoTrader._position_mode("ETH", {"profile": "dex"}, {}), "MAJOR")

    def test_no_flip_without_opposite_signal(self) -> None:
        # Small pullback: trend weakens but fast/slow EMA have not crossed.
        with tempfile.TemporaryDirectory() as temp:
            engine, market = self._setup(temp, candles=self._uptrend([138.5, 138.0]))
            result = AutoTrader(engine, market).step()
            self.assertEqual(engine.held_coins(), ["BTC"])
            self.assertFalse(any(f.get("kind") == "auto_flip" for f in engine.all_fills()))
            if result is not None:
                self.assertIsNone(result.get("closed"))

    def test_signal_cross_flips_non_copy(self) -> None:
        # A sharp, sustained drop forces an EMA cross: the opposite signal must
        # flip a normal (non-COPY) DEX/MAJOR position.
        with tempfile.TemporaryDirectory() as temp:
            tail = [139.8 - float(k) * 2.0 for k in range(1, 5)]  # ends on the EMA cross bar
            engine, market = self._setup(temp, candles=self._uptrend(tail), age_minutes=30)
            result = AutoTrader(engine, market).step()
            self.assertIsNotNone(result)
            self.assertIsNotNone(result["closed"])
            self.assertIsNone(result["opened"])
            self.assertEqual(engine.held_coins(), [])
            self.assertTrue(any(f.get("kind") == "auto_flip" for f in engine.all_fills()))

    def test_copy_owned_position_never_flips(self) -> None:
        # Same opposite-signal regime, but a copied position must be left to
        # the source wallet (or stop/take) — never auto-flipped by EMA.
        with tempfile.TemporaryDirectory() as temp:
            tail = [139.8 - float(k) * 2.0 for k in range(1, 5)]  # ends on the EMA cross bar
            engine, market = self._setup(temp, candles=self._uptrend(tail), age_minutes=30, profile="copy")
            result = AutoTrader(engine, market).step()
            self.assertEqual(engine.held_coins(), ["BTC"])
            if result is not None:
                self.assertIsNone(result.get("closed"))

    def test_cooldown_is_per_symbol_not_desk_wide(self) -> None:
        # A recent take-profit on ETH must only cool ETH, not idle the desk:
        # BTC (still in an uptrend) must be entered on the same step.
        import paper_desk.auto as auto_mod
        old_cross, old_htf = auto_mod.FRESH_CROSS_ONLY, auto_mod.HTF_TREND_FILTER
        auto_mod.FRESH_CROSS_ONLY = False
        auto_mod.HTF_TREND_FILTER = False
        try:
            with tempfile.TemporaryDirectory() as temp:
                market = FakeMarket()
                market.ask_size = 100_000.0
                market.bid_size = 100_000.0
                uptrend = [{"close": 100.0 + index * 0.2} for index in range(200)]
                market.candles_by_coin = {"BTC": uptrend, "ETH": uptrend}
                market.candle_data = uptrend
                market.set_price(uptrend[-1]["close"])
                path = Path(temp) / "paper-state.json"
                engine = PaperEngine(path, market)
                engine.set_auto(True, coin="ALL", strategy="ema", interval="1m")
                # Seed a just-closed ETH take-profit so ETH is mid-cooldown.
                data = json.loads(path.read_text(encoding="utf-8"))
                data["fills"] = [{
                    "kind": "take_profit", "coin": "ETH", "ts": dt.datetime.now(
                        dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                    "price": 100.0, "size": 1.0, "notional": 100.0,
                    "realized_pnl": 5.0, "meta": {"profile": "major"},
                }]
                path.write_text(json.dumps(data), encoding="utf-8")
                engine = PaperEngine(path, market)
                engine.set_auto(True, coin="ALL", strategy="ema", interval="1m")
                result = AutoTrader(engine, market).step()
                self.assertIsNotNone(result)
                self.assertIsNotNone(result["opened"])
                held = engine.held_coins()
                self.assertIn("BTC", held)
                self.assertNotIn("ETH", held)
        finally:
            auto_mod.FRESH_CROSS_ONLY = old_cross
            auto_mod.HTF_TREND_FILTER = old_htf

    def test_slower_interval_cross_is_scanned(self) -> None:
        # Primary 1m has no cross (steady uptrend), but the 5m series ends on
        # an EMA cross: the desk scans all three intervals, so it still enters.
        with tempfile.TemporaryDirectory() as temp:
            market = FakeMarket()
            market.ask_size = 100_000.0
            market.bid_size = 100_000.0
            uptrend = [{"close": 100.0 + index * 0.2} for index in range(200)]
            cross_tail = uptrend + [
                {"close": 139.8 - float(k) * 2.0} for k in range(1, 5)
            ]
            market.candle_data = uptrend
            market.set_price(uptrend[-1]["close"])
            path = Path(temp) / "paper-state.json"
            engine = PaperEngine(path, market)
            engine.set_auto(True, coin="BTC", strategy="ema", interval="1m")
            original = market.candles
            def candles(coin, interval, hours=24):
                return list(cross_tail) if interval == "5m" else original(coin, interval, hours)
            market.candles = candles  # type: ignore[method-assign]
            import paper_desk.auto as auto_mod
            old_htf = auto_mod.HTF_TREND_FILTER
            auto_mod.HTF_TREND_FILTER = False
            try:
                result = AutoTrader(engine, market).step()
            finally:
                auto_mod.HTF_TREND_FILTER = old_htf
            self.assertIsNotNone(result)
            self.assertIsNotNone(result["opened"])
            action = engine.auto_config()["last_action"]
            self.assertEqual(action["coin"], "BTC")
            self.assertEqual(action["side"], "short")
            self.assertEqual(action["interval"], "5m")


class AutoRejectionJournalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.current = {
            "revision": 4,
            "enabled": True,
            "coin": "EVERY",
            "strategy": "auto",
            "interval": "1m",
            "sizing": "aggressive",
            "max_drawdown_pct": 10.0,
        }
        self.payload = {
            "enabled": True,
            "coin": "DEX",
            "strategy": "ema",
            "interval": "1m",
            "sizing": "normal",
            "max_drawdown_pct": 10,
            "revision": 3,
        }

    def test_record_contains_both_sides_of_the_conflict(self) -> None:
        record = auto_rejection_record(
            self.payload, 3, self.current, "stale_revision", "127.0.0.1"
        )
        self.assertEqual(record["event"], "auto_save_rejected")
        self.assertEqual(record["reason"], "stale_revision")
        self.assertEqual(record["submitted_revision"], 3)
        self.assertEqual(record["current_revision"], 4)
        self.assertEqual(record["current"]["coin"], "EVERY")
        self.assertEqual(record["requested"]["sizing"], "normal")
        self.assertTrue(record["ts"].endswith("Z"))

    def test_handler_writes_the_rejection_to_stderr_journal(self) -> None:
        handler = object.__new__(Handler)
        handler.server = SimpleNamespace(
            engine=SimpleNamespace(auto_config=lambda: self.current)
        )
        handler.client_address = ("127.0.0.1", 1234)
        buffer = io.StringIO()
        with contextlib.redirect_stderr(buffer):
            handler._log_auto_rejection(self.payload, None, "missing_revision")
        line = buffer.getvalue().strip()
        self.assertTrue(line.startswith("[paper] "))
        record = json.loads(line[len("[paper] ") :])
        self.assertEqual(record["event"], "auto_save_rejected")
        self.assertEqual(record["reason"], "missing_revision")
        self.assertIsNone(record["submitted_revision"])
        self.assertEqual(record["current_revision"], 4)
        self.assertEqual(record["current"]["coin"], "EVERY")
        self.assertEqual(record["requested"]["sizing"], "normal")
        self.assertEqual(record["client"], "127.0.0.1")


class ResetGuardTests(unittest.TestCase):
    def _engine_with_position(self, temp) -> PaperEngine:
        market = FakeMarket()
        engine = PaperEngine(Path(temp) / "paper-state.json", market, starting_equity=10_000.0)
        engine.place_order("BTC", "buy", 1_000)
        return engine

    def test_stale_revision_is_refused_and_positions_survive(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            engine = self._engine_with_position(temp)
            before = engine.revision
            with self.assertRaises(ResetConflict):
                engine.reset(expected_revision=before - 1)
            self.assertEqual(engine.revision, before)
            self.assertEqual(engine.held_coins(), ["BTC"])
            self.assertTrue(engine.all_fills())

    def test_correct_revision_resets_and_stays_monotonic(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            engine = self._engine_with_position(temp)
            before = engine.revision
            engine.reset(expected_revision=before)
            self.assertEqual(engine.revision, before + 1)
            self.assertEqual(engine.held_coins(), [])
            self.assertEqual(engine.all_fills(), [])
            # The pre-reset token must not match the fresh account.
            with self.assertRaises(ResetConflict):
                engine.reset(expected_revision=before)

    def test_fill_bumps_revision(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            market = FakeMarket()
            engine = PaperEngine(Path(temp) / "paper-state.json", market, starting_equity=10_000.0)
            start = engine.revision
            engine.place_order("BTC", "buy", 1_000)
            self.assertEqual(engine.revision, start + 1)

    def test_handler_journals_a_refused_reset(self) -> None:
        handler = object.__new__(Handler)
        handler.server = SimpleNamespace(engine=SimpleNamespace(revision=7))
        handler.client_address = ("127.0.0.1", 1234)
        buffer = io.StringIO()
        with contextlib.redirect_stderr(buffer):
            handler._log_reset_rejection(3, "stale_revision")
        line = buffer.getvalue().strip()
        self.assertTrue(line.startswith("[paper] "))
        record = json.loads(line[len("[paper] ") :])
        self.assertEqual(record["event"], "reset_rejected")
        self.assertEqual(record["reason"], "stale_revision")
        self.assertEqual(record["submitted_revision"], 3)
        self.assertEqual(record["current_revision"], 7)

    def test_rejection_record_shape(self) -> None:
        record = reset_rejection_record(
            None, 7, "missing_revision", "127.0.0.1"
        )
        self.assertEqual(record["event"], "reset_rejected")
        self.assertIsNone(record["submitted_revision"])
        self.assertEqual(record["current_revision"], 7)
        self.assertTrue(record["ts"].endswith("Z"))


class HealthTests(unittest.TestCase):
    def _iso_at(self, ts: float) -> str:
        return (
            dt.datetime.fromtimestamp(ts, dt.timezone.utc)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )

    def _engine(self, **auto):
        config = {
            "enabled": True,
            "last_run": None,
            "last_error": None,
            "active_coin": None,
            "revision": 2,
        }
        config.update(auto)
        return SimpleNamespace(auto_config=lambda: config)

    def test_recent_tick_is_healthy_and_reports_uptime(self) -> None:
        now = 1_800_000_000.0
        started = now - 3600.0
        last = now - 12.0
        payload = health_payload(
            self._engine(last_run=self._iso_at(last)), started, now=now
        )
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "ok")
        self.assertNotIn("reason", payload)
        self.assertEqual(payload["service"], "hypergrok-paper-desk")
        self.assertTrue(payload["paper_only"])
        self.assertEqual(payload["mode"], "paper")
        self.assertEqual(payload["feed"], "Hyperliquid public /info")
        self.assertEqual(payload["write_path"], "none")
        self.assertEqual(payload["started_at"], self._iso_at(started))
        self.assertEqual(payload["now"], self._iso_at(now))
        self.assertEqual(payload["uptime_seconds"], 3600.0)
        self.assertEqual(payload["auto"]["last_run"], self._iso_at(last))
        self.assertEqual(payload["auto"]["last_run_age_seconds"], 12.0)
        self.assertEqual(payload["auto"]["stale_after_seconds"], 120.0)
        self.assertTrue(payload["auto"]["enabled"])
        self.assertIsNone(payload["auto"]["last_error"])
        self.assertIsNone(payload["auto"]["active_coin"])
        self.assertEqual(payload["auto"]["revision"], 2)

    def test_old_tick_degrades_the_health_check(self) -> None:
        now = 1_800_000_000.0
        payload = health_payload(
            self._engine(last_run=self._iso_at(now - 180.0)), now - 10.0, now=now
        )
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["status"], "degraded")
        self.assertEqual(payload["reason"], "auto loop stale")
        self.assertEqual(payload["auto"]["last_run_age_seconds"], 180.0)

    def test_disabled_auto_is_healthy_without_a_tick(self) -> None:
        now = 1_800_000_000.0
        payload = health_payload(
            self._engine(enabled=False), now - 10.0, now=now
        )
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "ok")
        self.assertIsNone(payload["auto"]["last_run_age_seconds"])

    def test_enabled_auto_without_a_tick_is_degraded(self) -> None:
        now = 1_800_000_000.0
        payload = health_payload(self._engine(), now - 10.0, now=now)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["status"], "degraded")
        self.assertEqual(payload["reason"], "auto loop has not ticked")


class CopySleeveTests(unittest.TestCase):
    """Public-wallet copy: paper-only, fail-closed, shared risk caps."""

    WALLET = "0x" + "12" * 20

    def _desk(self, market=None):
        from paper_desk.auto import AutoTrader

        market = market or FakeMarket()
        self._tempdir = tempfile.TemporaryDirectory()
        engine = PaperEngine(Path(self._tempdir.name) / "paper-state.json", market, starting_equity=10_000.0)
        engine.allow_coin("XYZ")
        auto = AutoTrader(engine, market)
        return engine, auto, market

    def _enable_copy(self, engine, market, rows, scale=1.0):
        market.positions_by_address[self.WALLET] = (rows, 100_000.0)
        engine.set_auto(
            True,
            coin="EVERY",
            strategy="auto",
            interval="1m",
            sizing="normal",
            copy_enabled=True,
            copy_wallets=[self.WALLET],
            copy_scale=scale,
        )

    def _row(self, coin="XYZ", side="long", size=10.0, entry=99.0, notional=1000.0):
        return {
            "coin": coin,
            "side": side,
            "size": size if side == "long" else -size,
            "entry": entry,
            "notional": notional,
            "leverage": 5.0,
        }

    def test_parser_normalizes_clearinghouse_state(self):
        from paper_desk.market import HyperliquidMarket

        raw = {
            "marginSummary": {"accountValue": "50000.0"},
            "assetPositions": [
                {
                    "position": {
                        "coin": "XYZ",
                        "szi": "12.5",
                        "entryPx": "99.5",
                        "positionValue": "1250",
                        "leverage": {"type": "cross", "value": 7},
                    }
                },
                {
                    "position": {
                        "coin": "ABC",
                        "szi": "-4",
                        "entryPx": "50",
                        "positionValue": "200",
                        "leverage": {"type": "cross", "value": 3},
                    }
                },
                {"position": {"coin": "FLAT", "szi": "0", "entryPx": "1", "positionValue": "0"}},
            ],
        }
        positions, account_value = HyperliquidMarket._normalize_positions(raw)
        self.assertEqual(account_value, 50_000.0)
        self.assertEqual([p["coin"] for p in positions], ["XYZ", "ABC"])
        self.assertEqual(positions[0]["side"], "long")
        self.assertEqual(positions[1]["side"], "short")
        self.assertEqual(positions[0]["leverage"], 7.0)

    def test_opens_mirror_at_desk_risk_caps(self):
        engine, auto, market = self._desk()
        self._enable_copy(engine, market, rows=[self._row(notional=50_000.0)])
        result = auto.step()
        self.assertTrue(result["copied"])
        self.assertTrue(result["opened"])
        row = engine.state()["positions"][0]
        self.assertEqual(row["coin"], "XYZ")
        self.assertEqual(row["profile"], "copy")
        # Normal sizing targets 90% of buying power; the 2% risk backstop
        # at 150+50bps caps this mirror near $10k.
        self.assertLessEqual(row["notional"], 12_500.0)
        fill = engine.all_fills()[-1]
        self.assertEqual(fill["meta"]["profile"], "copy")
        self.assertEqual(fill["meta"]["stop_bps"], 150.0)
        self.assertEqual(fill["meta"]["take_bps"], 300.0)
        self.assertEqual(fill["meta"]["source_wallet"], self.WALLET)
        cfg = engine.auto_config()
        self.assertIsNotNone(cfg.get("copy_last_action"))

    def test_closes_mirror_when_source_exits(self):
        engine, auto, market = self._desk()
        self._enable_copy(engine, market, rows=[self._row()])
        self.assertTrue(auto.step()["opened"])
        market.positions_by_address[self.WALLET] = ([], 100_000.0)
        result = auto.step()
        self.assertTrue(result["copied"])
        self.assertIsNotNone(result["closed"])
        self.assertEqual(engine.state()["positions"], [])
        kinds = [f["kind"] for f in engine.all_fills()]
        self.assertIn("copy_exit", kinds)

    def test_fails_closed_on_feed_error(self):
        engine, auto, market = self._desk()
        self._enable_copy(engine, market, rows=[self._row()])
        market.positions_error = RuntimeError("boom")
        result = auto.step()
        self.assertIsNone(result["opened"] if result else None)
        self.assertEqual(engine.state()["positions"], [])
        self.assertIn("copy feed unavailable", engine.auto_config()["copy_last_error"])

    def test_disabled_copy_is_noop(self):
        engine, auto, market = self._desk()
        market.positions_by_address[self.WALLET] = ([self._row()], 100_000.0)
        engine.set_auto(True, coin="EVERY", strategy="auto", interval="1m", sizing="normal")
        result = auto.step()
        self.assertFalse(result["copied"] if result else False)
        self.assertEqual(engine.state()["positions"], [])

    def test_rejects_non_address_wallets(self):
        engine, _auto, _market = self._desk()
        with self.assertRaises(Exception):
            engine.set_auto(True, copy_wallets=["sk-secret-token"])


if __name__ == "__main__":
    unittest.main()
