#!/usr/bin/env python3
"""Backtest the DEX mover profile on a fixed liquid basket.

The live DEX universe changes every scan, so a backtest of "whatever is moving"
cannot be reproduced. This tool freezes a basket of the eight most liquid
non-major perps at the 2026-12-10 snapshot and compares four rules on recent
public candles:

  * the live DEX rule: 50 bps stop / 100 bps target, no confirmation or hold
  * the same rule with the wider 100/200 bracket
  * the live bracket with the NEW turnover controls (3-bar entry/exit, 36-bar
    hold and cooldown)
  * the full NEW tuned rule: 100/200 with those turnover controls

The desk holds one position at a time; this tool simulates each coin as its own
$10k account so the rules can be compared. Aggregate net is therefore a rule
comparison, not a portfolio return. Historical L2 depth is not public, so the
depth cap is not modeled. No key and no exchange write.

Usage:
    python3 tools/backtest_dex_movers.py
    python3 tools/backtest_dex_movers.py --days 30 --interval both
    python3 tools/backtest_dex_movers.py --json .tmp/dex-basket.json
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from backtest_new_listings import evaluate, rule_label  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from paper_desk.engine import FEE_BPS, MAX_LEVERAGE  # noqa: E402
from paper_desk.market import HyperliquidMarket, MarketError  # noqa: E402

DAY_MS = 86_400_000
# Frozen at 2026-12-10: top non-major perps by 24h volume that pass the DEX
# volume/leverage filter. Do not replace this after seeing the results.
DEX_LIQUID_BASKET = ("ZEC", "NEAR", "XRP", "ENA", "LIT", "XMR", "PONS", "VVV")
RULES: dict[str, dict[str, float]] = {
    "dex live 50/100 raw": {
        "stop_bps": 50.0,
        "take_bps": 100.0,
        "confirm": 1,
        "exit_confirm": 1,
        "min_hold": 0,
        "cooldown": 0,
    },
    "widen 100/200 raw": {
        "stop_bps": 100.0,
        "take_bps": 200.0,
        "confirm": 1,
        "exit_confirm": 1,
        "min_hold": 0,
        "cooldown": 0,
    },
    "50/100 + NEW turnover": {
        "stop_bps": 50.0,
        "take_bps": 100.0,
        "confirm": 3,
        "exit_confirm": 3,
        "min_hold": 36,
        "cooldown": 36,
    },
    "NEW tuned 100/200 cf3": {
        "stop_bps": 100.0,
        "take_bps": 200.0,
        "confirm": 3,
        "exit_confirm": 3,
        "min_hold": 36,
        "cooldown": 36,
    },
}


def fetch(
    market: HyperliquidMarket,
    coins: tuple[str, ...],
    intervals: tuple[str, ...],
    days: float,
) -> tuple[dict[str, list[tuple[str, float, list[dict[str, Any]]]]], list[str]]:
    """Fetch recent candles once per coin/interval with pacing for the public API."""
    end = int(time.time() * 1000)
    start = end - int(days * DAY_MS)
    datasets: dict[str, list[tuple[str, float, list[dict[str, Any]]]]] = {
        interval: [] for interval in intervals
    }
    errors: list[str] = []
    for coin in coins:
        for interval in intervals:
            try:
                candles = market.candles_between(coin, interval, start, end)
            except MarketError as exc:
                errors.append(f"{coin} {interval}: {exc}")
                continue
            if len(candles) < 50:
                errors.append(f"{coin} {interval}: only {len(candles)} candles")
                continue
            datasets[interval].append((coin, 0.0, candles))
            time.sleep(0.8)
    return datasets, errors


def slim(result: dict[str, Any]) -> dict[str, Any]:
    """Drop the equity curves so the JSON stays readable."""
    runs = []
    for row in result["runs"]:
        sizes = {}
        for sizing, run in row["runs"].items():
            sizes[sizing] = {
                key: value
                for key, value in run.items()
                if key not in {"curve", "detail"}
            }
        runs.append({**row, "runs": sizes})
    return {**result, "runs": runs}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=float, default=30.0, help="recent window in days")
    parser.add_argument(
        "--interval",
        default="both",
        choices=["15m", "1h", "both"],
        help="candle interval(s) to test",
    )
    parser.add_argument("--coins", default="", help="override the frozen basket")
    parser.add_argument("--json", default="", help="write full results here")
    args = parser.parse_args(argv)

    intervals = ("15m", "1h") if args.interval == "both" else (args.interval,)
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
        f"DEX mover backtest · fixed basket {', '.join(coins)} · "
        f"last {args.days:.0f} days · fee {FEE_BPS} bps/side · "
        f"{MAX_LEVERAGE:.0f}x notional cap"
    )
    print(
        "each coin is simulated as its own $10k account; the desk itself holds "
        "one position at a time\n"
    )
    header = (
        f"{'interval':<9}{'rule':<26}{'trades':>7}{'win%':>6}{'net$':>11}"
        f"{'net/trade$':>12}{'fees$':>9}{'maxDD%':>8}"
    )
    print(header)
    print("-" * len(header))
    payload: dict[str, Any] = {
        "basket": list(coins),
        "days": args.days,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "intervals": {},
    }
    for interval in usable:
        payload["intervals"][interval] = {}
        for label, rule in RULES.items():
            result = evaluate(datasets[interval], "ema", rule)
            normal = result["totals"]["normal"]
            trades = int(normal["trades"])
            win_rate = (
                f"{normal['wins'] / trades * 100:.0f}" if trades else "—"
            )
            per_trade = normal["net"] / trades if trades else 0.0
            print(
                f"{interval:<9}{label:<26}{trades:>7}{win_rate:>6}"
                f"{normal['net']:>11.2f}{per_trade:>12.2f}"
                f"{normal['fees']:>9.2f}{normal['max_drawdown_pct']:>8.2f}"
            )
            payload["intervals"][interval][label] = {
                "rule": rule,
                "label": rule_label(rule),
                "totals": result["totals"],
                "runs": slim(result)["runs"],
            }
        print("-" * len(header))

    if args.json:
        path = Path(args.json)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(f"\njson: {path}")
    print(
        "\nnote: no DEX setting was changed. A basket of eight coins over one "
        "month is still a small sample; prefer the rule that holds on both "
        "15m and 1h and keep the live paper record as the final check."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
