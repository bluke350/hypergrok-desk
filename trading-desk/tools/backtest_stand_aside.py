#!/usr/bin/env python3
"""Backtest the stand-aside agent against always-EMA and always-breakout.

The live desk can run ``strategy=auto``, where the agent re-scores EMA 9/21 and
a 20-bar breakout every four hours and picks ``flat`` when both recent scores
are negative. This tool asks the only fair question: would standing aside have
beaten either rule on the fixed DEX basket?

Method:
  * the basket is the frozen 2026-12-10 DEX list, so it cannot be re-picked
    after seeing the result;
  * all three modes use the same bracket, fee model and sizing profile; only
    the direction source differs;
  * the agent is walked forward bar by bar: at each review it sees candles up
    to that bar only, never the future;
  * when the agent stands aside no new entry is allowed, but an open position
    is still exited by the rule that opened it, matching the desk;
  * each coin is its own $10k account, like the other DEX backtest, because
    the live desk only holds one position at a time.

Historical L2 depth is not public, so the depth cap is not modeled; the stop is
assumed to trade before the target inside a bar; funding is excluded. No key and
no exchange write.

Usage:
    python3 tools/backtest_stand_aside.py
    python3 tools/backtest_stand_aside.py --days 30 --interval both
    python3 tools/backtest_stand_aside.py --rule 100/200 --json .tmp/stand-aside.json
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from backtest_dex_movers import DEX_LIQUID_BASKET, fetch  # noqa: E402
from backtest_new_listings import (  # noqa: E402
    DEFAULT_RULE,
    rule_label,
    simulate,
    trends,
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from paper_desk.auto import STRATEGY_MIN_HOURS, STRATEGY_REVIEW_SECONDS  # noqa: E402
from paper_desk.engine import FEE_BPS, MAX_LEVERAGE  # noqa: E402
from paper_desk.market import HyperliquidMarket  # noqa: E402
from paper_desk.strategy_agent import MIN_BARS, choose_strategy  # noqa: E402

INTERVAL_SECONDS = {"15m": 900, "1h": 3600}
STRATEGIES = ("ema", "breakout")
RULES = {
    "50/100": {"stop_bps": 50.0, "take_bps": 100.0, "confirm": 1, "exit_confirm": 1, "min_hold": 0, "cooldown": 0},
    "100/200": {"stop_bps": 100.0, "take_bps": 200.0, "confirm": 1, "exit_confirm": 1, "min_hold": 0, "cooldown": 0},
}
REVIEW_WINDOW_BARS = 240


def align(datasets: list[tuple[str, float, list[dict[str, Any]]]]) -> dict[str, list[dict[str, Any]]]:
    """Align every coin onto the timestamps they all share."""
    indexed = {
        coin: {int(row["t"]): row for row in candles}
        for coin, _age, candles in datasets
    }
    common = set.intersection(*(set(rows) for rows in indexed.values())) if indexed else set()
    stamps = sorted(common)
    return {coin: [rows[stamp] for stamp in stamps] for coin, rows in indexed.items()}


def agent_picks(
    aligned: dict[str, list[dict[str, Any]]],
    interval: str,
) -> tuple[dict[str, list[str | None]], dict[str, list[bool]], dict[str, Any]]:
    """Walk the agent forward and return its pick per bar plus direction series.

    A single pick applies to the whole universe, exactly like the desk. When
    the pick is ``flat`` the last active rule keeps managing an open position,
    and the entry gate is closed so no new trade starts.
    """
    step = INTERVAL_SECONDS.get(interval, 60)
    review_bars = max(1, int(round(STRATEGY_REVIEW_SECONDS / step)))
    warmup = max(
        MIN_BARS + 2,
        int(round(STRATEGY_MIN_HOURS.get(interval, 6) * 3600 / step)),
    )
    coins = list(aligned)
    bars = min(len(rows) for rows in aligned.values()) if aligned else 0
    series = {
        (coin, strategy): trends(aligned[coin], strategy)
        for coin in coins
        for strategy in STRATEGIES
    }
    directions: dict[str, list[str | None]] = {coin: [None] * bars for coin in coins}
    gates: dict[str, list[bool]] = {coin: [False] * bars for coin in coins}
    chosen: list[str] = []
    active = "ema"
    next_review = warmup
    reviews = 0
    flat_bars = 0
    switches = 0
    for index in range(bars):
        if index >= next_review:
            window = {
                coin: aligned[coin][max(0, index - REVIEW_WINDOW_BARS + 1) : index + 1]
                for coin in coins
            }
            choice = choose_strategy(window, current=active)
            pick = str(choice["strategy"])
            if pick != active:
                switches += 1
            active = pick
            reviews += 1
            next_review = index + review_bars
            chosen.append(active)
        if active == "flat":
            flat_bars += 1
        # An open position keeps being managed while the desk stands aside;
        # the last rule the agent actually picked does that job.
        manage = active if active in STRATEGIES else _last_active(chosen)
        for coin in coins:
            directions[coin][index] = series[(coin, manage)][index]
            gates[coin][index] = active in STRATEGIES
    meta = {
        "bars": bars,
        "reviews": reviews,
        "switches": switches,
        "flat_bars": flat_bars,
        "review_bars": review_bars,
        "warmup_bars": warmup,
    }
    return directions, gates, meta


def _last_active(chosen: list[str]) -> str:
    """Rule that manages an open position while the agent stands aside."""
    for pick in reversed(chosen):
        if pick in STRATEGIES:
            return pick
    return "ema"


def summarise(label: str, runs: list[dict[str, Any]]) -> dict[str, Any]:
    trades = sum(run["trades"] for run in runs)
    wins = sum(run["wins"] for run in runs)
    net = sum(run["net_pnl"] for run in runs)
    fees = sum(run["fees"] for run in runs)
    return {
        "mode": label,
        "trades": trades,
        "wins": wins,
        "win_rate": (wins / trades * 100) if trades else None,
        "net": net,
        "net_per_trade": net / trades if trades else 0.0,
        "fees": fees,
        "max_drawdown_pct": max((run["max_drawdown_pct"] for run in runs), default=0.0),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=float, default=30.0, help="recent window in days")
    parser.add_argument("--interval", default="both", choices=["15m", "1h", "both"])
    parser.add_argument("--rule", default="both", choices=[*RULES, "both"])
    parser.add_argument("--coins", default="", help="override the frozen basket")
    parser.add_argument("--json", default="", help="write full results here")
    args = parser.parse_args(argv)

    intervals = ("15m", "1h") if args.interval == "both" else (args.interval,)
    rules = list(RULES) if args.rule == "both" else [args.rule]
    coins = tuple(
        coin.strip().upper() for coin in args.coins.split(",") if coin.strip()
    ) or DEX_LIQUID_BASKET
    market = HyperliquidMarket()
    datasets, errors = fetch(market, coins, intervals, args.days)
    for error in errors:
        print(f"skip {error}", file=sys.stderr)

    usable = [interval for interval in intervals if datasets[interval]]
    if not usable:
        print("no usable candle history", file=sys.stderr)
        return 1

    print(
        f"stand-aside backtest · fixed basket {', '.join(coins)} · "
        f"last {args.days:.0f} days · fee {FEE_BPS} bps/side · "
        f"{MAX_LEVERAGE:.0f}x notional cap"
    )
    print(
        "agent reviews every 4h with only past candles; each coin is its own "
        "$10k account\n"
    )
    payload: dict[str, Any] = {
        "basket": list(coins),
        "days": args.days,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "intervals": {},
    }
    header = (
        f"{'interval':<9}{'rule':<9}{'mode':<17}{'trades':>7}{'win%':>6}"
        f"{'net$':>10}{'net/tr$':>10}{'fees$':>9}{'maxDD%':>8}"
    )
    for interval in usable:
        aligned = align(datasets[interval])
        if not aligned:
            print(f"skip {interval}: no shared timestamps", file=sys.stderr)
            continue
        bars = min(len(rows) for rows in aligned.values())
        directions, gates, meta = agent_picks(aligned, interval)
        payload["intervals"][interval] = {"agent": meta, "rules": {}}
        print(f"\n{len(aligned)} coins · {bars} shared {interval} bars · "
              f"{meta['reviews']} agent reviews · {meta['switches']} switches · "
              f"{meta['flat_bars']} flat bars")
        print(header)
        print("-" * len(header))
        for rule_name in rules:
            rule = RULES[rule_name]
            results: dict[str, dict[str, Any]] = {}
            for mode in ("always EMA", "always breakout", "stand-aside agent"):
                runs = []
                for coin in aligned:
                    if mode == "stand-aside agent":
                        run = simulate(
                            aligned[coin],
                            "ema",
                            "normal",
                            rule=rule,
                            directions=directions[coin],
                            entry_gate=gates[coin],
                        )
                    else:
                        run = simulate(
                            aligned[coin],
                            "ema" if mode == "always EMA" else "breakout",
                            "normal",
                            rule=rule,
                        )
                    runs.append(run)
                summary = summarise(mode, runs)
                results[mode] = summary
                win_rate = "—" if summary["win_rate"] is None else f"{summary['win_rate']:.0f}"
                print(
                    f"{interval:<9}{rule_name:<9}{mode:<17}{summary['trades']:>7}"
                    f"{win_rate:>6}{summary['net']:>10.2f}"
                    f"{summary['net_per_trade']:>10.2f}{summary['fees']:>9.2f}"
                    f"{summary['max_drawdown_pct']:>8.2f}"
                )
            agent = results["stand-aside agent"]
            payload["intervals"][interval]["rules"][rule_name] = {
                "rule": rule,
                "label": rule_label({**DEFAULT_RULE, **rule}),
                "results": results,
                "agent_vs_ema": agent["net"] - results["always EMA"]["net"],
                "agent_vs_breakout": agent["net"] - results["always breakout"]["net"],
            }
            print(
                f"{'':<18}{'':<9}{'agent − EMA':<17}{'':>7}{'':>6}"
                f"{agent['net'] - results['always EMA']['net']:>10.2f}"
                f"{'':>10}{'':>9}{'':>8}"
            )
            print(
                f"{'':<18}{'':<9}{'agent − breakout':<17}{'':>7}{'':>6}"
                f"{agent['net'] - results['always breakout']['net']:>10.2f}"
                f"{'':>10}{'':>9}{'':>8}"
            )
            print("-" * len(header))

    if args.json:
        path = Path(args.json)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(f"\njson: {path}")
    print(
        "\nnote: stand-aside only changes when new entries are allowed; every "
        "mode shares the same bracket, fee and sizing. A 30-day window on eight "
        "coins is a small sample, so prefer a result that holds on both 15m and "
        "1h. No live desk setting was changed."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
