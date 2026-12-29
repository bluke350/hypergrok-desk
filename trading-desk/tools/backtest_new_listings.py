#!/usr/bin/env python3
"""Backtest the new-listing auto profile on public Hyperliquid candles.

Reads only public ``/info`` candles; there is no key and no exchange write.
The simulation mirrors the desk's alt profile: fee, a 3x notional cap and one
position per coin at a time. Entries follow the EMA 9/21 trend (or a 20-bar
breakout); exits are stop, target or a confirmed opposite trend at the bar
close. Rule knobs exist because the raw EMA cross flips on almost every bar:
entry confirmation, exit confirmation, a minimum hold and a cooldown after an
exit all cut turnover.

Honest limits: historical L2 depth is not public, so the depth cap is not
modeled; 15m/1h bars cannot resolve whether the stop or target traded first
(the stop is assumed first); funding and the desk's shared 3-position cap are
not included. Treat this as a sanity check, not a promise of live results.

Usage:
    python3 tools/backtest_new_listings.py --max-age 120 --days 14 --interval 1h
    python3 tools/backtest_new_listings.py --interval 1h --confirm 3 --exit-confirm 3
    python3 tools/backtest_new_listings.py --interval 1h --sweep
    python3 tools/backtest_new_listings.py --coins XTEN,PONS --strategy breakout
    python3 tools/backtest_new_listings.py --coins XTEN --start-day 15 --days 30
    python3 tools/backtest_new_listings.py --coins XTEN --start-day 15 --days 30 \\
        --min-trend-bps 25 --htf-agree
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from paper_desk.auto import (  # noqa: E402
    DEX_STOP_BPS,
    DEX_TAKE_BPS,
    SIZING_PROFILES,
)
from paper_desk.engine import FEE_BPS, MAX_LEVERAGE  # noqa: E402
from paper_desk.market import HyperliquidMarket, MarketError  # noqa: E402

DAY_MS = 86_400_000
INTERVAL_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000}
DEFAULT_RULE: dict[str, float] = {
    "stop_bps": DEX_STOP_BPS,
    "take_bps": DEX_TAKE_BPS,
    "confirm": 1,
    "exit_confirm": 1,
    "min_hold": 0,
    "cooldown": 0,
}


def ema_full(values: list[float], period: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if len(values) < period:
        return out
    seed = sum(values[:period]) / period
    out[period - 1] = seed
    multiplier = 2 / (period + 1)
    for index in range(period, len(values)):
        seed = (values[index] - seed) * multiplier + seed
        out[index] = seed
    return out


def trends(candles: list[dict[str, Any]], strategy: str) -> list[str | None]:
    closes = [float(row["close"]) for row in candles]
    if strategy == "breakout":
        lookback = 20
        result: list[str | None] = [None] * len(closes)
        for index in range(lookback + 1, len(closes)):
            prior = closes[index - lookback : index]
            high, low = max(prior), min(prior)
            result[index] = "long" if closes[index] >= (high + low) / 2 else "short"
        return result
    fast = ema_full(closes, 9)
    slow = ema_full(closes, 21)
    return [
        None if fast[index] is None or slow[index] is None else ("long" if fast[index] >= slow[index] else "short")
        for index in range(len(closes))
    ]


def trend_ages(direction: list[str | None]) -> list[int]:
    """Consecutive bars (including this one) that share the current trend."""
    ages = [0] * len(direction)
    for index, side in enumerate(direction):
        if side is None:
            continue
        ages[index] = ages[index - 1] + 1 if index and direction[index - 1] == side else 1
    return ages


def ema_arrays(candles: list[dict[str, Any]]) -> tuple[list[float | None], list[float | None]]:
    closes = [float(row["close"]) for row in candles]
    return ema_full(closes, 9), ema_full(closes, 21)


def htf_trend(candles: list[dict[str, Any]], factor: int = 4) -> list[str | None]:
    """EMA 9/21 direction of the last completed higher-timeframe bar.

    Bars are grouped into buckets ``factor`` times the median bar step, so a
    15m series yields 1h direction. The bucket still forming at the end of the
    data is excluded to avoid reading a close that has not happened yet.
    """
    result: list[str | None] = [None] * len(candles)
    if len(candles) < 2:
        return result
    stamps = [int(row["t"]) for row in candles]
    steps = sorted(b - a for a, b in zip(stamps, stamps[1:]) if b > a)
    if not steps:
        return result
    bucket_ms = steps[len(steps) // 2] * factor
    buckets: list[list[float]] = []
    for stamp, row in zip(stamps, candles):
        bucket = stamp // bucket_ms
        if not buckets or bucket != buckets[-1][0]:
            buckets.append([float(bucket), float(row["close"])])
        else:
            buckets[-1][1] = float(row["close"])
    if len(buckets) < 2:
        return result
    completed = buckets[:-1]
    htf_closes = [bucket[1] for bucket in completed]
    fast = ema_full(htf_closes, 9)
    slow = ema_full(htf_closes, 21)
    directions: list[str | None] = [
        None
        if fast[index] is None or slow[index] is None
        else ("long" if fast[index] >= slow[index] else "short")
        for index in range(len(completed))
    ]
    pointer = -1
    for index, stamp in enumerate(stamps):
        bucket = stamp // bucket_ms
        while pointer + 1 < len(completed) and completed[pointer + 1][0] < bucket:
            pointer += 1
        if pointer >= 0:
            result[index] = directions[pointer]
    return result


def simulate(
    candles: list[dict[str, Any]],
    strategy: str,
    sizing: str,
    *,
    rule: dict[str, float] | None = None,
    filters: dict[str, Any] | None = None,
    equity: float = 10_000.0,
    directions: list[str | None] | None = None,
    entry_gate: list[bool] | None = None,
) -> dict[str, Any]:
    """Simulate one coin. ``directions``/``entry_gate`` override the rule.

    The agent backtest passes a per-bar direction series (so the active rule
    can change over time) and a gate that suppresses entries while the agent
    stands aside. Exits still use the direction series, matching the live desk
    managing an open position while no new trades are allowed.
    """
    merged = {**DEFAULT_RULE, **(rule or {})}
    stop_bps = float(merged["stop_bps"])
    take_bps = float(merged["take_bps"])
    confirm = max(1, int(merged["confirm"]))
    exit_confirm = max(1, int(merged["exit_confirm"]))
    min_hold = max(0, int(merged["min_hold"]))
    cooldown = max(0, int(merged["cooldown"]))

    profile = SIZING_PROFILES[sizing]
    direction = directions if directions is not None else trends(candles, strategy)
    ages = trend_ages(direction)
    fast_ema, slow_ema = ema_arrays(candles)
    volumes = [float(row.get("volume") or 0.0) for row in candles]
    min_trend_bps = float((filters or {}).get("min_trend_bps") or 0.0)
    max_ext_bps = float((filters or {}).get("max_ext_bps") or 0.0)
    vol_mult = float((filters or {}).get("vol_mult") or 0.0)
    htf = htf_trend(candles) if (filters or {}).get("htf_agree") else None

    def entry_allowed(index: int, side: str, price: float) -> bool:
        """Regime gates applied before a trend-confirmed entry."""
        if min_trend_bps or max_ext_bps:
            fast_value = fast_ema[index]
            slow_value = slow_ema[index]
            if fast_value is None or slow_value is None:
                return False
            if min_trend_bps and abs(fast_value - slow_value) / price * 10_000 < min_trend_bps:
                return False
            if max_ext_bps and abs(price - slow_value) / price * 10_000 > max_ext_bps:
                return False
        if vol_mult:
            if index < 20:
                return False
            average = sum(volumes[index - 20 : index]) / 20
            if average <= 0 or volumes[index] < vol_mult * average:
                return False
        if htf is not None and htf[index] != side:
            return False
        return True

    starting_equity = equity
    position: dict[str, float | str] | None = None
    trades: list[dict[str, Any]] = []
    curve = [equity]
    peak = equity
    max_drawdown = 0.0
    fees_paid = 0.0
    last_exit = -10**9

    def close_position(bar: dict[str, Any], price: float, reason: str) -> None:
        nonlocal equity, position, fees_paid, last_exit
        assert position is not None
        entry = float(position["entry"])
        size = float(position["size"])
        side = str(position["side"])
        gross = (price - entry) * size if side == "long" else (entry - price) * size
        fee = price * size * FEE_BPS / 10_000
        equity += gross - fee
        fees_paid += fee
        trades.append(
            {
                "side": side,
                "entry": entry,
                "exit": price,
                "notional": float(position["notional"]),
                "pnl": gross - fee,
                "reason": reason,
                "bars": int(position["bars"]),
            }
        )
        position = None
        last_exit = int(bar["_index"])

    for index in range(1, len(candles)):
        bar = dict(candles[index])
        bar["_index"] = index
        high = float(bar["high"])
        low = float(bar["low"])
        close = float(bar["close"])

        if position is not None:
            position["bars"] = int(position["bars"]) + 1
            stop = float(position["stop"])
            target = float(position["target"])
            if position["side"] == "long":
                if low <= stop:
                    close_position(bar, stop, "stop")
                elif high >= target:
                    close_position(bar, target, "target")
            else:
                if high >= stop:
                    close_position(bar, stop, "stop")
                elif low <= target:
                    close_position(bar, target, "target")

        trend = direction[index]
        if not trend:
            curve.append(equity)
            continue

        if position is not None and trend != position["side"]:
            if ages[index] >= exit_confirm and int(position["bars"]) >= min_hold:
                close_position(bar, close, "flip")

        if (
            position is None
            and equity > 0
            and index - last_exit >= cooldown
            and (entry_gate is None or entry_gate[index])
        ):

            if ages[index] >= confirm and entry_allowed(index, trend, close):
                risk_cap = equity * profile["risk"] / (stop_bps / 10_000)
                notional = min(equity * MAX_LEVERAGE, risk_cap)
                size = notional / close
                entry_fee = notional * FEE_BPS / 10_000
                equity -= entry_fee
                fees_paid += entry_fee
                long = trend == "long"
                position = {
                    "side": trend,
                    "entry": close,
                    "size": size,
                    "notional": notional,
                    "stop": close * (1 - stop_bps / 10_000) if long else close * (1 + stop_bps / 10_000),
                    "target": close * (1 + take_bps / 10_000) if long else close * (1 - take_bps / 10_000),
                    "bars": 0,
                }

        curve.append(equity)
        peak = max(peak, equity)
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - equity) / peak * 100)

    if position is not None and candles:
        last = dict(candles[-1])
        last["_index"] = len(candles) - 1
        close_position(last, float(last["close"]), "end")
        curve.append(equity)

    wins = sum(1 for trade in trades if trade["pnl"] > 0)
    return {
        "trades": len(trades),
        "wins": wins,
        "win_rate": (wins / len(trades) * 100) if trades else None,
        "net_pnl": equity - starting_equity,
        "fees": fees_paid,
        "max_drawdown_pct": max_drawdown,
        "ending_equity": equity,
        "detail": trades,
        "curve": curve,
    }


def evaluate(
    datasets: list[tuple[str, float, list[dict[str, Any]]]],
    strategy: str,
    rule: dict[str, float],
    filters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run one rule set across every dataset for both sizing profiles."""
    runs: list[dict[str, Any]] = []
    totals = {
        sizing: {"trades": 0, "wins": 0, "net": 0.0, "fees": 0.0, "max_drawdown_pct": 0.0}
        for sizing in ("normal", "aggressive")
    }
    for coin, age, candles in datasets:
        coin_runs = {
            sizing: simulate(candles, strategy, sizing, rule=rule, filters=filters)
            for sizing in totals
        }
        runs.append({"coin": coin, "age_days": round(age, 1), "bars": len(candles), "runs": coin_runs})
        for sizing, run in coin_runs.items():
            totals[sizing]["trades"] += run["trades"]
            totals[sizing]["wins"] += run["wins"]
            totals[sizing]["net"] += run["net_pnl"]
            totals[sizing]["fees"] += run["fees"]
            totals[sizing]["max_drawdown_pct"] = max(
                totals[sizing]["max_drawdown_pct"], run["max_drawdown_pct"]
            )
    return {"runs": runs, "totals": totals, "filters": dict(filters or {})}


def sweep_grid() -> list[dict[str, float]]:
    """Small, interpretable grid: bracket width plus turnover filters."""
    grid: list[dict[str, float]] = []
    for stop_bps, take_bps in ((50, 100), (100, 200), (150, 300), (200, 400)):
        for confirm in (1, 3, 6):
            for exit_confirm in (1, 3, 6):
                for min_hold in (0, 12, 36):
                    for cooldown in (0, 12, 36):
                        grid.append(
                            {
                                "stop_bps": float(stop_bps),
                                "take_bps": float(take_bps),
                                "confirm": confirm,
                                "exit_confirm": exit_confirm,
                                "min_hold": min_hold,
                                "cooldown": cooldown,
                            }
                        )
    return grid


def filters_label(filters: dict[str, Any] | None) -> str:
    filters = filters or {}
    parts: list[str] = []
    if filters.get("min_trend_bps"):
        parts.append(f"trend>={float(filters['min_trend_bps']):.0f}bps")
    if filters.get("max_ext_bps"):
        parts.append(f"ext<={float(filters['max_ext_bps']):.0f}bps")
    if filters.get("vol_mult"):
        parts.append(f"vol>={float(filters['vol_mult']):.1f}x")
    if filters.get("htf_agree"):
        parts.append("htf-agree")
    return " · ".join(parts) or "none"


def rule_label(rule: dict[str, float]) -> str:
    return (
        f"{int(rule['stop_bps'])}/{int(rule['take_bps'])} "
        f"cf{int(rule['confirm'])} xf{int(rule['exit_confirm'])} "
        f"h{int(rule['min_hold'])} c{int(rule['cooldown'])}"
    )


def print_coin_rows(result: dict[str, Any]) -> None:
    header = f"{'coin':<10}{'age':>6}{'bars':>7}{'sizing':>11}{'trades':>8}{'win%':>7}{'net$':>11}{'fees$':>9}{'maxDD%':>8}"
    print(header)
    print("-" * len(header))
    for row in result["runs"]:
        for sizing, run in row["runs"].items():
            win_rate = "—" if run["win_rate"] is None else f"{run['win_rate']:.0f}"
            print(
                f"{row['coin']:<10}{row['age_days']:>6.1f}{row['bars']:>7}{sizing:>11}"
                f"{run['trades']:>8}{win_rate:>7}{run['net_pnl']:>11.2f}{run['fees']:>9.2f}"
                f"{run['max_drawdown_pct']:>8.2f}"
            )
    print("-" * len(header))
    for sizing, total in result["totals"].items():
        win_rate = "—" if not total["trades"] else f"{total['wins'] / total['trades'] * 100:.0f}"
        print(
            f"{'TOTAL':<10}{'':>6}{'':>7}{sizing:>11}{total['trades']:>8}{win_rate:>7}"
            f"{total['net']:>11.2f}{total['fees']:>9.2f}{total['max_drawdown_pct']:>8.2f}"
        )


def cached_ages(path: Path) -> dict[str, float]:
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    ages = payload.get("ages") if isinstance(payload, dict) else None
    if not isinstance(ages, dict):
        return {}
    return {coin: float(age) for coin, age in ages.items() if isinstance(age, (int, float))}


def select_coins(
    market: HyperliquidMarket,
    max_age: float,
    cache_path: Path,
    requested: list[str],
    *,
    lookup_missing: bool = False,
    newer_than: str = "",
    min_age: float = 0.0,
) -> list[tuple[str, float]]:
    """Pick coins by cached listing age; only call the API when asked.

    The live desk warms the age cache gradually. A backtest that re-queried
    every missing symbol was enough to trip the public endpoint's 429 limit,
    which also hit the desk's own market reads, so lookups are opt-in and slow.
    """
    ages = cached_ages(cache_path)
    rows = {row["name"]: row for row in market.universe()}
    selected: list[tuple[str, float]] = []
    reference_age = None
    if newer_than:
        reference_age = ages.get(newer_than.upper())
        if reference_age is None:
            print(
                f"skip --newer-than: age of {newer_than.upper()} is not cached",
                file=sys.stderr,
            )
            return []
    coins = requested or sorted(rows)
    for coin in coins:
        if coin not in rows:
            print(f"skip {coin}: not in the current perp universe", file=sys.stderr)
            continue
        age = ages.get(coin)
        if age is None:
            if not lookup_missing:
                print(
                    f"skip {coin}: age not cached (pass --lookup-ages to query it)",
                    file=sys.stderr,
                )
                continue
            try:
                age = market.listing_age_days(coin)
                time.sleep(0.5)
            except MarketError as exc:
                print(f"skip {coin}: {exc}", file=sys.stderr)
                continue
        if age is None:
            print(f"skip {coin}: no daily history", file=sys.stderr)
            continue
        if age < min_age:
            continue
        if reference_age is not None and age >= reference_age:
            continue
        if age <= max_age:
            selected.append((coin, age))
    selected.sort(key=lambda item: item[1])
    return selected


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-age", type=float, default=120.0, help="listing age window in days")
    parser.add_argument("--days", type=float, default=14.0, help="length of the test window in days")
    parser.add_argument(
        "--start-day",
        type=float,
        default=0.0,
        help="days after listing where the window starts (keeps tuning and validation apart)",
    )
    parser.add_argument("--interval", default="5m", choices=sorted(INTERVAL_MS))
    parser.add_argument("--strategy", default="ema", choices=["ema", "breakout"])
    parser.add_argument("--coins", default="", help="comma-separated override")
    parser.add_argument(
        "--lookup-ages",
        action="store_true",
        help="query missing listing ages (slow; public endpoint rate-limits)",
    )
    parser.add_argument(
        "--newer-than",
        default="",
        help="only coins younger than this cached listing-age reference",
    )
    parser.add_argument(
        "--min-age",
        type=float,
        default=0.0,
        help="skip coins with less than N days of history",
    )
    parser.add_argument("--stop-bps", type=float, default=DEX_STOP_BPS)
    parser.add_argument("--take-bps", type=float, default=DEX_TAKE_BPS)
    parser.add_argument("--confirm", type=int, default=1, help="trend bars required to enter")
    parser.add_argument("--exit-confirm", type=int, default=1, help="opposite trend bars required to exit")
    parser.add_argument("--min-hold", type=int, default=0, help="minimum bars held before a trend exit")
    parser.add_argument("--cooldown", type=int, default=0, help="bars to wait after any exit")
    parser.add_argument(
        "--min-trend-bps",
        type=float,
        default=0.0,
        help="require |EMA9-EMA21| at least this wide before entering",
    )
    parser.add_argument(
        "--max-ext-bps",
        type=float,
        default=0.0,
        help="skip entries further than this from EMA21 (0 disables)",
    )
    parser.add_argument(
        "--vol-mult",
        type=float,
        default=0.0,
        help="require bar volume at least N times the prior 20-bar average",
    )
    parser.add_argument(
        "--htf-agree",
        action="store_true",
        help="require the last completed 4-bar higher timeframe to agree with the entry",
    )
    parser.add_argument("--sweep", action="store_true", help="sweep the rule grid and print the best")
    parser.add_argument("--json", default="", help="write the full result JSON here")
    args = parser.parse_args(argv)

    market = HyperliquidMarket()
    requested = [coin.strip().upper() for coin in args.coins.split(",") if coin.strip()]
    try:
        selected = select_coins(
            market,
            args.max_age,
            Path(__file__).resolve().parent.parent / "data" / "listing-ages.json",
            requested,
            lookup_missing=args.lookup_ages,
            newer_than=args.newer_than,
            min_age=args.min_age,
        )
    except MarketError as exc:
        print(f"universe read failed: {exc}", file=sys.stderr)
        return 1

    if not selected:
        scope = f"in the last {args.max_age:.0f} days"
        if args.newer_than:
            scope += f" and newer than {args.newer_than.upper()}"
        if args.min_age:
            scope += f" with at least {args.min_age:.0f} days of history"
        print(f"no perps {scope}", file=sys.stderr)
        return 1

    now_ms = int(time.time() * 1000)
    datasets: list[tuple[str, float, list[dict[str, Any]]]] = []
    for coin, age in selected:
        if args.start_day >= age:
            print(f"skip {coin}: window starts after its {age:.1f}d of history", file=sys.stderr)
            continue
        start = int(now_ms - (age - args.start_day) * DAY_MS)
        end = min(now_ms, start + int(args.days * DAY_MS))
        try:
            candles = market.candles_between(coin, args.interval, start, end)
        except MarketError as exc:
            print(f"skip {coin}: {exc}", file=sys.stderr)
            continue
        if len(candles) < 50:
            print(f"skip {coin}: only {len(candles)} candles at listing", file=sys.stderr)
            continue
        datasets.append((coin, age, candles))

    if not datasets:
        print("no usable candle history", file=sys.stderr)
        return 1

    rule = {
        "stop_bps": args.stop_bps,
        "take_bps": args.take_bps,
        "confirm": args.confirm,
        "exit_confirm": args.exit_confirm,
        "min_hold": args.min_hold,
        "cooldown": args.cooldown,
    }
    filters = {
        "min_trend_bps": args.min_trend_bps,
        "max_ext_bps": args.max_ext_bps,
        "vol_mult": args.vol_mult,
        "htf_agree": args.htf_agree,
    }
    print(
        f"new-listing backtest · {args.interval} · {args.strategy} · "
        f"day {args.start_day:.0f}-{args.start_day + args.days:.0f} after listing · "
        f"{len(datasets)} coins"
    )

    if args.sweep:
        baseline = evaluate(datasets, args.strategy, DEFAULT_RULE, filters)
        baseline_trades = baseline["totals"]["normal"]["trades"]
        rows: list[dict[str, Any]] = []
        for candidate in sweep_grid():
            result = evaluate(datasets, args.strategy, candidate, filters)
            rows.append({"rule": candidate, **result})
        print(
            f"baseline {rule_label(DEFAULT_RULE)}: {baseline_trades} trades, "
            f"net ${baseline['totals']['normal']['net']:,.2f} normal / "
            f"${baseline['totals']['aggressive']['net']:,.2f} aggressive\n"
        )
        header = (
            f"{'rule':<28}{'trades':>8}{'norm$':>12}{'aggr$':>12}"
            f"{'fees$':>10}{'maxDD%':>8}"
        )
        print("Best by aggressive net (at least 30 trades):")
        print(header)
        print("-" * len(header))
        eligible = [row for row in rows if row["totals"]["normal"]["trades"] >= 30]
        eligible.sort(key=lambda row: row["totals"]["aggressive"]["net"], reverse=True)
        for row in eligible[:20]:
            print(
                f"{rule_label(row['rule']):<28}"
                f"{row['totals']['normal']['trades']:>8}"
                f"{row['totals']['normal']['net']:>12.2f}"
                f"{row['totals']['aggressive']['net']:>12.2f}"
                f"{row['totals']['normal']['fees']:>10.2f}"
                f"{row['totals']['aggressive']['max_drawdown_pct']:>8.2f}"
            )

        print("\nLowest turnover (at least 15 trades):")
        print(header)
        print("-" * len(header))
        low = [row for row in rows if row["totals"]["normal"]["trades"] >= 15]
        low.sort(key=lambda row: (row["totals"]["normal"]["trades"], row["totals"]["aggressive"]["net"]))
        for row in low[:10]:
            print(
                f"{rule_label(row['rule']):<28}"
                f"{row['totals']['normal']['trades']:>8}"
                f"{row['totals']['normal']['net']:>12.2f}"
                f"{row['totals']['aggressive']['net']:>12.2f}"
                f"{row['totals']['normal']['fees']:>10.2f}"
                f"{row['totals']['aggressive']['max_drawdown_pct']:>8.2f}"
            )
        print(
            "\nnote: a grid searched on a handful of coins is easy to overfit; "
            "prefer rules that also hold on another interval and coin set."
        )
        if args.json:
            Path(args.json).write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
            print(f"\njson: {args.json}")
        return 0

    result = evaluate(datasets, args.strategy, rule, filters)
    print(
        f"rules: {rule_label(rule)} · fee {FEE_BPS} bps · {MAX_LEVERAGE:.0f}x notional cap\n"
        f"entry filters: {filters_label(filters)}\n"
    )
    print_coin_rows(result)

    if args.json:
        Path(args.json).write_text(
            json.dumps({"rule": rule, **result}, indent=2) + "\n", encoding="utf-8"
        )
        print(f"\njson: {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
