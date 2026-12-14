#!/usr/bin/env python3
"""Report-only parameter sweep ("autotune") for the live paper desk rules.

Fetches recent public candles once, precomputes the EMA analysis for every
bar, then replays the live desk (1 primary slot, primary 1m entries/exits,
fresh 5m/15m crosses pooled when flat, per-coin cooldown, 4.5bps/side fees)
under a grid of parameter variants and ranks them by net P&L.

This tool NEVER writes desk config and never applies a winner: it prints a
ranked report (and optional JSON) for a human to judge. Live defaults are
swept one factor at a time around the current settings (90% deploy, 2%
risk backstop, stop/take multipliers 1.0, 10-bar cooldown, 3-bar DEX trend
confirmation), so each row answers "what if only this knob changed".

Approximations (same as tools/backtest_slots.py): brackets are checked on
bar close only (no intrabar path), historical L2 depth is unavailable so the
depth cap is skipped, the basket is frozen (majors + liquid DEX names, no
NEW sleeve), events tick on every bar close (faster than the live 10s loop,
so trade counts are an upper bound), and buying power follows the engine
rule (equity*MAX_LEVERAGE - gross notional).

Usage:
    python3 tools/autotune.py [--days 2] [--json out.json] [--coins BTC,ETH,...]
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
WINDOW_BARS = {"1m": 400, "5m": 200, "15m": 200}
MAJOR_STOP, MAJOR_TAKE = 15.0, 45.0
DEX_STOP, DEX_TAKE = 150.0, 300.0
GAP_BUFFER_BPS = 50.0
MIN_TRADES_FOR_VERDICT = 30

# Live defaults (mirror paper_desk/auto.py): the baseline every sweep row
# is compared against.
BASELINE: dict[str, float] = {
    "deploy_frac": 0.90,
    "risk_frac": 0.02,
    "stop_mult": 1.0,
    "take_mult": 1.0,
    "cooldown_bars": 10,
    "confirm_bars": 3,
}

# One-factor-at-a-time grid around the baseline.
GRID: dict[str, list[float]] = {
    "deploy_frac": [0.50, 0.90],
    "risk_frac": [0.005, 0.02, 0.03],
    "stop_mult": [0.75, 1.0, 1.5],
    "take_mult": [0.75, 1.0, 1.5],
    "cooldown_bars": [5, 10, 20],
    "confirm_bars": [1, 3],
}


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


def build_events(data, sim_start):
    """Precompute (t, coin, interval, close, signal, trend, trend_age) once.

    Analyses do not depend on the swept parameters, so the sweep replays
    this fixed event list instead of recomputing EMAs per variant.
    """
    events: list[dict[str, Any]] = []
    for coin, by_interval in data.items():
        for interval, rows in by_interval.items():
            w = WINDOW_BARS[interval]
            for idx, row in enumerate(rows):
                t = row["t"]
                if t < sim_start:
                    continue
                lo = max(0, idx - w + 1)
                analysis = analyze(rows[lo:idx + 1])
                events.append({
                    "t": t,
                    "coin": coin,
                    "interval": interval,
                    "close": float(row["close"]),
                    "signal": analysis.get("signal") if analysis else None,
                    "trend": analysis.get("trend") if analysis else None,
                    "trend_age": int(analysis.get("trend_age") or 0) if analysis else 0,
                })
    events.sort(key=lambda e: (e["t"], e["coin"], e["interval"]))
    return events


def bracket_for(coin: str, params: dict[str, float]) -> tuple[float, float]:
    if coin in MAJORS:
        return MAJOR_STOP * params["stop_mult"], MAJOR_TAKE * params["take_mult"]
    return DEX_STOP * params["stop_mult"], DEX_TAKE * params["take_mult"]


def simulate(events, params: dict[str, float]) -> dict[str, Any]:
    cash = START_EQUITY
    positions: dict[str, dict[str, Any]] = {}
    cooldown_until: dict[str, int] = {}
    last_close: dict[str, float] = {}
    trades: list[dict[str, Any]] = []
    fees = 0.0
    flips = 0
    peak = START_EQUITY
    max_dd = 0.0

    def equity() -> float:
        value = cash
        for coin, pos in positions.items():
            mark = last_close.get(coin, pos["entry"])
            sign = 1.0 if pos["side"] == "long" else -1.0
            value += sign * (mark / pos["entry"] - 1.0) * pos["notional"]
        return value

    def close_pos(coin: str, price: float, t: int, kind: str):
        nonlocal cash, fees, flips
        pos = positions.pop(coin)
        sign = 1.0 if pos["side"] == "long" else -1.0
        gross = sign * (price / pos["entry"] - 1.0) * pos["notional"]
        fee = pos["notional"] * FEE_BPS / 10_000
        fees += fee
        cash += gross - fee
        trades.append({"coin": coin, "side": pos["side"], "kind": kind,
                       "pnl": round(gross - fee, 4), "notional": pos["notional"]})
        if kind == "flip":
            flips += 1
        cooldown_until[coin] = t + int(params["cooldown_bars"]) * 60_000

    def open_pos(coin: str, side: str, price: float, t: int) -> bool:
        nonlocal cash, fees
        if coin in positions or positions:  # live desk: single active slot
            return False
        if cooldown_until.get(coin, 0) > t:
            return False
        eq = equity()
        gross = sum(p["notional"] for p in positions.values())
        available = max(0.0, eq * MAX_LEVERAGE - gross)
        if available < MIN_NOTIONAL or eq <= 0:
            return False
        stop_bps, take_bps = bracket_for(coin, params)
        risk_distance = stop_bps if coin in MAJORS else stop_bps + GAP_BUFFER_BPS
        risk_cap = eq * params["risk_frac"] / (risk_distance / 10_000)
        notional = min(available * params["deploy_frac"], risk_cap)
        if notional < MIN_NOTIONAL:
            return False
        fee = notional * FEE_BPS / 10_000
        fees += fee
        cash -= fee
        positions[coin] = {"side": side, "entry": price, "notional": notional,
                           "stop_bps": stop_bps, "take_bps": take_bps, "t": t}
        return True

    def check_bracket(coin: str, close_price: float, t: int):
        pos = positions.get(coin)
        if not pos:
            return
        stop = pos["entry"] * (1 - pos["stop_bps"] / 10_000)
        take = pos["entry"] * (1 + pos["take_bps"] / 10_000)
        if pos["side"] == "long":
            if close_price <= stop:
                close_pos(coin, close_price, t, "stop_loss")
            elif close_price >= take:
                close_pos(coin, close_price, t, "take_profit")
        else:
            if close_price >= stop:
                close_pos(coin, close_price, t, "stop_loss")
            elif close_price <= take:
                close_pos(coin, close_price, t, "take_profit")

    for ev in events:
        t, coin, interval, close_price = ev["t"], ev["coin"], ev["interval"], ev["close"]
        if interval == "1m":
            last_close[coin] = close_price
        pos = positions.get(coin)
        if interval == "1m":
            if pos:
                check_bracket(coin, close_price, t)
                if coin in positions and ev["signal"]:
                    want = "long" if ev["signal"] == "long" else "short"
                    if want != positions[coin]["side"]:
                        close_pos(coin, close_price, t, "flip")
            elif ev["trend"]:
                if coin in MAJORS:
                    side = ev["signal"] or ev["trend"]
                    open_pos(coin, "long" if side == "long" else "short", close_price, t)
                elif ev["signal"]:
                    # Fresh cross is its own confirmation (live rule).
                    open_pos(coin, "long" if ev["signal"] == "long" else "short", close_price, t)
                elif ev["trend_age"] >= int(params["confirm_bars"]):
                    open_pos(coin, "long" if ev["trend"] == "long" else "short", close_price, t)
        else:
            # Slower-interval fresh cross pooled while flat (live rule).
            if coin not in positions and not positions and ev["signal"]:
                mark = last_close.get(coin, close_price)
                open_pos(coin, "long" if ev["signal"] == "long" else "short", mark, t)
        eq = equity()
        peak = max(peak, eq)
        if peak > 0:
            max_dd = max(max_dd, (peak - eq) / peak * 100)

    last_t = events[-1]["t"] if events else 0
    for coin in list(positions):
        close_pos(coin, last_close.get(coin, positions[coin]["entry"]), last_t, "end_of_data")

    wins = sum(1 for tr in trades if tr["pnl"] > 0)
    return {
        "final_equity": round(cash, 2),
        "net_pnl": round(cash - START_EQUITY, 2),
        "return_pct": round((cash - START_EQUITY) / START_EQUITY * 100, 2),
        "trades": len(trades),
        "flips": flips,
        "win_rate_pct": round(wins / len(trades) * 100, 1) if trades else 0.0,
        "fees": round(fees, 2),
        "max_drawdown_pct": round(max_dd, 2),
    }


def variants() -> list[tuple[str, dict[str, float]]]:
    """Baseline plus one-factor-at-a-time variants (deduped)."""
    seen: set[tuple[tuple[str, float], ...]] = set()
    out: list[tuple[str, dict[str, float]]] = []

    def add(label: str, params: dict[str, float]):
        key = tuple(sorted(params.items()))
        if key not in seen:
            seen.add(key)
            out.append((label, dict(params)))

    add("baseline(live)", BASELINE)
    for knob, values in GRID.items():
        for value in values:
            if value == BASELINE[knob]:
                continue
            params = dict(BASELINE)
            params[knob] = value
            add(f"{knob}={value}", params)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--days", type=float, default=2.0, help="simulated window in days (default 2)")
    ap.add_argument("--warmup-days", type=float, default=2.0)
    ap.add_argument("--coins", default=",".join(BASKET))
    ap.add_argument("--json", default="", help="optional output JSON path")
    args = ap.parse_args()

    coins = tuple(c.strip().upper() for c in args.coins.split(",") if c.strip())
    market = HyperliquidMarket()
    data, sim_start = fetch(market, coins, args.days, args.warmup_days)
    usable = {c: v for c, v in data.items() if "1m" in v}
    if not usable:
        print(json.dumps({"error": "no usable candle data", "errors": []}))
        return 1
    events = build_events(usable, sim_start)

    runs = []
    for label, params in variants():
        result = simulate(events, params)
        result["label"] = label
        result["params"] = params
        result["is_baseline"] = label == "baseline(live)"
        result["underpowered"] = result["trades"] < MIN_TRADES_FOR_VERDICT
        runs.append(result)
    runs.sort(key=lambda r: (r["underpowered"], -r["net_pnl"]))

    baseline = next((r for r in runs if r["is_baseline"]), None)
    report = {
        "window_days": args.days,
        "coins": sorted(usable),
        "events": len(events),
        "baseline_label": "baseline(live)",
        "baseline_net_pnl": baseline["net_pnl"] if baseline else None,
        "note": "REPORT ONLY: nothing applied to live config. Rows with "
                "underpowered=true have <30 trades and are overfit-prone.",
        "runs": runs,
    }
    print(json.dumps(report, indent=2))
    if args.json:
        Path(args.json).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
