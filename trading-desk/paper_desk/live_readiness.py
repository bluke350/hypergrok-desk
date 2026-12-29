"""Automated paper-to-live readiness gates.

This module is FAIL-CLOSED. It never enables live trading, never touches
keys/exchange, and never claims profitability. It only reports whether the
paper evidence clears explicit gates for considering a tiny live rehearsal
($20 cap) — which still requires human-owned exchange setup outside this repo.
"""
from __future__ import annotations

import datetime as dt
from typing import Any

TARGET_LIVE_USD = 20.0
MIN_CLOSED_TRADES = 50
MIN_DAYS = 14
MIN_PROFIT_FACTOR = 1.2
MAX_DRAWDOWN_PCT = 10.0
MAX_FEE_DRAG_RATIO = 0.40  # fees / gross_profit
MIN_JOURNAL_DAYS = 7


def _parse_iso(v: object) -> dt.datetime | None:
    if not v:
        return None
    try:
        return dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except Exception:
        return None


def _profit_metrics(fills: list[dict[str, Any]], equity_curve: list[dict[str, Any]], starting_equity: float) -> dict[str, Any]:
    closes = [f for f in fills if f.get("kind") in {"auto_flip", "stop_loss", "take_profit", "copy_exit", "manual", "close"}]
    realized = sum(float(f.get("realized_pnl") or 0) for f in closes)
    fees = sum(float(f.get("fee") or 0) for f in fills)
    wins = [f for f in closes if float(f.get("realized_pnl") or 0) > 0]
    losses = [f for f in closes if float(f.get("realized_pnl") or 0) < 0]
    gross_profit = sum(float(f.get("realized_pnl") or 0) for f in wins)
    gross_loss = abs(sum(float(f.get("realized_pnl") or 0) for f in losses))
    net = realized - fees
    pf = (gross_profit / gross_loss) if gross_loss > 0 else (None if gross_profit == 0 else 999.0)
    expectancy = (net / len(closes)) if closes else None
    # drawdown
    peak = float(starting_equity or 0)
    max_dd = 0.0
    for pt in equity_curve or []:
        e = float((pt or {}).get("equity") or (pt or {}).get("v") or 0)
        if e > peak:
            peak = e
        if peak > 0:
            max_dd = max(max_dd, (peak - e) / peak * 100)
    # span days
    ts = []
    for f in closes:
        t = _parse_iso(f.get("ts"))
        if t:
            ts.append(t)
    span_days = ((max(ts) - min(ts)).total_seconds() / 86400) if len(ts) >= 2 else 0.0
    return {
        "closed_trades": len(closes),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round((len(wins) / len(closes) * 100) if closes else 0.0, 2),
        "realized_pnl": round(realized, 4),
        "fees_total": round(fees, 4),
        "net_after_fees": round(net, 4),
        "gross_profit": round(gross_profit, 4),
        "gross_loss": round(gross_loss, 4),
        "profit_factor": round(pf, 3) if pf is not None else None,
        "expectancy_per_trade": round(expectancy, 4) if expectancy is not None else None,
        "max_drawdown_pct": round(max_dd, 3),
        "span_days": round(span_days, 2),
    }


def evaluate(state: dict[str, Any]) -> dict[str, Any]:
    account = state.get("account") or {}
    auto = state.get("auto") or {}
    fills = state.get("fills") or []
    curve = state.get("equity_curve") or []
    journal = state.get("journal") or []
    forward = state.get("forward_review") or {}
    feed = state.get("feed_health") or {}
    grok = state.get("grok_tuner") or {}
    m = _profit_metrics(fills, curve, float(account.get("starting_equity") or 0))

    gates = []
    def gate(name: str, ok: bool, value: Any, target: Any, detail: str):
        gates.append({"name": name, "ok": bool(ok), "value": value, "target": target, "detail": detail})

    gate("sample_closed_trades", m["closed_trades"] >= MIN_CLOSED_TRADES, m["closed_trades"], f">={MIN_CLOSED_TRADES}", "Closed paper trades before considering live.")
    gate("sample_days", m["span_days"] >= MIN_DAYS, m["span_days"], f">={MIN_DAYS}", "Calendar span to avoid one-regime fluke.")
    gate("net_after_fees_positive", m["net_after_fees"] > 0, m["net_after_fees"], ">0", "Realized PnL minus fees must be positive.")
    gate("expectancy_positive", (m["expectancy_per_trade"] or 0) > 0, m["expectancy_per_trade"], ">0", "Average net per closed trade must be positive.")
    gate("profit_factor", (m["profit_factor"] or 0) >= MIN_PROFIT_FACTOR, m["profit_factor"], f">={MIN_PROFIT_FACTOR}", "Gross profit / gross loss after wins/losses.")
    gate("max_drawdown", m["max_drawdown_pct"] <= MAX_DRAWDOWN_PCT, m["max_drawdown_pct"], f"<={MAX_DRAWDOWN_PCT}%", "Peak-to-trough equity drawdown.")
    fee_drag_ok = True
    if m["gross_profit"] > 0:
        fee_drag_ok = (m["fees_total"] / m["gross_profit"]) <= MAX_FEE_DRAG_RATIO
    elif m["closed_trades"] > 0:
        fee_drag_ok = m["net_after_fees"] > 0
    gate("fee_drag", fee_drag_ok, round((m["fees_total"] / m["gross_profit"]) if m["gross_profit"] > 0 else 0, 3), f"<={MAX_FEE_DRAG_RATIO} of gross_profit", "Fees must not eat the edge.")
    gate("no_pause", not auto.get("paused_reason"), auto.get("paused_reason"), "none", "Auto must not be paused by drawdown/error.")
    gate("auto_healthy", bool(auto.get("enabled")) and not auto.get("last_error"), {"enabled": auto.get("enabled"), "last_error": auto.get("last_error")}, "enabled+no_error", "Auto loop running cleanly.")
    gate("feed_healthy", bool(feed.get("ok", True)) and not feed.get("stalled"), {"ok": feed.get("ok"), "stalled": feed.get("stalled")}, "ok+not_stalled", "Market data feed healthy.")
    fverdict = str(forward.get("verdict") or "unknown")
    gate("forward_review", fverdict not in {"insufficient_sample", "behind"}, fverdict, "not insufficient/behind", "Forward/out-of-sample review must support the sleeve.")
    gate("journal_days", len(journal) >= MIN_JOURNAL_DAYS, len(journal), f">={MIN_JOURNAL_DAYS}", "Daily journal coverage.")
    gate("copy_sleeve_off_for_live_rehearsal", not bool(auto.get("copy_enabled")), bool(auto.get("copy_enabled")), "false", "Copy sleeve adds external dependency; keep off for first live rehearsal.")

    passed = sum(1 for g_ in gates if g_["ok"])
    total = len(gates)
    all_ok = passed == total
    # Hard block: live execution path does not exist in this repo.
    live_execution_enabled = False

    next_actions = []
    for g_ in gates:
        if g_["ok"]:
            continue
        n = g_["name"]
        if n == "sample_closed_trades":
            next_actions.append(f"Collect more paper closes ({m['closed_trades']}/{MIN_CLOSED_TRADES}). Do not reset history.")
        elif n == "sample_days":
            next_actions.append(f"Run paper longer ({m['span_days']}/{MIN_DAYS} days span).")
        elif n == "net_after_fees_positive":
            next_actions.append("Net after fees is negative; keep de-risking (normal/15m/tight DD) and wait for positive expectancy.")
        elif n == "expectancy_positive":
            next_actions.append("Expectancy per trade is non-positive; do not size up or go live.")
        elif n == "profit_factor":
            next_actions.append("Profit factor below target; improve exit/selection or reduce churn before live.")
        elif n == "max_drawdown":
            next_actions.append("Drawdown too high; keep/tighten DD cap and reduce size.")
        elif n == "fee_drag":
            next_actions.append("Fees dominate edge; slow interval / reduce flips.")
        elif n == "no_pause":
            next_actions.append("Auto is paused; review loss cause, then re-enable manually.")
        elif n == "auto_healthy":
            next_actions.append("Fix auto/feed errors and keep auto loop healthy.")
        elif n == "feed_healthy":
            next_actions.append("Resolve feed stall before trusting any result.")
        elif n == "forward_review":
            next_actions.append("Collect forward/OOS evidence; insufficient/behind means not ready.")
        elif n == "journal_days":
            next_actions.append("Accumulate daily journal history.")
        elif n == "copy_sleeve_off_for_live_rehearsal":
            next_actions.append("Disable copy sleeve for first live rehearsal.")
    if all_ok:
        next_actions = ["Paper gates pass. Live execution is STILL disabled in this repo (no exchange key/write path). Only consider a manual, user-owned $20 live rehearsal after separate key/setup + explicit approval."]

    return {
        "ok": True,
        "mode": "paper",
        "live_execution_enabled": live_execution_enabled,
        "live_ready_paper_gates": all_ok,
        "target_live_usd": TARGET_LIVE_USD,
        "passed": passed,
        "total": total,
        "metrics": m,
        "gates": gates,
        "next_actions": next_actions[:8],
        "grok_confidence": grok.get("confidence"),
        "grok_next_check": grok.get("next_check"),
        "disclaimer": "Paper proof only. Passing gates does NOT guarantee profit and does NOT enable live trading. Real $20 live requires user-owned exchange setup/keys and an execution path not present in this repo.",
    }
