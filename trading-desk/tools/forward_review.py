#!/usr/bin/env python3
"""Compare closed NEW-rule paper trades with the XTEN backtest baseline.

The auto desk tags every entry it places with ``meta.profile`` so this report
can tell NEW-rule trades apart from DEX, majors and manual trades. Trades are
rebuilt from the paper fill ledger as round trips; the net figure includes both
the entry and exit fee.

The comparison baseline is the tuned rule's out-of-sample window from
``research/new-listings-backtest-2026-12-10.md``: XTEN 15m, days 15-45 after
listing, normal sizing. That window lost money, so forward results should be
judged against it rather than against the first-14-day fit.

Read-only: this tool never places an order and never reads a key.

Usage:
    python3 tools/forward_review.py
    python3 tools/forward_review.py --baseline both --json .tmp/forward.json
    python3 tools/forward_review.py --legacy-since 2026-12-10T15:30:00Z
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from paper_desk.review import (  # noqa: E402
    STARTING_EQUITY,
    baseline_view,
    breakdown,
    closed_trades,
    summarize,
    timestamp,
)


def _print_group(title: str, groups: dict[str, Any]) -> None:
    print(title)
    if not groups:
        print("  (none)")
        return
    for name in sorted(groups, key=lambda key: -groups[key].get("trades", 0)):
        row = groups[name]
        win = row.get("win_rate")
        win_text = f"{win:.0f}% wins" if win is not None else "no wins yet"
        print(
            f"  {name:<12} {row['trades']:>3} trades · {win_text:<10} · "
            f"net ${row['net']:+,.2f} · avg ${row['avg_net']:+,.2f}/trade"
            if row.get("avg_net") is not None
            else f"  {name:<12} {row['trades']:>3} trades · {win_text} · net ${row['net']:+,.2f}"
        )


def print_report(
    state: dict[str, Any],
    new_trades: list[dict[str, Any]],
    all_trades: list[dict[str, Any]],
    open_new: list[dict[str, Any]],
    baseline_names: list[str],
    args: argparse.Namespace,
) -> None:
    auto = state.get("auto") or {}
    curve = state.get("equity_curve") or []
    equity = float(curve[-1].get("v") or STARTING_EQUITY) if curve else STARTING_EQUITY
    summary = summarize(new_trades, equity)

    print("Forward review · paper desk")
    print(
        "auto: "
        f"{auto.get('coin', '?')} · {auto.get('strategy', '?')} · "
        f"{auto.get('interval', '?')} · {auto.get('sizing', '?')} · "
        f"enabled={bool(auto.get('enabled'))} · paused={auto.get('paused_reason') or 'no'}"
    )
    print(f"equity: ${equity:,.2f} · state: {args.state}")
    print()
    if not summary["trades"]:
        print("closed NEW-rule trades: 0")
        print(
            "tagging: entries placed after this build carry meta.profile='new'; "
            "the desk needs a restart and a new entry before this count grows."
        )
        if args.legacy_since:
            print(
                f"legacy window: no untagged NEW-universe round trips since {args.legacy_since}"
            )
        print()
    else:
        win_rate = summary["win_rate"] or 0.0
        print(
            f"closed NEW-rule trades: {summary['trades']} "
            f"({summary['wins']} wins / {summary['losses']} losses · {win_rate:.0f}%)"
        )
        print(
            f"gross ${summary['gross']:,.2f} · fees ${summary['fees']:,.2f} · "
            f"net ${summary['net']:,.2f} · avg ${summary['avg_net']:,.2f}/trade"
        )
        profit_factor = summary["profit_factor"]
        print(
            f"max drawdown ${summary['max_drawdown']:,.2f} "
            f"({summary['max_drawdown_pct']:.2f}% of current equity) · "
            f"profit factor {profit_factor:.2f}" if profit_factor else
            f"max drawdown ${summary['max_drawdown']:,.2f} "
            f"({summary['max_drawdown_pct']:.2f}% of current equity) · "
            "profit factor n/a"
        )
        print(f"exits: {summary['reasons']}")
        print(f"strategies: {summary['strategies']}")
        print()
        print(f"{'entry':<20}{'exit':<20}{'coin':<8}{'side':<7}{'net $':>10}{'reason':<14}")
        print("-" * 79)
        for trade in sorted(new_trades, key=lambda row: str(row.get("exit_ts") or "")):
            print(
                f"{str(trade['entry_ts'])[:19]:<20}{str(trade['exit_ts'])[:19]:<20}"
                f"{trade['coin']:<8}{trade['side']:<7}{trade['net']:>10.2f}"
                f"{str(trade.get('reason')):<14}"
            )
        print()

    if open_new:
        for position in open_new:
            print(
                f"open NEW-rule position: {position['coin']} {position['side']} "
                f"since {position['entry_ts']} at {position['entry']:.6g}"
            )
        print()

    for name in baseline_names:
        base = baseline_view(name, summary["trades"], equity)
        print(f"baseline [{name}]: {base['label']}")
        print(
            f"  {base['trades']} trades · {base['win_rate']:.0f}% wins · "
            f"net ${base['net']:,.2f} · ${base['avg_per_trade']:,.2f}/trade · "
            f"{base['max_drawdown_pct']:.2f}% max DD"
        )
        if summary["trades"]:
            expected = base["expected_at_sample"]
            delta = summary["net"] - expected
            print(
                f"  expected at {summary['trades']} trades "
                f"(equity x{base['scale']:.2f}): ${expected:,.2f} · "
                f"observed delta: ${delta:+,.2f}"
            )
        print(f"  source: {base['source']}")
        print()

    if summary["trades"] < args.min_trades:
        print(
            f"verdict (NEW rule only): INSUFFICIENT SAMPLE — {summary['trades']} closed trade(s), "
            f"need {args.min_trades}. Do not judge the NEW rule on this yet."
        )
    else:
        base = baseline_view("late", summary["trades"], equity)
        delta = summary["net"] - base["expected_at_sample"]
        direction = "better" if delta > 0 else "worse"
        print(
            f"verdict (NEW rule only): {summary['trades']} closed trades vs the late-window baseline; "
            f"observed net is ${delta:+,.2f} {direction} than expected."
        )
    print()
    wide = breakdown(all_trades, equity)
    overall = wide["overall"]
    win = overall.get("win_rate")
    print("All closed trades (every profile and coin):")
    print(
        f"  overall: {overall['trades']} trades · "
        f"{f'{win:.0f}% wins' if win is not None else 'no wins yet'} · "
        f"net ${overall['net']:+,.2f} · fees ${overall['fees']:,.2f}"
    )
    _print_group("  by profile:", wide["by_profile"])
    _print_group("  by coin:", wide["by_coin"])
    _print_group("  by strategy:", wide["by_strategy"])
    print("  Note: only the NEW-rule verdict above uses the XTEN baseline.")
    print("  The breakdown has no baseline; it shows what each group did.")
    if args.legacy_since:
        print(
            f"legacy inclusion: untagged entries since {args.legacy_since} on "
            "NEW-universe coins are counted as NEW-rule trades."
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--state",
        default=str(Path(__file__).resolve().parent.parent / "data" / "paper-state.json"),
        help="paper state JSON path",
    )
    parser.add_argument(
        "--ages",
        default=str(Path(__file__).resolve().parent.parent / "data" / "listing-ages.json"),
        help="listing-age cache used to recognize NEW-universe coins",
    )
    parser.add_argument(
        "--baseline",
        choices=["late", "early", "both"],
        default="late",
        help="backtest window to compare against (default: late out-of-sample)",
    )
    parser.add_argument(
        "--min-trades",
        type=int,
        default=20,
        help="closed trades needed before the report gives a verdict",
    )
    parser.add_argument(
        "--legacy-since",
        default="",
        help=(
            "also count untagged round trips opened after this ISO time on "
            "coins still inside the 60-day NEW window"
        ),
    )
    parser.add_argument("--json", default="", help="write the full result JSON here")
    args = parser.parse_args(argv)

    state_path = Path(args.state)
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"cannot read paper state {state_path}: {exc}", file=sys.stderr)
        return 1

    ages: dict[str, float] = {}
    try:
        age_payload = json.loads(Path(args.ages).read_text(encoding="utf-8"))
        raw_ages = age_payload.get("ages") if isinstance(age_payload, dict) else None
        if isinstance(raw_ages, dict):
            ages = {
                str(coin): float(age)
                for coin, age in raw_ages.items()
                if isinstance(age, (int, float))
            }
    except (OSError, json.JSONDecodeError):
        pass

    legacy_since = timestamp(args.legacy_since) if args.legacy_since else None
    all_trades = closed_trades(state.get("fills") or [])
    new_trades: list[dict[str, Any]] = []
    for trade in all_trades:
        profile = trade.get("profile")
        if profile == "new":
            new_trades.append(trade)
        elif (
            profile is None
            and legacy_since is not None
            and trade.get("entry_ts")
            and timestamp(trade["entry_ts"]) >= legacy_since
            and ages.get(str(trade["coin"]), 10**9) <= 60.0
        ):
            new_trades.append({**trade, "profile": "new (legacy)"})

    open_new: list[dict[str, Any]] = []
    positions = state.get("positions") or {}
    for coin, position in positions.items():
        # Positions do not carry entry metadata, so an open NEW-rule position
        # is only shown when its entry fill was tagged. Match `opened_at` when
        # present so an older tagged trade on the same coin cannot be picked.
        opened_at = position.get("opened_at") if isinstance(position, dict) else None
        for fill in reversed(state.get("fills") or []):
            if (
                fill.get("coin") != coin
                or fill.get("side") != ("buy" if float(position.get("size") or 0) > 0 else "sell")
                or not isinstance(fill.get("meta"), dict)
                or fill["meta"].get("profile") != "new"
            ):
                continue
            if opened_at and fill.get("ts"):
                try:
                    if abs(timestamp(fill["ts"]) - timestamp(opened_at)) > 5:
                        continue
                except (TypeError, ValueError):
                    pass
            open_new.append(
                {
                    "coin": coin,
                    "side": "long" if float(position.get("size") or 0) > 0 else "short",
                    "entry_ts": fill.get("ts"),
                    "entry": float(position.get("entry") or 0),
                }
            )
            break

    baseline_names = ["late", "early"] if args.baseline == "both" else [args.baseline]
    print_report(state, new_trades, all_trades, open_new, baseline_names, args)

    if args.json:
        curve = state.get("equity_curve") or []
        equity = float(curve[-1].get("v") or STARTING_EQUITY) if curve else STARTING_EQUITY
        payload = {
            "auto": state.get("auto") or {},
            "equity": equity,
            "summary": summarize(new_trades, equity),
            "baselines": {
                name: baseline_view(name, len(new_trades), equity)
                for name in baseline_names
            },
            "trades": new_trades,
            "all_trades": all_trades,
            "breakdown": breakdown(all_trades, equity),
            "open_new": open_new,
        }
        Path(args.json).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(f"\njson: {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
