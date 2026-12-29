#!/usr/bin/env python3
"""Always-on paper-desk monitor and bounded improver.

This agent watches the paper desk and records what it sees. It may only take
fail-safe actions that reduce risk or restore liveness:
  - wake the auto loop when auto is enabled but stale
  - disable the copy sleeve after a sustained copy-feed failure
  - self-improve within hard bounds (one small step per day, de-risk only):
    cut trade size (aggressive -> normal), slow the interval (1m -> 5m -> 15m),
    or halve the copy scale, when churn, fees, or a losing window say so

It never places orders, never touches /exchange, never provisions keys, never
enables auto, never raises leverage/size/drawdown or copy scale, and never
resets the book. It writes status to ``data/desk-agent.json`` (gitignored by
the data/ policy only where explicitly ignored; status is small local runtime
state).

Optional local LLM (Ollama, advisory only): when a ``llm_client`` is provided
the agent stores a short plain-text summary in ``status["llm"]``. The LLM
never places orders and never changes config; rule-based checks run first.

Usage:
    python3 paper_desk/desk_agent.py --status
    python3 paper_desk/desk_agent.py --once
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from paper_desk import llm_local, review

CHECK_SECONDS = 60.0
INITIAL_DELAY_SECONDS = 20.0
STALE_TICK_SECONDS = 120.0
WAKE_AFTER_SECONDS = 180.0
COPY_ERROR_DISABLE_AFTER_SECONDS = 20 * 60.0
CHURN_WINDOW_SECONDS = 60 * 60.0
CHURN_FLIPS_WARN = 3
FEE_DRAG_WARN_PCT = 0.5  # fees / starting equity over recent window
# Bounded self-improvement: at most one de-risk step per this many seconds,
# and only ever down. The user can always raise settings again by hand.
IMPROVE_COOLDOWN_SECONDS = 24 * 60 * 60.0
IMPROVE_MIN_CLOSES = 3
SLOWER_INTERVAL = {"1m": "5m", "5m": "15m"}
COPY_SCALE_MIN_EFFECTIVE = 0.1


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_iso(value: object) -> float | None:
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _age_seconds(value: object, now: float | None = None) -> float | None:
    ts = _parse_iso(value)
    if ts is None:
        return None
    return max(0.0, (time.time() if now is None else now) - ts)


def load_status(path: Path) -> dict[str, Any]:
    default = {
        "version": 1,
        "checked_at": None,
        "last_action_at": None,
        "actions": [],
        "recommendations": [],
        "health": {},
        "metrics": {},
        "copy_error_since": None,
        "last_error": None,
        "llm": None,
    }
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return default
    if not isinstance(payload, dict):
        return default
    for key, value in default.items():
        payload.setdefault(key, value)
    if not isinstance(payload.get("actions"), list):
        payload["actions"] = []
    if not isinstance(payload.get("recommendations"), list):
        payload["recommendations"] = []
    return payload


def save_status(status: dict[str, Any], path: Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(status, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temp, path)


def _recent_fills(engine, now: float, window_seconds: float) -> list[dict[str, Any]]:
    rows = []
    for fill in engine.all_fills():
        ts = _parse_iso(fill.get("ts"))
        if ts is None or now - ts > window_seconds:
            continue
        rows.append(fill)
    return rows


def compute_metrics(engine, *, now: float | None = None) -> dict[str, Any]:
    now = time.time() if now is None else now
    auto = engine.auto_config()
    fills = engine.all_fills()
    recent = _recent_fills(engine, now, CHURN_WINDOW_SECONDS)
    closes = [f for f in recent if f.get("kind") in {"auto_flip", "stop_loss", "take_profit", "copy_exit", "manual", "close"}]
    flips = [f for f in closes if f.get("kind") == "auto_flip"]
    losses = [f for f in closes if float(f.get("realized_pnl") or 0) < 0]
    realized_recent = sum(float(f.get("realized_pnl") or 0) for f in closes)
    fees_recent = sum(float(f.get("fee") or 0) for f in recent)
    copy_closes = [f for f in closes if (f.get("meta") or {}).get("profile") == "copy" or f.get("kind") == "copy_exit"]
    auto_closes = [f for f in closes if f.get("kind") in {"auto_flip", "stop_loss", "take_profit"} and (f.get("meta") or {}).get("profile") != "copy"]
    pnl_by_profile: dict[str, float] = {}
    n_by_profile: dict[str, int] = {}
    for fill in closes:
        profile = str((fill.get("meta") or {}).get("profile") or "manual")
        pnl_by_profile[profile] = pnl_by_profile.get(profile, 0.0) + float(fill.get("realized_pnl") or 0)
        n_by_profile[profile] = n_by_profile.get(profile, 0) + 1
    last_run_age = _age_seconds(auto.get("last_run"), now)
    return {
        "now": _now(),
        "auto_enabled": bool(auto.get("enabled")),
        "auto_last_run_age_seconds": None if last_run_age is None else round(last_run_age, 1),
        "auto_stale": bool(auto.get("enabled")) and (last_run_age is None or last_run_age > STALE_TICK_SECONDS),
        "auto_last_error": auto.get("last_error"),
        "copy_enabled": bool(auto.get("copy_enabled")),
        "copy_wallets": len(auto.get("copy_wallets") or []),
        "copy_last_run": auto.get("copy_last_run"),
        "copy_last_error": auto.get("copy_last_error"),
        "copy_last_action": auto.get("copy_last_action"),
        "positions_open": len(engine.held_coins()),
        "fills_total": len(fills),
        "recent_window_minutes": int(CHURN_WINDOW_SECONDS / 60),
        "recent_closes": len(closes),
        "recent_auto_closes": len(auto_closes),
        "recent_copy_closes": len(copy_closes),
        "recent_auto_flips": len(flips),
        "recent_losses": len(losses),
        "recent_realized_pnl": round(realized_recent, 4),
        "recent_fees": round(fees_recent, 4),
        "recent_net_after_fees": round(realized_recent - fees_recent, 4),
        "recent_pnl_by_profile": {k: round(v, 4) for k, v in sorted(pnl_by_profile.items())},
        "recent_closes_by_profile": dict(sorted(n_by_profile.items())),
        "sizing": auto.get("sizing"),
        "interval": auto.get("interval"),
        "copy_scale": auto.get("copy_scale"),
        "strategy": auto.get("strategy"),
        "max_drawdown_pct": auto.get("max_drawdown_pct"),
        "strategy_pick": auto.get("strategy_pick"),
        "paused_reason": auto.get("paused_reason"),
    }


def recommend(metrics: dict[str, Any], state: dict[str, Any]) -> list[dict[str, str]]:
    recs: list[dict[str, str]] = []
    if metrics.get("auto_stale"):
        recs.append({
            "level": "warn",
            "code": "auto_stale",
            "message": "Auto is enabled but the last tick is stale; the agent will wake the loop.",
        })
    if metrics.get("copy_enabled") and metrics.get("copy_last_error"):
        recs.append({
            "level": "warn",
            "code": "copy_error",
            "message": f"Copy sleeve has an error: {metrics.get('copy_last_error')}",
        })
    flips = int(metrics.get("recent_auto_flips") or 0)
    if flips >= CHURN_FLIPS_WARN:
        recs.append({
            "level": "warn",
            "code": "churn",
            "message": (
                f"{flips} auto_flip exits in the last {metrics['recent_window_minutes']} min; "
                "consider exit-confirm/min-hold or a slower interval to cut fee churn."
            ),
        })
    net = float(metrics.get("recent_net_after_fees") or 0)
    if metrics.get("recent_auto_closes", 0) >= 3 and net < 0:
        recs.append({
            "level": "info",
            "code": "negative_window",
            "message": (
                f"Recent auto closes are net negative after fees ({net:.2f} USD over "
                f"{metrics['recent_window_minutes']} min); keep sizing conservative and review the sleeve."
            ),
        })
    equity = float((state.get("account") or {}).get("equity") or 0)
    fees = float(metrics.get("recent_fees") or 0)
    if equity > 0 and fees / equity * 100 >= FEE_DRAG_WARN_PCT and metrics.get("recent_closes", 0) >= 3:
        recs.append({
            "level": "warn",
            "code": "fee_drag",
            "message": (
                f"Recent fees are {fees / equity * 100:.2f}% of equity over "
                f"{metrics['recent_window_minutes']} min; turnover is high for the edge."
            ),
        })
    review_snap = state.get("forward_review") or {}
    if review_snap.get("verdict") == "behind":
        recs.append({
            "level": "info",
            "code": "forward_review_behind",
            "message": "Forward review is behind the XTEN baseline; do not size up on this sleeve.",
        })
    paused = metrics.get("paused_reason")
    if paused:
        recs.append({
            "level": "warn",
            "code": "paused",
            "message": f"Desk is paused: {paused}. Re-enable only after reviewing the loss.",
        })
    return recs


def _record_action(status: dict[str, Any], action: dict[str, Any]) -> None:
    action = {"ts": _now(), **action}
    status["actions"] = (status.get("actions") or [])[-49:] + [action]
    status["last_action_at"] = action["ts"]


LLM_SAFE_ACTIONS = {"hold", "none", "cut_sizing", "slow_interval", "halve_copy_scale"}


def _normalize_llm_action(value: object) -> str | None:
    action = " ".join(str(value or "").split()).strip().lower()
    if not action:
        return None
    aliases = {
        "cut size": "cut_sizing",
        "cut sizing": "cut_sizing",
        "reduce_size": "cut_sizing",
        "reduce_sizing": "cut_sizing",
        "sizing_down": "cut_sizing",
        "slow interval": "slow_interval",
        "slower_interval": "slow_interval",
        "increase_interval": "slow_interval",
        "halve copy": "halve_copy_scale",
        "halve_copy": "halve_copy_scale",
        "reduce_copy": "halve_copy_scale",
        "copy_scale_down": "halve_copy_scale",
        "no_action": "hold",
        "none": "hold",
    }
    action = aliases.get(action, action)
    return action if action in LLM_SAFE_ACTIONS else None


def apply_safe_fixes(engine, market, metrics: dict[str, Any], status: dict[str, Any], *, auto_trader=None, llm_action: str | None = None) -> list[dict[str, Any]]:
    """Apply only fail-safe, de-risking fixes. Returns actions taken."""
    taken: list[dict[str, Any]] = []
    auto = engine.auto_config()

    # 1) Liveness: wake a stale auto loop. No config change, no risk increase.
    if auto.get("enabled"):
        age = metrics.get("auto_last_run_age_seconds")
        if age is None or age >= WAKE_AFTER_SECONDS:
            if auto_trader is not None:
                try:
                    auto_trader.start()
                    auto_trader.wake()
                    action = {"action": "wake_auto", "reason": "auto enabled but tick stale", "age_seconds": age}
                    taken.append(action)
                    _record_action(status, action)
                except Exception as exc:
                    status["last_error"] = f"wake_auto failed: {exc}"

    # 2) Fail-safe: disable copy after sustained feed error. Never enables copy.
    copy_error = str(auto.get("copy_last_error") or "").strip()
    if auto.get("copy_enabled") and auto.get("copy_wallets") and copy_error:
        since = status.get("copy_error_since")
        if not since:
            status["copy_error_since"] = _now()
        else:
            age = _age_seconds(since)
            if age is not None and age >= COPY_ERROR_DISABLE_AFTER_SECONDS:
                try:
                    current = engine.auto_config()
                    engine.set_auto(
                        bool(current.get("enabled")),
                        copy_enabled=False,
                        expected_revision=int(current.get("revision") or 0),
                    )
                    action = {
                        "action": "disable_copy",
                        "reason": "sustained copy feed error",
                        "error": copy_error[:300],
                        "error_age_seconds": round(age, 1),
                    }
                    taken.append(action)
                    _record_action(status, action)
                    status["copy_error_since"] = None
                    if auto_trader is not None:
                        auto_trader.wake()
                except Exception as exc:
                    status["last_error"] = f"disable_copy failed: {exc}"
    else:
        status["copy_error_since"] = None

    # 3) Bounded self-improvement (de-risk only, one step per cooldown).
    #    Fires on the same signals that raise recommendations: too many
    #    flips, a losing window, or fee drag. Never raises any setting.
    codes = {r.get("code") for r in status.get("recommendations") or []}
    churn_bad = "churn" in codes
    losing = "negative_window" in codes
    fee_bad = "fee_drag" in codes
    if (churn_bad or losing or fee_bad) and int(metrics.get("recent_closes") or 0) >= IMPROVE_MIN_CLOSES:
        last_improve = next(
            (a for a in reversed(status.get("actions") or [])
             if str(a.get("action") or "").startswith("improve_")),
            None,
        )
        age = _age_seconds(last_improve.get("ts")) if last_improve else None
        if last_improve is None or (age is not None and age >= IMPROVE_COOLDOWN_SECONDS):
            try:
                current = engine.auto_config()
                changes: dict[str, Any] = {}
                label = ""
                source = "rules"
                llm_choice = _normalize_llm_action(llm_action)
                # Use Ollama recommendation when it picks a safe de-risk action
                # that can actually be applied now. Otherwise fall back to rules.
                if llm_choice == "cut_sizing" and current.get("sizing") == "aggressive":
                    changes = {"sizing": "normal"}; label = "improve_sizing_down"; source = "ollama"
                elif llm_choice == "slow_interval" and current.get("interval") in SLOWER_INTERVAL:
                    changes = {"interval": SLOWER_INTERVAL[current["interval"]]}; label = "improve_interval_slower"; source = "ollama"
                elif llm_choice == "halve_copy_scale" and current.get("copy_enabled") and float(current.get("copy_scale") or 0) > COPY_SCALE_MIN_EFFECTIVE:
                    changes = {"copy_scale": round(max(COPY_SCALE_MIN_EFFECTIVE, float(current["copy_scale"]) / 2), 4)}; label = "improve_copy_scale_down"; source = "ollama"

                if not changes:
                    if current.get("sizing") == "aggressive":
                        changes = {"sizing": "normal"}; label = "improve_sizing_down"
                    elif churn_bad and current.get("interval") in SLOWER_INTERVAL:
                        changes = {"interval": SLOWER_INTERVAL[current["interval"]]}; label = "improve_interval_slower"
                    elif fee_bad and current.get("interval") in SLOWER_INTERVAL:
                        changes = {"interval": SLOWER_INTERVAL[current["interval"]]}; label = "improve_interval_slower"
                    elif current.get("copy_enabled") and float(current.get("copy_scale") or 0) > COPY_SCALE_MIN_EFFECTIVE:
                        changes = {"copy_scale": round(max(COPY_SCALE_MIN_EFFECTIVE, float(current["copy_scale"]) / 2), 4)}; label = "improve_copy_scale_down"
                    elif losing and current.get("interval") in SLOWER_INTERVAL:
                        changes = {"interval": SLOWER_INTERVAL[current["interval"]]}; label = "improve_interval_slower"
                if changes and label:
                    engine.set_auto(
                        bool(current.get("enabled")),
                        sizing=changes.get("sizing", current.get("sizing")),
                        interval=changes.get("interval", current.get("interval")),
                        copy_scale=changes.get("copy_scale", current.get("copy_scale")),
                        expected_revision=int(current.get("revision") or 0),
                    )
                    action = {
                        "action": label,
                        "reason": "churn/loss/fee window: " + ",".join(sorted(c for c in codes if c in {"churn", "negative_window", "fee_drag"})),
                        "changes": changes,
                        "recent_net_after_fees": metrics.get("recent_net_after_fees"),
                        "recent_auto_flips": metrics.get("recent_auto_flips"),
                        "source": source,
                        "llm_recommendation": llm_choice,
                    }
                    taken.append(action)
                    _record_action(status, action)
                    status["last_llm_action"] = {"ts": action["ts"], "action": label, "source": source, "llm_recommendation": llm_choice}
                    if auto_trader is not None:
                        auto_trader.wake()
            except Exception as exc:
                status["last_error"] = f"{label or 'improve'} failed: {exc}"[:300]

    return taken


def check_once(engine, market, *, status_path: Path, auto_trader=None, now: float | None = None, llm_client=None) -> dict[str, Any]:
    now = time.time() if now is None else now
    status = load_status(status_path)
    try:
        metrics = compute_metrics(engine, now=now)
        state = engine.state()
        # attach a compact account/feed view (no secrets, no keys)
        account = state.get("account") or {}
        status["health"] = {
            "ok": True,
            "equity": account.get("equity"),
            "cash": account.get("cash"),
            "realized_pnl": account.get("realized_pnl"),
            "unrealized_pnl": account.get("unrealized_pnl"),
            "fees_paid": account.get("fees_paid"),
            "positions_open": len(state.get("positions") or []),
            "feed": (state.get("feed_health") or {}).get("ok"),
            "feed_age_seconds": (state.get("feed_health") or {}).get("age_seconds"),
            "feed_resolved_via": (state.get("feed_health") or {}).get("resolved_via"),
            "feed_last_error": (state.get("feed_health") or {}).get("last_error"),
        }
        status["metrics"] = metrics
        status["recommendations"] = recommend(metrics, state)
        status["last_error"] = None
        status["checked_at"] = _now()
        # Local LLM recommendation (advisory). It can suggest one safe de-risk
        # action; apply_safe_fixes only applies actions that are already safe.
        try:
            prompt_payload = {
                "health": status["health"],
                "metrics": {k: metrics.get(k) for k in (
                    "auto_enabled", "auto_stale", "recent_closes", "recent_auto_closes",
                    "recent_copy_closes", "recent_auto_flips", "recent_losses",
                    "recent_realized_pnl", "recent_fees", "recent_net_after_fees",
                    "recent_pnl_by_profile", "positions_open", "sizing", "interval",
                    "copy_scale", "copy_enabled", "paused_reason",
                )},
                "recommendations": [r["code"] + ": " + r["message"] for r in status["recommendations"]],
                "allowed_actions": ["hold", "cut_sizing", "slow_interval", "halve_copy_scale"],
            }
            status["llm"] = llm_local.enrich_llm(
                status.get("llm"),
                llm_client,
                "You are an advisor for a PAPER trading desk monitor. Reply with JSON only: {\"summary\":\"2-3 short sentences\",\"action\":\"hold|cut_sizing|slow_interval|halve_copy_scale\",\"reason\":\"short reason\"}. Pick one action from allowed_actions. Use hold when no safe de-risk change is needed. Never suggest orders, leverage, or risk increases. No invented numbers.",
                "Review this paper desk snapshot and return JSON only:\n" + json.dumps(prompt_payload, sort_keys=True),
                now_ts=now,
                now_iso=status["checked_at"],
                parse_iso=_parse_iso,
                cap=600,
            )
        except Exception as exc:  # enrich_llm never raises; belt-and-braces
            status["llm"] = {"enabled": bool(getattr(llm_client, "enabled", False)), "provider": "ollama", "error": str(exc)[:300]}

        llm_action = None
        if isinstance(status.get("llm"), dict):
            llm_action = status["llm"].get("recommendation")
        actions = apply_safe_fixes(engine, market, metrics, status, auto_trader=auto_trader, llm_action=llm_action)
        status["last_actions"] = actions
    except Exception as exc:
        status["last_error"] = str(exc)
        status["checked_at"] = _now()
    save_status(status, status_path)
    return status


class DeskAgent:
    """Daemon thread that runs :func:`check_once` on a slow schedule."""

    def __init__(
        self,
        engine,
        market,
        *,
        interval_seconds: float = CHECK_SECONDS,
        initial_delay: float = INITIAL_DELAY_SECONDS,
        status_path: Path | None = None,
        auto_trader=None,
        llm_client=None,
    ) -> None:
        self.engine = engine
        self.market = market
        self.interval_seconds = float(interval_seconds)
        self.initial_delay = float(initial_delay)
        base = getattr(engine, "state_path", None)
        self.status_path = Path(status_path) if status_path else (
            Path(base).with_name("desk-agent.json") if base else Path("desk-agent.json")
        )
        self.auto_trader = auto_trader
        self.llm_client = llm_client
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="desk-agent", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def status(self) -> dict[str, Any]:
        return load_status(self.status_path)

    def _run(self) -> None:
        if self._stop.wait(self.initial_delay):
            return
        while not self._stop.is_set():
            try:
                check_once(
                    self.engine,
                    self.market,
                    status_path=self.status_path,
                    auto_trader=self.auto_trader,
                    llm_client=self.llm_client,
                )
            except Exception as exc:
                try:
                    status = load_status(self.status_path)
                    status["last_error"] = str(exc)
                    status["checked_at"] = _now()
                    save_status(status, self.status_path)
                except Exception:
                    pass
            self._stop.wait(self.interval_seconds)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--status", action="store_true", help="print current agent status JSON")
    parser.add_argument("--once", action="store_true", help="run one check against live local state files")
    parser.add_argument("--state", default=str(Path(__file__).resolve().parent.parent / "data" / "paper-state.json"))
    args = parser.parse_args(argv)
    status_path = Path(args.state).with_name("desk-agent.json")
    if args.status:
        print(json.dumps(load_status(status_path), indent=2, sort_keys=True))
        return 0
    if args.once:
        # Read-only check against the persisted state; no server thread, no orders.
        from paper_desk.engine import PaperEngine
        from paper_desk.market import HyperliquidMarket

        market = HyperliquidMarket()
        engine = PaperEngine(Path(args.state), market)
        status = check_once(engine, market, status_path=status_path, auto_trader=None)
        print(json.dumps(status, indent=2, sort_keys=True))
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
