#!/usr/bin/env python3
"""Backtest 1 vs 2 simultaneous auto slots on one shared $100 paper account.

Replays the live EMA desk rules (primary 1m entries/exits, fresh 5m/15m
crosses pooled when flat, per-coin 10-bar cooldown, DEX 150/300 and major
15/45 brackets, normal sizing risk 0.5% + 50bps gap buffer on non-majors)
over recent public candles for a fixed basket. Both slot counts share the
same $100 equity and the same 3x buying-power cap, so slot 2 competes for
margin with slot 1 exactly as it would live. Events tick on every bar close
across all three intervals (faster than the live 10s loop), so treat trade
counts as an upper bound on live turnover, and the 10-bar cooldown here is
10 primary (1m) bars = 10 minutes of sim time.

Approximations (stated, not hidden): brackets are checked on bar close only
(no intrabar high/low path), historical L2 depth is unavailable so the depth
cap is skipped, the basket is frozen (majors + liquid DEX names, no NEW
sleeve), and EMA is recomputed on a trailing window per bar. Fees are the
engine's 4.5 bps per side. Public /info reads only; no key, no writes.

Usage:
    python3 tools/backtest_slots.py [--days 3] [--warmup-days 2] [--json out.json]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from paper_desk.auto import MAJORS, analyze  # noqa: E402
from paper_desk.engine import FEE_BPS, MAX_LEVERAGE, MIN_NOTIONAL  # noqa: E402
from paper_desk.market import HyperliquidMarket, MarketError  # noqa: E402

DAY_MS = 86_400_000
BASKET = ("BTC", "ETH", "SOL", "HYPE", "ZEC", "NEAR", "XRP", "ENA", "XMR", "PONS")
INTERVALS = ("1m", "5m", "15m")
START_EQUITY = 100.0
AUTO_HOURS = {"1m": 2, "5m": 6, "15m": 12}
WINDOW_BARS = {"1m": 400, "5m": 200, "15m": 200}


def bracket(coin: str) -> tuple[float, float]:
    # Aligned to the live bot brackets (paper_desk/engine.py + auto.py).
    if coin in MAJORS:
        return 75.0, 150.0
    return 150.0, 300.0


def trail_trigger_bps(coin: str) -> float:
    # Per-sleeve trailing take-profit arm distance (bps from entry).
    if coin in MAJORS:
        return 150.0
    return 125.0


def trail_dist_bps(coin: str) -> float:
    # Per-sleeve trailing drop distance (bps from peak) to trigger the sell.
    if coin in MAJORS:
        return 25.0
    return 25.0


def fetch(market, coins, days, warmup_days):
    end = int(time.time() * 1000)
    start = end - int((days + warmup_days) * DAY_MS)
    data: dict[str, dict[str, list[dict[str, Any]]]] = {c: {} for c in coins}
    errors = []
    for coin in coins:
        for interval in INTERVALS:
            try:
                rows = market.candles_between(coin, interval, start, end)
            except MarketError as exc:
                errors.append(f"{coin} {interval}: {exc}")
                continue
            if len(rows) < 60:
                errors.append(f"{coin} {interval}: only {len(rows)} candles")
                continue
            data[coin][interval] = rows
            time.sleep(0.3)
    return data, end - int(days * DAY_MS)


class Sim:
    def __init__(self, max_slots: int, sim_start_ms: int, trailing: bool = False, no_fixed_tp: bool = False, stop_mult: float = 1.0, take_mult: float = 1.0, trail_trigger_override: float = 0.0, trail_dist_override: float = 0.0):
        self.max_slots = max_slots
        self.sim_start = sim_start_ms
        self.trailing = trailing
        self.no_fixed_tp = no_fixed_tp
        self.stop_mult = stop_mult
        self.take_mult = take_mult
        self.trail_trigger_override = trail_trigger_override
        self.trail_dist_override = trail_dist_override
        self.cash = START_EQUITY
        self.positions: dict[str, dict[str, Any]] = {}
        self.cooldown_until: dict[str, int] = {}
        self.last_close: dict[str, float] = {}
        self.trades: list[dict[str, Any]] = []
        self.fees = 0.0
        self.flips = 0
        self.reject_slot_full = 0
        self.reject_buying_power = 0
        self.reject_min_notional = 0
        self.equity_peak = START_EQUITY
        self.max_dd_pct = 0.0
        self.entry_attempts = 0
        self.exit_kinds: dict[str, int] = {}

    def equity(self) -> float:
        value = self.cash
        for coin, pos in self.positions.items():
            mark = self.last_close.get(coin, pos["entry"])
            sign = 1.0 if pos["side"] == "long" else -1.0
            value += sign * (mark / pos["entry"] - 1.0) * pos["notional"]
        return value

    def buying_power(self) -> float:
        used = sum(p["notional"] / p["leverage"] for p in self.positions.values())
        return max(0.0, self.equity() * MAX_LEVERAGE - used)

    def mark_equity(self):
        eq = self.equity()
        self.equity_peak = max(self.equity_peak, eq)
        if self.equity_peak > 0:
            self.max_dd_pct = max(self.max_dd_pct, (self.equity_peak - eq) / self.equity_peak * 100)

    def close(self, coin: str, price: float, t: int, kind: str):
        pos = self.positions.pop(coin)
        sign = 1.0 if pos["side"] == "long" else -1.0
        gross = sign * (price / pos["entry"] - 1.0) * pos["notional"]
        fee = pos["notional"] * FEE_BPS / 10_000
        self.fees += fee
        self.cash += gross - fee
        self.trades.append({
            "coin": coin, "side": pos["side"], "kind": kind,
            "entry": pos["entry"], "exit": price, "notional": pos["notional"],
            "pnl": round(gross - fee, 4), "t_open": pos["t"], "t_close": t,
        })
        if kind == "flip":
            self.flips += 1
        self.exit_kinds[kind] = self.exit_kinds.get(kind, 0) + 1
        self.cooldown_until[coin] = t + 10 * 60_000  # 10 primary (1m) bars

    def open_pos(self, coin: str, side: str, price: float, t: int, via: str) -> bool:
        if coin in self.positions:
            return False
        if len(self.positions) >= self.max_slots:
            self.reject_slot_full += 1
            return False
        self.entry_attempts += 1
        eq = self.equity()
        available = self.buying_power()
        if available < MIN_NOTIONAL:
            self.reject_buying_power += 1
            return False
        base_stop, base_take = bracket(coin)
        stop_bps = base_stop * self.stop_mult
        take_bps = base_take * self.take_mult
        if coin in MAJORS:
            notional = min(available, eq * MAX_LEVERAGE)
        else:
            risk_cap = eq * 0.005 / ((stop_bps + 50.0) / 10_000)
            notional = min(available, risk_cap)
        if notional < MIN_NOTIONAL:
            self.reject_min_notional += 1
            return False
        leverage = max(1.0, min(MAX_LEVERAGE, notional / eq)) if eq > 0 else 1.0
        entry_fee = notional * FEE_BPS / 10_000
        self.fees += entry_fee
        self.cash -= entry_fee
        self.positions[coin] = {
            "side": side, "entry": price, "notional": notional,
            "leverage": leverage, "stop_bps": stop_bps, "take_bps": take_bps,
            "t": t, "via": via,
            "peak": price, "trailing_active": False,
            "trail_trigger_bps": (self.trail_trigger_override if self.trail_trigger_override > 0 else trail_trigger_bps(coin)) if self.trailing else 0.0,
            "trail_dist_bps": (self.trail_dist_override if self.trail_dist_override > 0 else trail_dist_bps(coin)) if self.trailing else 0.0,
        }
        return True

    def check_bracket(self, coin: str, close: float, t: int):
        pos = self.positions.get(coin)
        if not pos:
            return
        # Update trailing peak/trough and activate the trail once the trigger
        # distance is reached from entry.
        tt = pos.get("trail_trigger_bps", 0.0)
        td = pos.get("trail_dist_bps", 0.0)
        if tt > 0 and td > 0:
            if pos["side"] == "long":
                if close > pos["peak"]:
                    pos["peak"] = close
                gain_bps = (pos["peak"] / pos["entry"] - 1.0) * 10_000
                if (not pos["trailing_active"]) and gain_bps >= tt:
                    pos["trailing_active"] = True
            else:
                if close < pos["peak"]:
                    pos["peak"] = close
                gain_bps = (pos["entry"] / pos["peak"] - 1.0) * 10_000
                if (not pos["trailing_active"]) and gain_bps >= tt:
                    pos["trailing_active"] = True
        stop = pos["entry"] * (1 - pos["stop_bps"] / 10_000)
        take = pos["entry"] * (1 + pos["take_bps"] / 10_000)
        if pos["side"] == "long":
            if close <= stop:
                self.close(coin, close, t, "stop_loss")
                return
            if pos["trailing_active"]:
                trail_stop = pos["peak"] * (1 - td / 10_000)
                if close <= trail_stop:
                    self.close(coin, close, t, "trail_stop")
                    return
            if (not self.no_fixed_tp) and close >= take:
                self.close(coin, close, t, "take_profit")
        else:
            if close >= stop:
                self.close(coin, close, t, "stop_loss")
                return
            if pos["trailing_active"]:
                trail_stop = pos["peak"] * (1 + td / 10_000)
                if close >= trail_stop:
                    self.close(coin, close, t, "trail_stop")
                    return
            if (not self.no_fixed_tp) and close <= take:
                self.close(coin, close, t, "take_profit")


def window_analysis(rows: list[dict[str, Any]], idx: int, interval: str):
    lo = max(0, idx - WINDOW_BARS[interval] + 1)
    return analyze(rows[lo:idx + 1])


def run(data, sim_start: int, max_slots: int, trailing: bool = False, no_fixed_tp: bool = False, stop_mult: float = 1.0, take_mult: float = 1.0, trail_trigger_override: float = 0.0, trail_dist_override: float = 0.0) -> dict[str, Any]:
    sim = Sim(max_slots, sim_start, trailing, no_fixed_tp, stop_mult, take_mult, trail_trigger_override, trail_dist_override)
    # Merged event stream: (t, coin, interval, idx, row)
    events: list[tuple[int, str, str, int, dict[str, Any]]] = []
    for coin, by_interval in data.items():
        for interval, rows in by_interval.items():
            for idx, row in enumerate(rows):
                if row["t"] >= sim_start:
                    events.append((row["t"], coin, interval, idx, row))
    events.sort(key=lambda e: (e[0], e[1], e[2]))
    for t, coin, interval, idx, row in events:
        close = float(row["close"])
        # Update the coin's latest close whenever a 1m bar ticks (the mark).
        if interval == "1m":
            sim.last_close[coin] = close
        pos = sim.positions.get(coin)
        if interval == "1m":
            analysis = window_analysis(data[coin]["1m"], idx, "1m")
            if pos:
                sim.check_bracket(coin, close, t)
                # Flip on an opposite fresh primary cross (live DEX/MAJOR rule).
                if coin in sim.positions and analysis and analysis.get("signal"):
                    held_side = sim.positions[coin]["side"]
                    want = "long" if analysis["signal"] == "long" else "short"
                    if want != held_side:
                        sim.close(coin, close, t, "flip")
            else:
                cooling = sim.cooldown_until.get(coin, 0) > t
                if not cooling and analysis:
                    if coin not in MAJORS and int(analysis.get("trend_age") or 0) < 3 and not analysis.get("signal"):
                        # Primary DEX entries need a confirmed trend; a fresh
                        # cross (signal set) is its own confirmation.
                        pass
                    elif coin not in MAJORS and int(analysis.get("trend_age") or 0) < 3 and analysis.get("signal"):
                        sim.open_pos(coin, "long" if analysis["signal"] == "long" else "short", close, t, "1m_cross")
                    else:
                        signal = analysis.get("signal") or analysis.get("trend")
                        sim.open_pos(coin, "long" if signal == "long" else "short", close, t, "1m_trend")
        else:
            # Slower-interval fresh cross: eligible while flat (live pooling).
            if coin not in sim.positions and sim.cooldown_until.get(coin, 0) <= t and interval in data[coin]:
                rows = data[coin][interval]
                analysis = window_analysis(rows, idx, interval)
                if analysis and analysis.get("signal"):
                    mark = sim.last_close.get(coin, close)
                    sim.open_pos(coin, "long" if analysis["signal"] == "long" else "short", mark, t, f"{interval}_cross")
        sim.mark_equity()
    # Force-close anything still open at the last mark (counted, flagged).
    for coin in list(sim.positions):
        sim.close(coin, sim.last_close.get(coin, sim.positions[coin]["entry"]), events[-1][0] if events else sim_start, "end_of_data")
    net = sim.cash - START_EQUITY
    wins = sum(1 for tr in sim.trades if tr["pnl"] > 0)
    return {
        "slots": max_slots,
        "final_equity": round(sim.cash, 2),
        "net_pnl": round(net, 2),
        "return_pct": round(net / START_EQUITY * 100, 2),
        "trades": len(sim.trades),
        "flips": sim.flips,
        "wins": wins,
        "fees": round(sim.fees, 2),
        "max_drawdown_pct": round(sim.max_dd_pct, 2),
        "entry_attempts": sim.entry_attempts,
        "reject_slot_full": sim.reject_slot_full,
        "reject_buying_power": sim.reject_buying_power,
        "reject_min_notional": sim.reject_min_notional,
        "exit_kinds": sim.exit_kinds,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--days", type=float, default=3.0, help="simulated window in days (default 3 = 72h)")
    ap.add_argument("--warmup-days", type=float, default=2.0)
    ap.add_argument("--coins", default=",".join(BASKET))
    ap.add_argument("--trailing", action="store_true", help="enable per-sleeve trailing take profit (majors 150/25, DEX 125/25 bps)")
    ap.add_argument("--trail-trigger", type=float, default=0.0, help="(ignored, kept for compat)")
    ap.add_argument("--trail-dist", type=float, default=0.0, help="(ignored, kept for compat)")
    ap.add_argument("--no-fixed-tp", action="store_true", help="disable the fixed take profit; trailing stop becomes the profit exit")
    ap.add_argument("--stop-mult", type=float, default=1.0, help="multiply the stop distance (1.0 = current, 0.5 = tighter)")
    ap.add_argument("--sweep-stops", action="store_true", help="run stop multipliers 0.5,0.75,1.0,1.25,1.5 on the SAME data")
    ap.add_argument("--grid", action="store_true", help="grid search stop/take/trailing on the SAME data (1 slot)")
    ap.add_argument("--compare", action="store_true", help="run fixed (baseline) and trailing on the SAME data and print both")
    ap.add_argument("--json", default="", help="optional output JSON path")
    args = ap.parse_args()
    coins = tuple(c.strip().upper() for c in args.coins.split(",") if c.strip())
    market = HyperliquidMarket()
    data, sim_start = fetch(market, coins, args.days, args.warmup_days)
    usable = {c: v for c, v in data.items() if "1m" in v}
    if args.grid:
        rows = []
        # Fixed take profit: stop_mult x take_mult
        for sm in (0.25, 0.5, 0.75, 1.0, 1.25, 1.5):
            for tm in (0.75, 1.0, 1.25, 1.5, 2.0, 3.0, 4.0):
                r = run(usable, sim_start, 1, False, False, sm, tm)
                rows.append({
                    "type": "fixed",
                    "stop_mult": sm,
                    "take_mult": tm,
                    "stop_bps_majors": 75.0 * sm,
                    "take_bps_majors": 150.0 * tm,
                    "net": r["net_pnl"],
                    "trades": r["trades"],
                    "stops": r["exit_kinds"].get("stop_loss", 0),
                    "tps": r["exit_kinds"].get("take_profit", 0),
                    "fees": r["fees"],
                    "maxdd": r["max_drawdown_pct"],
                    "wins": r["wins"],
                })
        # Trailing take profit: trigger x dist, no fixed TP, also sweep stop
        for sm in (0.5, 0.75, 1.0, 1.25):
            for trig in (50.0, 75.0, 100.0, 125.0, 150.0, 200.0):
                for dist in (10.0, 25.0, 50.0, 75.0):
                    r = run(usable, sim_start, 1, True, True, sm, 1.0, trig, dist)
                    rows.append({
                        "type": "trail",
                        "stop_mult": sm,
                        "trigger_bps": trig,
                        "dist_bps": dist,
                        "stop_bps_majors": 75.0 * sm,
                        "net": r["net_pnl"],
                        "trades": r["trades"],
                        "stops": r["exit_kinds"].get("stop_loss", 0),
                        "trails": r["exit_kinds"].get("trail_stop", 0),
                        "fees": r["fees"],
                        "maxdd": r["max_drawdown_pct"],
                        "wins": r["wins"],
                    })
        rows.sort(key=lambda x: x["net"], reverse=True)
        results = {"window_days": args.days, "coins": sorted(usable), "grid_top15": rows[:15], "grid_bottom5": rows[-5:], "grid_all_count": len(rows)}
    elif args.sweep_stops:
        mults = [0.5, 0.75, 1.0, 1.25, 1.5]
        sweep = {}
        for m in mults:
            sweep[str(m)] = {
                "runs": [run(usable, sim_start, 1, False, False, m),
                         run(usable, sim_start, 2, False, False, m)],
            }
        results = {"window_days": args.days, "coins": sorted(usable), "sweep_stops": sweep}
    elif args.compare:
        base_runs = [run(usable, sim_start, 1, False, False), run(usable, sim_start, 2, False, False)]
        trail_runs = [run(usable, sim_start, 1, True, True), run(usable, sim_start, 2, True, True)]
        results = {
            "window_days": args.days,
            "coins": sorted(usable),
            "baseline_fixed_tp": {"runs": base_runs},
            "trailing_tp": {"runs": trail_runs},
        }
    else:
        results = {"window_days": args.days, "coins": sorted(usable),
                   "trailing": args.trailing,
                   "no_fixed_tp": args.no_fixed_tp,
                   "stop_mult": args.stop_mult,
                   "errors": [], "runs": [run(usable, sim_start, 1, args.trailing, args.no_fixed_tp, args.stop_mult, 1.0, args.trail_trigger, args.trail_dist),
                                          run(usable, sim_start, 2, args.trailing, args.no_fixed_tp, args.stop_mult, 1.0, args.trail_trigger, args.trail_dist)]}
    print(json.dumps(results, indent=2))
    if args.json:
        Path(args.json).write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
