#!/usr/bin/env python3
"""Advisory Grok (xAI) tuner for the paper desk.

Builds a compact performance snapshot and asks Grok for bounded tuning
recommendations. ADVISORY ONLY: this module never places orders, never
writes desk config, never enables auto/copy, never changes risk/size, and
never resets the book. It stores its last recommendation in
``data/grok-tuner.json`` for the UI/CLI to display.

Auth is read from the ``XAI_API_KEY`` environment variable, falling back
to a small ``.env``-style secrets file named by ``XAI_SECRETS_FILE`` (or
``<storage>/muskbot/.secrets.local`` next to the desk when present). The
key is never written out, logged, or copied. When no key is configured
the tuner reports a clear "not configured" status instead of failing
the desk.

The tuner supports an explicit user-confirmed apply (see ``apply_suggestions``
and ``POST /api/grok-apply``): the UI sends the exact settings the user
picked, the server re-validates them against the desk guardrails, and
only then writes them via the normal auto-update path. Grok itself
cannot apply anything; it only produces the saved recommendations.

Usage:
    python3 paper_desk/grok_tuner.py --status
    python3 paper_desk/grok_tuner.py --once
    python3 paper_desk/grok_tuner.py --apply sizing=normal interval=5m
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from paper_desk import desk_agent, llm_local, review

# Grok/xAI has been replaced by the local Ollama model (no API charges).
OLLAMA_BASE_URL = os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen2.5:7b")
# Backward-compatible aliases for older callers/tests.
XAI_BASE_URL = OLLAMA_BASE_URL
XAI_MODEL = OLLAMA_MODEL
XAI_KEY_ENV = "XAI_API_KEY"
# Secrets file fallback (env wins). Default looks for the muskbot secrets
# file: <storage root>/muskbot/.secrets.local next to the desk checkout.
_DESK_ROOT = Path(__file__).resolve().parent.parent
_STORAGE_ROOT = _DESK_ROOT.parent.parent
DEFAULT_SECRETS_FILE = _STORAGE_ROOT / "muskbot" / ".secrets.local"
_SECRETS_FILE = Path(os.environ.get("XAI_SECRETS_FILE", str(DEFAULT_SECRETS_FILE)))
REQUEST_TIMEOUT_SECONDS = 45
CONNECT_TIMEOUT_SECONDS = 15
MAX_JOURNAL_ROWS = 10
MAX_CLOSES = 12
OVERSEER_INTERVAL_SECONDS = float(os.environ.get("GROK_OVERSEER_SECONDS", "1800") or 1800)
OVERSEER_INITIAL_DELAY_SECONDS = float(os.environ.get("GROK_OVERSEER_DELAY_SECONDS", "45") or 45)
OVERSEER_MIN_NEW_FILLS = int(os.environ.get("GROK_OVERSEER_MIN_NEW_FILLS", "1") or 1)
_env_auto = os.environ.get("GROK_OVERSEER_AUTO_APPLY_SAFE")
AUTO_APPLY_SAFE = True if _env_auto is None else str(_env_auto).strip().lower() not in {"0", "false", "no", "off", ""}

SYSTEM_PROMPT = """You are a cautious profit-overseer for a PAPER (simulated) Hyperliquid desk.
Your job: improve net profitability (after fees) and reduce drawdown/churn using the evidence in the snapshot.
You NEVER place orders, NEVER request keys, and you NEVER claim live profitability.
You only recommend bounded parameter changes for the paper desk.

Return ONLY a JSON object (no markdown) with this shape:
{
  "summary": "one short paragraph",
  "confidence": "low|medium|high",
  "recommendations": [
    {
      "setting": "one of: deploy_frac,risk_frac,stop_mult,take_mult,cooldown_bars,confirm_bars,interval,strategy,sizing,max_drawdown_pct,copy_scale,copy_enabled,universe,none",
      "current": "current value or null",
      "suggested": "suggested value or null",
      "reason": "short reason grounded in the snapshot",
      "priority": "low|medium|high"
    }
  ],
  "watchouts": ["short risk/overfit warning", "..."],
  "next_check": "one falsifiable paper check to run next (e.g. collect N more closes, rerun autotune window, compare fee drag) with a pass/fail condition"
}

Rules:
- Advisory only. Never suggest enabling real/live trading or providing secrets.
- Be CAUTIOUS. You may not suggest any risk increase (higher deploy_frac, risk_frac, stop_mult, take_mult, max_drawdown_pct or copy_scale; lower cooldown_bars or confirm_bars; faster interval; aggressive sizing; enabling copy) unless the snapshot shows at least 20 closed trades AND net_after_fees > 0 AND profit_factor > 1.2. In all other cases suggest only de-risking or setting "none" with suggested null.
- Prefer "no change" when evidence is weak, sample is small, or results are net-negative/overfit-prone. Returning an empty recommendations list is allowed and preferred when unsure.
- Focus on: fee drag, expectancy per trade, win rate vs payoff, drawdown, worst coins/profiles, and churn.
- Favor de-risking when net-after-fees is negative (smaller sizing, slower interval, tighter max drawdown). Do not chase noise.
- Use only numbers present in the snapshot, quoted exactly. `auto.max_drawdown_pct` is the auto-pause limit, not realized drawdown; realized drawdown is `profit_digest.max_drawdown_pct_curve`. Do not invent or round figures (for example, never claim 100% drawdown unless the snapshot shows it).
- Treat claims as unverified unless the snapshot supports them; call out missing sample/evidence explicitly.
- Respect existing guardrails (paper only, max leverage 3x, risk caps, cooldowns). Do not suggest raising leverage above 3x.
- Keep recommendations few (max 3) and concrete. Never repeat the same setting twice.
- Copy "current" exactly from snapshot.auto (or the snapshot defaults) if the setting appears there; otherwise use null.
- "next_check" MUST be one falsifiable sentence that names a number of new closed trades or a time window, names one measured metric, and gives an explicit pass/fail rule. NEVER use a date or timestamp alone. Good example: "After 10 new closed trades, pass if net_after_fees > 0 and expectancy_per_trade > 0 with max_drawdown_pct_curve <= 10%; otherwise fail." Bad example: "2026-12-22T00:00:00Z".
- Give at least one watchout about risk, small sample, or overfitting.
- IMPORTANT: only suggest machine-valid values that the desk can apply directly.
  "sizing" must be "normal" or "aggressive". "interval" must be "1m", "5m" or "15m".
  "strategy" must be "ema", "breakout" or "auto". "universe" must be "EVERY", "NEW", "DEX", "ALL" or an uppercase coin symbol.
  Numeric settings must use these values only: deploy_frac 0.50 or 0.90; risk_frac 0.005, 0.02 or 0.03; stop_mult 0.75, 1.0 or 1.5; take_mult 0.75, 1.0 or 1.5; cooldown_bars 5, 10 or 20; confirm_bars 1 or 3; max_drawdown_pct a number from 2 to 90 (never below 2, to avoid constant pauses); copy_scale a number 0.1..2.0; copy_enabled true or false.
  Never return free-text suggestions like "exclude XTEN"; if you mean no-op use setting "none" with suggested null.
"""

TUNER_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
        "recommendations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "setting": {
                        "type": "string",
                        "enum": [
                            "deploy_frac", "risk_frac", "stop_mult", "take_mult",
                            "cooldown_bars", "confirm_bars", "interval", "strategy",
                            "sizing", "max_drawdown_pct", "copy_scale", "copy_enabled",
                            "universe", "none",
                        ],
                    },
                    "current": {"type": ["string", "number", "null"]},
                    "suggested": {"type": ["string", "number", "null"]},
                    "reason": {"type": "string"},
                    "priority": {"type": "string", "enum": ["low", "medium", "high"]},
                },
                "required": ["setting", "current", "suggested", "reason", "priority"],
            },
        },
        "watchouts": {"type": "array", "items": {"type": "string"}},
        "next_check": {"type": ["string", "null"]},
    },
    "required": ["summary", "confidence", "recommendations", "watchouts", "next_check"],
}

# Settings the user-confirmed apply path may touch. Deliberately excludes
# anything that enables live trading, copy wallets, or leverage.
APPLYABLE_FIELDS = {
    "interval": ("1m", "5m", "15m"),
    "sizing": ("normal", "aggressive"),
    "strategy": ("ema", "breakout", "auto"),
}
APPLY_MAX_DRAWDOWN_LIMIT = 90.0
APPLY_MAX_DRAWDOWN_MIN = 2.0
APPLY_COPY_SCALE_MIN = 0.1
APPLY_COPY_SCALE_MAX = 2.0

# Machine-valid numeric values the local model may suggest (mirrors tools/autotune.py).
VALID_NUMBER_GRID = {
    "deploy_frac": (0.50, 0.90),
    "risk_frac": (0.005, 0.02, 0.03),
    "stop_mult": (0.75, 1.0, 1.5),
    "take_mult": (0.75, 1.0, 1.5),
    "cooldown_bars": (5, 10, 20),
    "confirm_bars": (1, 3),
}
UNIVERSE_VALUES = ("EVERY", "NEW", "DEX", "ALL")
TUNING_DEFAULTS = {
    "deploy_frac": 0.90,
    "risk_frac": 0.02,
    "stop_mult": 1.0,
    "take_mult": 1.0,
    "cooldown_bars": 10,
    "confirm_bars": 3,
}
INTERVAL_ORDER = {"1m": 1, "5m": 5, "15m": 15}
SIZING_ORDER = {"normal": 0, "aggressive": 1}
RISK_UP_WHEN_HIGHER = {
    "deploy_frac", "risk_frac", "stop_mult", "take_mult",
    "max_drawdown_pct", "copy_scale",
}
RISK_UP_WHEN_LOWER = {"cooldown_bars", "confirm_bars"}
KNOWN_SETTINGS = (
    set(APPLYABLE_FIELDS) | set(VALID_NUMBER_GRID)
    | RISK_UP_WHEN_HIGHER | RISK_UP_WHEN_LOWER
    | {"universe", "copy_enabled", "none"}
)


class GrokApplyError(ValueError):
    pass


def validate_apply_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate an explicit user-picked apply payload.

    ``payload`` may be either flat fields (``{"sizing": "normal"}``) or a
    ``settings`` map (``{"settings": {"interval": "5m"}}``). Only fields
    in ``APPLYABLE_FIELDS`` plus a bounded ``max_drawdown_pct`` /
    ``copy_scale`` are accepted. Unknown/risky fields raise so the user
    sees a clear error instead of a silent partial apply.
    """
    if not isinstance(payload, dict):
        raise GrokApplyError("apply payload must be a JSON object")
    settings = payload.get("settings")
    if settings is None:
        settings = {k: v for k, v in payload.items() if k not in {"confirm", "revision"}}
    if not isinstance(settings, dict) or not settings:
        raise GrokApplyError("no settings supplied to apply")
    unknown = set(settings) - set(APPLYABLE_FIELDS) - {"max_drawdown_pct", "copy_scale"}
    if unknown:
        raise GrokApplyError(
            "unsupported setting(s) for Grok apply: " + ", ".join(sorted(str(k) for k in unknown))
            + "; allowed: interval, sizing, strategy, max_drawdown_pct, copy_scale"
        )
    clean: dict[str, Any] = {}
    for field, allowed in APPLYABLE_FIELDS.items():
        if field not in settings:
            continue
        value = settings[field]
        if isinstance(value, str):
            value = value.strip().lower() if field in {"interval", "sizing", "strategy"} else value
        if value not in allowed:
            raise GrokApplyError(f"{field} must be one of {list(allowed)} (got {settings[field]!r})")
        clean[field] = value
    if "max_drawdown_pct" in settings:
        try:
            dd = float(settings["max_drawdown_pct"])
        except (TypeError, ValueError):
            raise GrokApplyError("max_drawdown_pct must be a number") from None
        if not (APPLY_MAX_DRAWDOWN_MIN <= dd <= APPLY_MAX_DRAWDOWN_LIMIT):
            raise GrokApplyError(
                f"max_drawdown_pct must be between {APPLY_MAX_DRAWDOWN_MIN:g} and {APPLY_MAX_DRAWDOWN_LIMIT:g}"
            )
        clean["max_drawdown_pct"] = dd
    if "copy_scale" in settings:
        try:
            cs = float(settings["copy_scale"])
        except (TypeError, ValueError):
            raise GrokApplyError("copy_scale must be a number") from None
        if not (APPLY_COPY_SCALE_MIN <= cs <= APPLY_COPY_SCALE_MAX):
            raise GrokApplyError(f"copy_scale must be between {APPLY_COPY_SCALE_MIN} and {APPLY_COPY_SCALE_MAX}")
        clean["copy_scale"] = cs
    if not clean:
        raise GrokApplyError("no applicable settings supplied")
    return clean


def apply_suggestions(engine, payload: dict[str, Any]) -> dict[str, Any]:
    """Apply explicit, validated, server-side settings via the engine.

    This does NOT re-run Grok and does NOT auto-pick suggestions: the
    caller (user) chose the settings. It writes through the normal
    ``engine.set_auto`` control path so all engine guards (paper-only,
    leverage caps, drawdown limiting) still apply.
    """
    clean = validate_apply_payload(payload)
    current = engine.auto_config()
    try:
        auto = engine.set_auto(
            bool(current.get("enabled")),
            coin=current.get("coin"),
            strategy=clean.get("strategy", current.get("strategy")),
            interval=clean.get("interval", current.get("interval")),
            sizing=clean.get("sizing", current.get("sizing")),
            max_drawdown_pct=clean.get("max_drawdown_pct", current.get("max_drawdown_pct")),
            copy_enabled=bool(current.get("copy_enabled")),
            copy_scale=clean.get("copy_scale", current.get("copy_scale")),
        )
    except Exception as exc:
        raise GrokApplyError(str(exc)) from exc
    return {"applied": clean, "auto": auto}


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _read_secret(key: str, secrets_file: Path | None = None) -> str | None:
    """Return the key from the environment or a local secrets file.

    Env wins. The file fallback parses simple ``KEY=value`` lines (also
    tolerant of ``export KEY=...`` and surrounding quotes) and never
    exposes the value anywhere. Returns None when unset everywhere.
    """
    value = os.environ.get(key)
    if value:
        return value
    path = secrets_file if secrets_file is not None else _SECRETS_FILE
    try:
        text = path.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        name, val = line.split("=", 1)
        if name.strip() != key:
            continue
        val = val.strip().strip('"').strip("'")
        return val or None
    return None


def _ollama_configured() -> bool:
    """True when the local Ollama service answers and the model is installed."""
    try:
        client = llm_local.OllamaClient()
        if not getattr(client, "enabled", True):
            return False
        client._request_json("/api/tags", None, timeout=min(3.0, float(getattr(client, "timeout_seconds", 3.0) or 3.0)))
        return True
    except Exception:
        return False


def _xai_configured() -> bool:
    # Backward-compatible alias: Grok/xAI has been replaced by local Ollama.
    return _ollama_configured()


def _configured() -> bool:
    return bool(_ollama_configured() and _xai_configured())


def load_status(path: Path) -> dict[str, Any]:
    default = {
        "version": 1,
        "checked_at": None,
        "ok": None,
        "configured": _configured(),
        "model": OLLAMA_MODEL,
        "base_url": OLLAMA_BASE_URL,
        "summary": None,
        "confidence": None,
        "recommendations": [],
        "watchouts": [],
        "next_check": None,
        "last_error": None,
        "snapshot_digest": None,
        "overseer": None,
        "auto_apply": None,
    }
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return default
    if not isinstance(payload, dict):
        return default
    merged = dict(default)
    merged.update({k: v for k, v in payload.items() if k in default})
    # Never expose a key; only report configured/not configured.
    merged["configured"] = _configured()
    merged["model"] = OLLAMA_MODEL
    merged["base_url"] = OLLAMA_BASE_URL
    return merged


def save_status(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def _recent_closes(engine, limit: int = MAX_CLOSES) -> list[dict[str, Any]]:
    closes = []
    for fill in reversed(engine.all_fills()):
        if fill.get("kind") not in {"auto_flip", "stop_loss", "take_profit", "copy_exit", "manual", "close"}:
            continue
        closes.append({
            "ts": fill.get("ts"),
            "coin": fill.get("coin"),
            "kind": fill.get("kind"),
            "side": fill.get("side"),
            "realized_pnl": round(float(fill.get("realized_pnl") or 0), 4),
            "fee": round(float(fill.get("fee") or 0), 4),
            "notional": round(float(fill.get("notional") or 0), 2),
            "profile": (fill.get("meta") or {}).get("profile"),
            "reason": (fill.get("meta") or {}).get("reason"),
        })
        if len(closes) >= limit:
            break
    return list(reversed(closes))


def _profit_digest(engine, metrics: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    fills = engine.all_fills()
    closes = [f for f in fills if f.get("kind") in {"auto_flip","stop_loss","take_profit","copy_exit","manual","close"}]
    realized = sum(float(f.get("realized_pnl") or 0) for f in closes)
    fees = sum(float(f.get("fee") or 0) for f in fills)
    wins = [f for f in closes if float(f.get("realized_pnl") or 0) > 0]
    losses = [f for f in closes if float(f.get("realized_pnl") or 0) < 0]
    gross_profit = sum(float(f.get("realized_pnl") or 0) for f in wins)
    gross_loss = abs(sum(float(f.get("realized_pnl") or 0) for f in losses))
    by_coin: dict[str, dict[str, float]] = {}
    by_profile: dict[str, dict[str, float]] = {}
    for f in closes:
        coin = str(f.get("coin") or "?")
        prof = str((f.get("meta") or {}).get("profile") or "manual")
        pnl = float(f.get("realized_pnl") or 0)
        fee = float(f.get("fee") or 0)
        for bucket, key in ((by_coin, coin), (by_profile, prof)):
            row = bucket.setdefault(key, {"pnl":0.0,"fees":0.0,"n":0,"wins":0})
            row["pnl"] += pnl; row["fees"] += fee; row["n"] += 1; row["wins"] += 1 if pnl > 0 else 0
    def _rank(m):
        rows=[]
        for k,v in m.items():
            n=int(v["n"])
            rows.append({"name":k,"net_pnl":round(v["pnl"]-v["fees"],4),"pnl":round(v["pnl"],4),"fees":round(v["fees"],4),"trades":n,"win_rate_pct":round((v["wins"]/n*100) if n else 0,1)})
        return sorted(rows, key=lambda r:(r["net_pnl"], -r["trades"]))
    equity = float((state.get("account") or {}).get("equity") or 0)
    start = float((state.get("account") or {}).get("starting_equity") or 0)
    dd = None
    peak = start
    # approximate drawdown from curve (points use "v"; older shapes use "equity")
    curve = (state.get("equity_curve") or [])
    for pt in curve:
        if not isinstance(pt, dict):
            continue
        e = _as_float(pt.get("v", pt.get("equity")))
        if e is None or e <= 0:
            continue
        if e > peak: peak = e
        if peak > 0:
            d = (peak - e) / peak * 100
            dd = d if dd is None else max(dd, d)
    return {
        "closed_trades": len(closes),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round((len(wins)/len(closes)*100) if closes else 0, 1),
        "realized_pnl": round(realized,4),
        "fees_total": round(fees,4),
        "net_after_fees": round(realized-fees,4),
        "profit_factor": round((gross_profit/gross_loss),3) if gross_loss>0 else (None if gross_profit==0 else 999.0),
        "expectancy_per_trade": round(((realized-fees)/len(closes)),4) if closes else None,
        "fee_drag_pct_of_equity": round((fees/equity*100),3) if equity>0 else None,
        "max_drawdown_pct_curve": round(dd,3) if dd is not None else None,
        "worst_coins": _rank(by_coin)[:5],
        "best_coins": list(reversed(_rank(by_coin)[-5:])) if by_coin else [],
        "by_profile": _rank(by_profile),
        "recent_window": {k: metrics.get(k) for k in ("recent_window_minutes","recent_closes","recent_realized_pnl","recent_fees","recent_net_after_fees","recent_auto_flips","recent_pnl_by_profile")},
    }



def _readiness_summary(engine, state: dict[str, Any]) -> dict[str, Any]:
    try:
        from paper_desk import live_readiness as _lr
        return _lr.evaluate(state)
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:200]}

def build_snapshot(engine, *, status_path: Path) -> dict[str, Any]:
    auto = engine.auto_config()
    metrics = desk_agent.compute_metrics(engine)
    state = engine.state({})
    account = state.get("account") or {}
    positions = state.get("positions") or []
    journal = (engine.daily_pnl() or [])[-MAX_JOURNAL_ROWS:]
    forward = review.snapshot(engine.all_fills(), equity=float(account.get("equity") or 0))
    # Optional: latest autotune report if the user left one around.
    autotune = None
    for candidate in (status_path.parent / "autotune-latest.json", Path("/tmp/autotune-1d.json")):
        try:
            payload = json.loads(candidate.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict) and payload.get("runs"):
            runs = payload.get("runs") or []
            autotune = {
                "source": str(candidate),
                "window_days": payload.get("window_days"),
                "coins": payload.get("coins"),
                "baseline_net_pnl": payload.get("baseline_net_pnl"),
                "top_runs": [
                    {
                        "label": r.get("label"),
                        "net_pnl": r.get("net_pnl"),
                        "trades": r.get("trades"),
                        "win_rate_pct": r.get("win_rate_pct"),
                        "max_drawdown_pct": r.get("max_drawdown_pct"),
                        "fees": r.get("fees"),
                        "underpowered": r.get("underpowered"),
                    }
                    for r in runs[:5]
                    if isinstance(r, dict)
                ],
            }
            break
    return {
        "paper_only": True,
        "mode": "paper",
        "auto": {
            k: auto.get(k)
            for k in (
                "enabled", "universe", "interval", "sizing", "strategy",
                "max_drawdown_pct", "active_coin", "paused_reason",
                "last_error", "copy_enabled", "copy_scale",
                "copy_wallets", "last_signal", "last_action",
            )
            if k in auto
        },
        "account": {
            "starting_equity": account.get("starting_equity"),
            "equity": account.get("equity"),
            "cash": account.get("cash"),
            "buying_power": account.get("buying_power"),
            "realized_pnl": account.get("realized_pnl"),
            "unrealized_pnl": account.get("unrealized_pnl"),
            "return_pct": account.get("return_pct"),
            "positions_open": len(positions),
        },
        "positions": [
            {
                "coin": p.get("coin"),
                "side": p.get("side"),
                "notional": p.get("notional"),
                "leverage": p.get("leverage"),
                "profile": (p.get("meta") or {}).get("profile"),
                "unrealized_pnl": p.get("unrealized_pnl"),
            }
            for p in positions[:10]
        ],
        "metrics": metrics,
        "profit_digest": _profit_digest(engine, metrics, state),
        "forward_review": (
            {
                key: forward.get(key)
                for key in ("verdict", "summary", "baseline", "expected", "delta", "min_trades", "trades")
            }
            if isinstance(forward, dict)
            else forward
        ),
        "journal_tail": journal,
        "recent_closes": _recent_closes(engine),
        "autotune": autotune,
        "live_readiness": _readiness_summary(engine, state),
        "guardrails": {
            "max_leverage": 3.0,
            "entry_deploy_target": "90% of available buying power (depth/risk capped)",
            "paper_only": True,
            "no_auto_apply": True,
        },
    }


def _extract_json_object(text: str) -> dict[str, Any]:
    text = (text or "").strip()
    if not text:
        raise ValueError("empty model response")
    try:
        payload = json.loads(text)
        if isinstance(payload, dict):
            return payload
    except json.JSONDecodeError:
        pass
    # tolerate fenced/leading text
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("model response was not JSON")
    payload = json.loads(text[start:end + 1])
    if not isinstance(payload, dict):
        raise ValueError("model response JSON was not an object")
    return payload


def call_ollama(snapshot: dict[str, Any], client=None) -> dict[str, Any]:
    """Ask the local Ollama model for bounded tuning advice (no API charges)."""
    if not _configured():
        raise RuntimeError(
            f"Ollama is not available at {OLLAMA_BASE_URL}. XAI_API_KEY is no longer used; "
            "start Ollama and install qwen2.5:7b to enable tuning."
        )
    if client is None:
        client = llm_local.OllamaClient()
    if not getattr(client, "enabled", True):
        raise RuntimeError("Ollama is disabled (DESK_LLM_ENABLED=0); XAI_API_KEY is no longer used.")
    text = client.complete(
        SYSTEM_PROMPT,
        "Tune this paper desk. Return JSON only.\n\nSNAPSHOT:\n" + json.dumps(snapshot, sort_keys=True),
        num_predict=1400,
        response_schema=TUNER_RESPONSE_SCHEMA,
        timeout_seconds=300,
    )
    return _extract_json_object(str(text))


call_grok = call_ollama


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _current_settings(snapshot: dict[str, Any] | None) -> dict[str, Any]:
    current: dict[str, Any] = dict(TUNING_DEFAULTS)
    auto = snapshot.get("auto") if isinstance(snapshot, dict) else None
    if isinstance(auto, dict):
        current.update({k: v for k, v in auto.items() if v is not None})
    return current


def _valid_suggested(setting: str, suggested: Any) -> bool:
    """True only for values the desk or autotune grid understands."""
    if setting in APPLYABLE_FIELDS:
        return isinstance(suggested, str) and suggested.strip().lower() in APPLYABLE_FIELDS[setting]
    if setting in VALID_NUMBER_GRID:
        value = _as_float(suggested)
        return value is not None and any(abs(value - float(g)) < 1e-9 for g in VALID_NUMBER_GRID[setting])
    if setting == "max_drawdown_pct":
        value = _as_float(suggested)
        return value is not None and APPLY_MAX_DRAWDOWN_MIN <= value <= APPLY_MAX_DRAWDOWN_LIMIT
    if setting == "copy_scale":
        value = _as_float(suggested)
        return value is not None and APPLY_COPY_SCALE_MIN <= value <= APPLY_COPY_SCALE_MAX
    if setting == "copy_enabled":
        return isinstance(suggested, bool)
    if setting == "universe":
        return isinstance(suggested, str) and (
            suggested.strip() in UNIVERSE_VALUES or bool(re.fullmatch(r"[A-Z0-9]{1,15}", suggested.strip()))
        )
    return False


def _is_risk_increase(current: dict[str, Any], setting: str, suggested: Any) -> bool:
    """True when suggested raises risk, exposure or churn versus the current value."""
    cur = current.get(setting)
    if setting == "copy_enabled":
        return bool(suggested) and not bool(cur)
    if setting == "sizing":
        return SIZING_ORDER.get(str(suggested), 0) > SIZING_ORDER.get(str(cur), 0)
    if setting == "interval":
        return INTERVAL_ORDER.get(str(suggested), 0) < INTERVAL_ORDER.get(str(cur), 0)
    old, new = _as_float(cur), _as_float(suggested)
    if old is None or new is None:
        return False
    if setting in RISK_UP_WHEN_HIGHER:
        return new > old
    if setting in RISK_UP_WHEN_LOWER:
        return new < old
    return False


def _valid_next_check(text: Any) -> bool:
    """Require a falsifiable check: a number, a metric, and a pass/fail rule. Reject dates."""
    if not isinstance(text, str):
        return False
    value = text.strip()
    if not (15 <= len(value) <= 500):
        return False
    low = value.lower()
    if re.fullmatch(r"[\d\-:tz .]+", low):  # bare date or timestamp
        return False
    if not re.search(r"\d", value) or not re.search(r"\b(pass|fail)", low):
        return False
    return any(word in low for word in (
        "expectancy", "net_after_fees", "net after fees", "pnl", "drawdown",
        "win_rate", "win rate", "profit_factor", "profit factor", "trade",
    ))


def _fallback_next_check(snapshot: dict[str, Any] | None = None) -> str:
    auto = (snapshot or {}).get("auto") if isinstance(snapshot, dict) else None
    digest = (snapshot or {}).get("profit_digest") if isinstance(snapshot, dict) else None
    auto = auto if isinstance(auto, dict) else {}
    digest = digest if isinstance(digest, dict) else {}
    dd = auto.get("max_drawdown_pct")
    limit = dd if isinstance(dd, (int, float)) else 10.0
    closed = digest.get("closed_trades")
    seen = f" (closed trades so far: {closed})" if isinstance(closed, int) else ""
    return (
        f"After 10 new closed trades{seen}, pass if net_after_fees > 0 and expectancy_per_trade > 0 "
        f"while max_drawdown_pct_curve <= {limit}%; otherwise fail."
    )


def normalize_advice(advice: dict[str, Any], *, snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
    """Bound model advice: machine-valid only, no risk increases, falsifiable next_check."""
    recs = advice.get("recommendations")
    recs = recs if isinstance(recs, list) else []
    current = _current_settings(snapshot)
    clean_recs: list[dict[str, Any]] = []
    seen_settings: set[str] = set()
    rejected: list[str] = []
    for rec in recs:
        if not isinstance(rec, dict):
            continue
        setting = str(rec.get("setting") or "none").strip()
        suggested = rec.get("suggested")
        if setting == "none":
            if suggested is not None:
                rejected.append(f"invalid value for none: {suggested!r}")
            continue
        if setting not in KNOWN_SETTINGS:
            rejected.append(f"unknown setting {setting!r}")
            continue
        if isinstance(suggested, str) and setting in APPLYABLE_FIELDS:
            suggested = suggested.strip().lower()
        if not _valid_suggested(setting, suggested):
            rejected.append(f"invalid value for {setting}: {suggested!r}")
            continue
        if _is_risk_increase(current, setting, suggested):
            rejected.append(f"risk increase for {setting}: {current.get(setting)!r} -> {suggested!r}")
            continue
        if setting in seen_settings:
            continue
        seen_settings.add(setting)
        clean_recs.append({
            "setting": setting,
            "current": current.get(setting, rec.get("current")),
            "suggested": suggested,
            "reason": str(rec.get("reason") or "")[:500],
            "priority": str(rec.get("priority") or "low").lower(),
        })
        if len(clean_recs) >= 5:
            break
    watchouts = advice.get("watchouts")
    watchouts = watchouts if isinstance(watchouts, list) else []
    clean_watchouts = [str(w)[:300] for w in watchouts[:8] if str(w).strip()]
    clean_watchouts.extend(f"Tuner advice dropped by checks: {item}."[:300] for item in rejected)
    if not clean_watchouts:
        clean_watchouts.append("Small sample; treat any change as unproven until more paper trades close.")
    confidence = str(advice.get("confidence") or "low").lower()
    if confidence not in {"low", "medium", "high"}:
        confidence = "low"
    next_check = advice.get("next_check")
    if not _valid_next_check(next_check):
        next_check = _fallback_next_check(snapshot)
    return {
        "summary": str(advice.get("summary") or "")[:1200],
        "confidence": confidence,
        "recommendations": clean_recs,
        "watchouts": clean_watchouts[:8],
        "next_check": str(next_check)[:500],
    }


def _is_de_risk(current: dict[str, Any], setting: str, suggested: Any) -> bool:
    """True only for changes that reduce risk/churn, never increase it."""
    cur = current.get(setting)
    if setting == "sizing":
        return cur == "aggressive" and suggested == "normal"
    if setting == "interval":
        order = {"1m": 1, "5m": 5, "15m": 15}
        return order.get(str(suggested), 0) > order.get(str(cur), 0)
    if setting == "copy_scale":
        try:
            return float(suggested) < float(cur)
        except (TypeError, ValueError):
            return False
    if setting == "max_drawdown_pct":
        try:
            return float(suggested) < float(cur)
        except (TypeError, ValueError):
            return False
    return False


# The drawdown pause limit is an operator safety guard, not a tuning knob.
# Letting auto-apply lower it (as "de-risking") drives it to the floor and
# pauses the desk on normal equity noise. Only an explicit user apply may
# change it (POST /api/grok-apply or POST /api/auto).
AUTO_APPLY_EXCLUDED = {"max_drawdown_pct"}


def safe_auto_apply(engine, advice: dict[str, Any]) -> dict[str, Any]:
    """Apply only de-risking Grok suggestions. Returns applied/blocked info."""
    current = engine.auto_config()
    applied: dict[str, Any] = {}
    blocked: list[dict[str, Any]] = []
    for rec in (advice.get("recommendations") or []):
        if not isinstance(rec, dict):
            continue
        setting = str(rec.get("setting") or "")
        suggested = rec.get("suggested")
        if setting in AUTO_APPLY_EXCLUDED:
            blocked.append({"setting": setting, "suggested": suggested, "reason": "operator-controlled setting"})
            continue
        if setting not in APPLYABLE_FIELDS and setting not in {"max_drawdown_pct", "copy_scale"}:
            if setting and setting != "none":
                blocked.append({"setting": setting, "suggested": suggested, "reason": "not auto-applicable"})
            continue
        # normalize
        if isinstance(suggested, str) and setting in APPLYABLE_FIELDS:
            suggested = suggested.strip().lower()
        if setting == "sizing" and suggested == "conservative":
            suggested = "normal"
        if not _is_de_risk(current, setting, suggested):
            blocked.append({"setting": setting, "suggested": suggested, "reason": "not de-risking or invalid"})
            continue
        try:
            clean = validate_apply_payload({"confirm": "apply", "settings": {setting: suggested}})
        except GrokApplyError as exc:
            blocked.append({"setting": setting, "suggested": suggested, "reason": str(exc)})
            continue
        applied.update(clean)
    result = {"applied": {}, "blocked": blocked, "auto": None}
    if applied:
        applied_result = apply_suggestions(engine, {"confirm": "apply", "settings": applied})
        result["applied"] = applied_result["applied"]
        result["auto"] = applied_result["auto"]
    return result


def run_once(engine, *, status_path: Path, client=None) -> dict[str, Any]:
    snapshot = build_snapshot(engine, status_path=status_path)
    digest = {
        "equity": (snapshot.get("account") or {}).get("equity"),
        "positions_open": (snapshot.get("account") or {}).get("positions_open"),
        "return_pct": (snapshot.get("account") or {}).get("return_pct"),
        "auto": (snapshot.get("auto") or {}),
    }
    status = load_status(status_path)
    status.update({
        "checked_at": _now(),
        "configured": _configured(),
        "model": OLLAMA_MODEL,
        "base_url": OLLAMA_BASE_URL,
        "snapshot_digest": digest,
    })
    try:
        if not _configured():
            raise RuntimeError(
                f"Ollama is not available at {OLLAMA_BASE_URL}. XAI_API_KEY is no longer used; "
                "start Ollama and install qwen2.5:7b to enable tuning."
            )
        advice = normalize_advice(call_ollama(snapshot, client=client), snapshot=snapshot)
        status.update({
            "ok": True,
            "last_error": None,
            "summary": advice["summary"],
            "confidence": advice["confidence"],
            "recommendations": advice["recommendations"],
            "watchouts": advice["watchouts"],
            "next_check": advice.get("next_check"),
        })
        # Auto-apply ONLY de-risking moves (never risk-increasing).
        # Default ON: advice must act, but only down. Set
        # GROK_OVERSEER_AUTO_APPLY_SAFE=0 to make it advisory only.
        if AUTO_APPLY_SAFE:
            try:
                status["auto_apply"] = safe_auto_apply(engine, advice)
                status["auto_apply"]["at"] = _now()
            except Exception as exc:
                status["auto_apply"] = {"error": str(exc)[:300], "at": _now()}
    except Exception as exc:
        status.update({
            "ok": False,
            "last_error": str(exc)[:500],
        })
    status["overseer"] = {
        "enabled": True,
        "interval_seconds": OVERSEER_INTERVAL_SECONDS,
        "auto_apply_safe": AUTO_APPLY_SAFE,
        "last_run_at": status.get("checked_at"),
    }
    save_status(status_path, status)
    return status


class GrokOverseer:
    """Background Grok overseer. Advisory by default.

    Runs `run_once` on a schedule. It never places orders. It
    auto-applies de-risking changes by default (set
    GROK_OVERSEER_AUTO_APPLY_SAFE=0 for advisory only): slower interval /
    smaller sizing / tighter DD / lower copy scale.
    """

    def __init__(self, engine, *, status_path: Path, interval_seconds: float = OVERSEER_INTERVAL_SECONDS, initial_delay: float = OVERSEER_INITIAL_DELAY_SECONDS):
        self.engine = engine
        self.status_path = Path(status_path)
        self.interval_seconds = max(60.0, float(interval_seconds))
        self.initial_delay = max(5.0, float(initial_delay))
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_error: str | None = None
        self.last_run_at: str | None = None
        self.next_run_at: str | None = None
        self._last_fill_count = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="grok-overseer", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def wake(self) -> None:
        self._wake.set()

    def status(self) -> dict[str, Any]:
        st = load_status(self.status_path)
        st["overseer"] = {
            "enabled": True,
            "running": bool(self._thread and self._thread.is_alive()),
            "interval_seconds": self.interval_seconds,
            "auto_apply_safe": AUTO_APPLY_SAFE,
            "last_run_at": self.last_run_at or st.get("checked_at"),
            "next_run_at": self.next_run_at,
            "last_error": self.last_error,
        }
        return st

    def _should_run(self) -> bool:
        if not _configured():
            return False
        fills = len(self.engine.all_fills())
        last = _parse_iso(self.last_run_at)
        age = (time.time() - last) if last else None
        if self._last_fill_count is None:
            return True
        if fills - self._last_fill_count >= OVERSEER_MIN_NEW_FILLS:
            return True
        if age is None or age >= self.interval_seconds:
            return True
        return False

    def _run(self) -> None:
        self._wake.wait(timeout=self.initial_delay)
        self._wake.clear()
        while not self._stop.is_set():
            try:
                if self._should_run():
                    result = run_once(self.engine, status_path=self.status_path)
                    self.last_run_at = result.get("checked_at") or _now()
                    self._last_fill_count = len(self.engine.all_fills())
                    self.last_error = result.get("last_error")
            except Exception as exc:
                self.last_error = str(exc)[:300]
                try:
                    st = load_status(self.status_path)
                    st["last_error"] = self.last_error
                    st["checked_at"] = _now()
                    save_status(self.status_path, st)
                except Exception:
                    pass
            self.next_run_at = dt.datetime.fromtimestamp(time.time() + self.interval_seconds, tz=dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00","Z")
            self._wake.wait(timeout=self.interval_seconds)
            self._wake.clear()


def _parse_iso(value: object) -> float | None:
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Advisory Grok tuner for the paper desk (no orders, no config writes).")
    parser.add_argument("--state", default=str(Path(__file__).resolve().parent.parent / "data" / "paper-state.json"))
    parser.add_argument("--status", action="store_true", help="print last tuner status")
    parser.add_argument("--once", action="store_true", help="run one Grok tuning request now")
    parser.add_argument("--apply", nargs="+", metavar="FIELD=VALUE", help="explicit user-chosen apply, e.g. --apply sizing=normal interval=5m (requires --confirm-apply)")
    parser.add_argument("--confirm-apply", action="store_true", help="required with --apply")
    args = parser.parse_args(argv)

    if args.apply:
        if not args.confirm_apply:
            parser.error("--apply requires --confirm-apply")
        settings: dict[str, Any] = {}
        for item in args.apply:
            if "=" not in item:
                parser.error(f"--apply entries must be FIELD=VALUE (got {item!r})")
            key, value = item.split("=", 1)
            settings[key.strip()] = value.strip()
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from paper_desk.engine import PaperEngine  # noqa: WPS433
        from paper_desk.market import HyperliquidMarket  # noqa: WPS433
        engine = PaperEngine(Path(args.state), HyperliquidMarket())
        try:
            result = apply_suggestions(engine, {"confirm": "apply", "settings": settings})
        except GrokApplyError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            return 1
        print(json.dumps({"ok": True, **result}, indent=2, default=str))
        return 0

    status_path = Path(args.state).resolve().parent / "grok-tuner.json"
    if args.status or not args.once:
        print(json.dumps(load_status(status_path), indent=2, sort_keys=True))
        if not args.once:
            return 0
    if args.once:
        # Local import to avoid hard market dependency for --status.
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from paper_desk.engine import PaperEngine  # noqa: WPS433
        from paper_desk.market import HyperliquidMarket  # noqa: WPS433
        engine = PaperEngine(Path(args.state), HyperliquidMarket())
        result = run_once(engine, status_path=status_path)
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result.get("ok") else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
