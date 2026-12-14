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
    if coin in MAJORS:
        return 15.0, 45.0
    return 150.0, 300.0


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
    def __init__(self, max_slots: int, sim_start_ms: int):
        self.max_slots = max_slots
        self.sim_start = sim_start_ms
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
        stop_bps, take_bps = bracket(coin)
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
        }
        return True

    def check_bracket(self, coin: str, close: float, t: int):
        pos = self.positions.get(coin)
        if not pos:
            return
        stop = pos["entry"] * (1 - pos["stop_bps"] / 10_000)
        take = pos["entry"] * (1 + pos["take_bps"] / 10_000)
        if pos["side"] == "long":
            if close <= stop:
                self.close(coin, close, t, "stop_loss")
            elif close >= take:
                self.close(coin, close, t, "take_profit")
        else:
            if close >= stop:
                self.close(coin, close, t, "stop_loss")
            elif close <= take:
                self.close(coin, close, t, "take_profit")


def window_analysis(rows: list[dict[str, Any]], idx: int, interval: str):
    lo = max(0, idx - WINDOW_BARS[interval] + 1)
    return analyze(rows[lo:idx + 1])


def run(data, sim_start: int, max_slots: int) -> dict[str, Any]:
    sim = Sim(max_slots, sim_start)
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
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--days", type=float, default=3.0, help="simulated window in days (default 3 = 72h)")
    ap.add_argument("--warmup-days", type=float, default=2.0)
    ap.add_argument("--coins", default=",".join(BASKET))
    ap.add_argument("--json", default="", help="optional output JSON path")
    args = ap.parse_args()
    coins = tuple(c.strip().upper() for c in args.coins.split(",") if c.strip())
    market = HyperliquidMarket()
    data, sim_start = fetch(market, coins, args.days, args.warmup_days)
    usable = {c: v for c, v in data.items() if "1m" in v}
    results = {"window_days": args.days, "coins": sorted(usable),
               "errors": [], "runs": [run(usable, sim_start, 1), run(usable, sim_start, 2)]}
    print(json.dumps(results, indent=2))
    if args.json:
        Path(args.json).write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
