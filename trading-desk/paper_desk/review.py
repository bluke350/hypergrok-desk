"""Forward-review math shared by ``tools/forward_review.py`` and the server.

The report rebuilds closed round trips from the paper fill ledger. The
headline verdict counts only entries tagged ``meta.profile = "new"`` by the
auto desk, so DEX, major and manual fills cannot flatter the NEW-rule sample.
A separate breakdown summarizes every closed trade by profile and by coin,
so the coins the desk actually trades are visible without changing the
NEW-rule verdict.

Read-only: no exchange writes and no key access.
"""

from __future__ import annotations

import datetime as dt
from collections import Counter
from typing import Any

STARTING_EQUITY = 100.0
BASELINES: dict[str, dict[str, Any]] = {
    "late": {
        "label": "XTEN 15m days 15-45 · normal",
        "trades": 70,
        "win_rate": 27.0,
        "net": -934.79,
        "fees": 307.10,
        "max_drawdown_pct": 13.56,
        "source": "research/new-listings-backtest-2026-12-10.md",
    },
    "early": {
        "label": "XTEN 15m days 0-14 · normal",
        "trades": 28,
        "win_rate": 43.0,
        "net": 125.91,
        "fees": 128.68,
        "max_drawdown_pct": 3.38,
        "source": "research/new-listings-backtest-2026-12-10.md",
    },
}


def _moment(value: Any) -> dt.datetime:
    return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def timestamp(value: Any) -> float:
    return _moment(value).timestamp()


def _new_position(
    fill: dict[str, Any], signed: float, price: float, fee: float, meta: dict[str, Any]
) -> dict[str, Any]:
    return {
        "signed": signed,
        "entry": price,
        "entry_ts": fill.get("ts"),
        "entry_fee": fee,
        "meta": dict(meta),
    }


def closed_trades(fills: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rebuild closed round trips from the paper fill ledger.

    A fill can close part of a position, reduce it, or flip it; the entry fee
    and exit fee are split by quantity so a partial fill does not distort the
    trade's net.
    """
    positions: dict[str, dict[str, Any]] = {}
    trades: list[dict[str, Any]] = []
    for fill in sorted(fills, key=lambda row: str(row.get("ts") or "")):
        coin = fill.get("coin")
        qty = float(fill.get("size") or 0)
        price = float(fill.get("price") or 0)
        if not coin or qty <= 0 or price <= 0:
            continue
        fee = float(fill.get("fee") or 0)
        signed = qty if fill.get("side") == "buy" else -qty
        meta = fill.get("meta") if isinstance(fill.get("meta"), dict) else {}
        position = positions.get(coin)

        if position is None:
            positions[coin] = _new_position(fill, signed, price, fee, meta)
            continue

        old_signed = float(position["signed"])
        if (signed > 0) == (old_signed > 0):
            total = old_signed + signed
            position["entry"] = (
                (float(position["entry"]) * abs(old_signed) + price * abs(signed))
                / abs(total)
                if total
                else price
            )
            position["signed"] = total
            position["entry_fee"] = float(position["entry_fee"]) + fee
            if meta:
                position["meta"] = dict(meta)
            continue

        close_qty = min(qty, abs(old_signed))
        stored = float(fill.get("realized_pnl") or 0)
        if old_signed > 0:
            gross = stored if abs(stored) > 1e-9 else (price - float(position["entry"])) * close_qty
        else:
            gross = stored if abs(stored) > 1e-9 else (float(position["entry"]) - price) * close_qty
        exit_fee = fee * (close_qty / qty)
        entry_fee = (
            float(position["entry_fee"]) * (close_qty / abs(old_signed)) if old_signed else 0.0
        )
        trades.append(
            {
                "coin": coin,
                "side": "long" if old_signed > 0 else "short",
                "entry_ts": position["entry_ts"],
                "exit_ts": fill.get("ts"),
                "entry": float(position["entry"]),
                "exit": price,
                "qty": close_qty,
                "gross": gross,
                "entry_fee": entry_fee,
                "exit_fee": exit_fee,
                "net": gross - entry_fee - exit_fee,
                "reason": fill.get("kind"),
                "profile": position["meta"].get("profile"),
                "strategy": position["meta"].get("strategy"),
            }
        )

        new_signed = old_signed + signed
        position["entry_fee"] = float(position["entry_fee"]) - entry_fee
        if abs(new_signed) <= 1e-12:
            positions.pop(coin, None)
        elif (new_signed > 0) != (old_signed > 0):
            # The fill closed the old position and opened the remainder the
            # other way; the unfilled fee belongs to the new position.
            positions[coin] = _new_position(fill, new_signed, price, fee - exit_fee, meta)
        else:
            position["signed"] = new_signed

    return trades


def summarize(trades: list[dict[str, Any]], equity: float) -> dict[str, Any]:
    wins = [trade for trade in trades if trade["net"] > 0]
    losses = [trade for trade in trades if trade["net"] < 0]
    gross = sum(trade["gross"] for trade in trades)
    fees = sum(trade["entry_fee"] + trade["exit_fee"] for trade in trades)
    net = sum(trade["net"] for trade in trades)
    cumulative = 0.0
    peak = 0.0
    max_drawdown = 0.0
    for trade in sorted(trades, key=lambda row: str(row.get("exit_ts") or "")):
        cumulative += trade["net"]
        peak = max(peak, cumulative)
        max_drawdown = max(max_drawdown, peak - cumulative)
    win_pnl = sum(trade["net"] for trade in wins)
    loss_pnl = abs(sum(trade["net"] for trade in losses))
    return {
        "trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": len(wins) / len(trades) * 100 if trades else None,
        "gross": gross,
        "fees": fees,
        "net": net,
        "avg_net": net / len(trades) if trades else None,
        "profit_factor": (win_pnl / loss_pnl) if loss_pnl else None,
        "max_drawdown": max_drawdown,
        "max_drawdown_pct": (max_drawdown / equity * 100) if equity > 0 else None,
        "reasons": dict(Counter(str(trade.get("reason")) for trade in trades)),
        "strategies": dict(
            Counter(str(trade.get("strategy") or "unknown") for trade in trades)
        ),
    }


def baseline_view(name: str, trades: int, equity: float) -> dict[str, Any]:
    base = dict(BASELINES[name])
    base["avg_per_trade"] = base["net"] / base["trades"] if base["trades"] else 0.0
    scale = equity / STARTING_EQUITY if equity > 0 else 1.0
    base["scale"] = scale
    base["expected_at_sample"] = base["avg_per_trade"] * scale * trades
    return base


def new_trades(fills: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Closed round trips whose entry fill was tagged by the NEW auto profile."""
    return [trade for trade in closed_trades(fills) if trade.get("profile") == "new"]


def _profile_label(trade: dict[str, Any]) -> str:
    profile = trade.get("profile")
    return str(profile) if profile else "untagged"


def _group_summaries(
    trades: list[dict[str, Any]], equity: float, key
) -> dict[str, Any]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for trade in trades:
        groups.setdefault(str(key(trade)), []).append(trade)
    return {
        name: summarize(rows, equity) for name, rows in sorted(groups.items())
    }


def breakdown(trades: list[dict[str, Any]], equity: float) -> dict[str, Any]:
    """Summarize every closed trade overall, by profile and by coin.

    This sits beside the NEW-rule verdict: it covers DEX, major, copy and
    untagged/manual trades too, so a narrow NEW-only sample cannot hide
    what the rest of the desk is doing. Untagged entries are grouped under
    ``"untagged"`` rather than dropped.
    """
    return {
        "overall": summarize(trades, equity),
        "by_profile": _group_summaries(trades, equity, _profile_label),
        "by_coin": _group_summaries(
            trades, equity, lambda trade: str(trade.get("coin") or "unknown")
        ),
        "by_strategy": _group_summaries(
            trades,
            equity,
            lambda trade: str(trade.get("strategy") or "unknown"),
        ),
    }


def snapshot(
    fills: list[dict[str, Any]],
    *,
    equity: float = STARTING_EQUITY,
    baseline_names: tuple[str, ...] = ("late", "early"),
    min_trades: int = 20,
) -> dict[str, Any]:
    """Return a JSON-safe forward-review snapshot for the UI and the CLI.

    ``summary``/``baseline``/``verdict``/``trades`` stay NEW-only (the XTEN
    day 15-45 comparison); ``breakdown`` covers all closed trades.
    """
    all_trades = closed_trades(fills)
    trades = [trade for trade in all_trades if trade.get("profile") == "new"]
    summary = summarize(trades, equity)
    baselines = {
        name: baseline_view(name, len(trades), equity) for name in baseline_names
    }
    primary = baselines.get("late") or baseline_view("late", len(trades), equity)
    expected = primary["expected_at_sample"] if trades else 0.0
    delta = summary["net"] - expected
    if len(trades) < min_trades:
        verdict = "insufficient_sample"
    else:
        verdict = "ahead" if delta > 0 else "behind"
    return {
        "summary": summary,
        "baselines": baselines,
        "baseline": primary,
        "expected": expected,
        "delta": delta,
        "min_trades": min_trades,
        "verdict": verdict,
        "trades": trades,
        "breakdown": breakdown(all_trades, equity),
    }
