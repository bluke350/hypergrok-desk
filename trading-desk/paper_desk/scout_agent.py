#!/usr/bin/env python3
"""Scouting agent: surface unexpected opportunities the desk is not trading.

Advisory only. Every 60 seconds it reads the public perp universe and ranks
the coins moving the most, carrying the most volume, or sitting on extreme
funding — excluding anything the desk already holds or is cooling off on.
For the top movers it also checks for a fresh EMA cross on any candle
interval (1m/5m/15m). New listings that were not in the previous scan are
flagged too.

It never places orders, never changes auto/copy config, never enables or
disables anything, and never resets the book. Findings land in
``data/scout-agent.json`` and are surfaced read-only in ``/api/state`` as
``scout_agent``. Public /info reads only, via the market's own caches.

Optional local LLM (Ollama, advisory only): when a ``llm_client`` is provided
the agent stores a short plain-text watchlist summary in ``status["llm"]``.
The LLM never places orders and never changes config; findings are computed
first.

Usage:
    python3 paper_desk/scout_agent.py --status
    python3 paper_desk/scout_agent.py --once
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

from paper_desk import llm_local

CHECK_SECONDS = 60.0
INITIAL_DELAY_SECONDS = 15.0
TOP_MOVERS = 12
MAX_FINDINGS = 12
CROSS_CHECK_TOP = 8
CROSS_INTERVALS = ("1m", "5m", "15m")
CROSS_HOURS = {"1m": 2, "5m": 6, "15m": 12}
COOLDOWN_SECONDS = 10 * 60.0  # primary-interval cooldown is 10 bars on 1m
MIN_VOLUME_24H = 250_000.0


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_iso(value: object) -> float | None:
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def load_status(path: Path) -> dict[str, Any]:
    default = {
        "version": 1,
        "checked_at": None,
        "last_error": None,
        "findings": [],
        "new_listings": [],
        "universe_count": 0,
        "held": [],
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
    if not isinstance(payload.get("findings"), list):
        payload["findings"] = []
    if not isinstance(payload.get("new_listings"), list):
        payload["new_listings"] = []
    return payload


def save_status(status: dict[str, Any], path: Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(status, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temp, path)


def cooling_coins(engine, now: float | None = None) -> set[str]:
    """Coins inside their post-exit cooldown (mirrors the auto desk's rule)."""
    now = time.time() if now is None else now
    cooling: set[str] = set()
    try:
        fills = engine.all_fills()
    except Exception:
        return cooling
    for fill in fills:
        if fill.get("kind") not in {"stop_loss", "take_profit", "auto_flip", "copy_exit"}:
            continue
        ts = _parse_iso(fill.get("ts"))
        if ts is None or now - ts >= COOLDOWN_SECONDS:
            continue
        coin = str(fill.get("coin") or "").upper()
        if coin:
            cooling.add(coin)
    return cooling


def _fresh_cross(market, coin: str) -> dict[str, Any] | None:
    from paper_desk.auto import analyze

    for interval in CROSS_INTERVALS:
        try:
            candles = market.candles(coin, interval, CROSS_HOURS[interval])
            result = analyze(candles)
        except Exception:
            continue
        if result and result.get("signal"):
            return {
                "interval": interval,
                "direction": result["signal"],
                "score": round(float(result.get("score") or 0.0), 4),
                "trend_age": int(result.get("trend_age") or 0),
            }
    return None


def scan_once(engine, market, *, status_path: Path, now: float | None = None, llm_client=None) -> dict[str, Any]:
    now = time.time() if now is None else now
    status = load_status(status_path)
    previous_names = set(status.get("_universe_names") or [])
    try:
        rows = list(market.universe())
    except Exception as exc:
        status["last_error"] = f"universe read failed: {exc}"
        status["checked_at"] = _now()
        save_status(status, status_path)
        return status

    names = {str(r.get("name") or "").upper() for r in rows if r.get("name")}
    held = set()
    try:
        held = {str(c).upper() for c in engine.held_coins()}
    except Exception:
        held = set()
    cooling = cooling_coins(engine, now)
    excluded = held | cooling

    new_listings = sorted(names - previous_names) if previous_names else []
    status["_universe_names"] = sorted(names)

    def usable(row: dict[str, Any]) -> bool:
        name = str(row.get("name") or "").upper()
        return (
            bool(name)
            and name not in excluded
            and float(row.get("volume_24h") or 0) >= MIN_VOLUME_24H
            and float(row.get("mark") or 0) > 0
        )

    pool = [r for r in rows if usable(r)]
    movers = sorted(pool, key=lambda r: abs(float(r.get("change_24h") or 0)), reverse=True)[:TOP_MOVERS]
    by_volume = sorted(pool, key=lambda r: float(r.get("volume_24h") or 0), reverse=True)[:8]

    # Funding extremes need the richer snapshot rows; top movers by volume get
    # one snapshot call (cached by the market layer) rather than per-coin reads.
    funding_by_coin: dict[str, float] = {}
    snap_coins = [str(r["name"]).upper() for r in by_volume[:8]]
    if snap_coins:
        try:
            snap = market.snapshot(snap_coins)
            for coin, row in snap.items():
                funding_by_coin[str(coin).upper()] = float(row.get("funding_annualized") or 0)
        except Exception:
            funding_by_coin = {}

    findings: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(row: dict[str, Any], reason: str, score: float) -> None:
        coin = str(row.get("name") or "").upper()
        if not coin or coin in seen:
            return
        seen.add(coin)
        finding: dict[str, Any] = {
            "coin": coin,
            "reason": reason,
            "score": round(float(score), 4),
            "mark": float(row.get("mark") or 0),
            "change_24h_pct": round(float(row.get("change_24h") or 0), 2),
            "volume_24h": float(row.get("volume_24h") or 0),
            "funding_annualized_pct": round(funding_by_coin.get(coin, 0.0), 2),
        }
        if coin in new_listings:
            finding["flags"] = ["new_listing"]
        findings.append(finding)

    for row in movers:
        add(row, "top_mover_24h", abs(float(row.get("change_24h") or 0)))
    for row in by_volume:
        if len(findings) >= MAX_FINDINGS:
            break
        add(row, "volume_leader", float(row.get("volume_24h") or 0) / 1_000_000.0)
    if funding_by_coin:
        extreme = sorted(funding_by_coin.items(), key=lambda kv: abs(kv[1]), reverse=True)[:3]
        row_by_coin = {str(r.get("name") or "").upper(): r for r in pool}
        for coin, funding in extreme:
            if abs(funding) >= 10.0 and coin in row_by_coin and len(findings) < MAX_FINDINGS:
                before = len(findings)
                add(row_by_coin[coin], "funding_extreme", abs(funding))
                if len(findings) > before:
                    findings[-1]["reason"] = "funding_extreme"

    # Fresh-cross enrichment for the strongest findings only (bounded reads).
    for finding in findings[:CROSS_CHECK_TOP]:
        cross = _fresh_cross(market, finding["coin"])
        if cross:
            finding["fresh_cross"] = cross
            finding["score"] = round(float(finding["score"]) + float(cross["score"]), 4)

    findings.sort(key=lambda f: float(f.get("score") or 0), reverse=True)
    status["checked_at"] = _now()
    status["last_error"] = None
    status["findings"] = findings[:MAX_FINDINGS]
    status["new_listings"] = new_listings
    status["universe_count"] = len(names)
    status["held"] = sorted(held)
    status["cooling"] = sorted(cooling)
    # Advisory local-LLM summary only (never orders/config). Fail-soft:
    # findings above are complete before the LLM is consulted.
    try:
        summary_payload = {
            "checked_at": status["checked_at"],
            "universe_count": len(names),
            "new_listings": new_listings,
            "held": sorted(held),
            "cooling": sorted(cooling),
            "findings": status["findings"][:8],
        }
        status["llm"] = llm_local.enrich_llm(
            status.get("llm"),
            llm_client,
            "You summarize PUBLIC market scan findings for a PAPER trading desk. In 3-4 brief sentences: rank the watchlist, flag risky extremes, new listings, or thin-volume names. Advisory only: no trade instructions, no invented numbers, no orders or config changes.",
            "Summarize these paper-desk scout findings:\n" + json.dumps(summary_payload, sort_keys=True),
            now_ts=now,
            now_iso=status["checked_at"],
            parse_iso=_parse_iso,
            cap=900,
        )
    except Exception as exc:  # enrich_llm never raises; belt-and-braces
        status["llm"] = {"enabled": bool(getattr(llm_client, "enabled", False)), "provider": "ollama", "error": str(exc)[:300]}
    save_status(status, status_path)
    return status


class ScoutAgent:
    """Daemon thread that runs :func:`scan_once` on a slow schedule."""

    def __init__(
        self,
        engine,
        market,
        *,
        interval_seconds: float = CHECK_SECONDS,
        initial_delay: float = INITIAL_DELAY_SECONDS,
        status_path: Path | None = None,
        llm_client=None,
    ) -> None:
        self.engine = engine
        self.market = market
        self.interval_seconds = float(interval_seconds)
        self.initial_delay = float(initial_delay)
        base = getattr(engine, "state_path", None)
        self.status_path = Path(status_path) if status_path else (
            Path(base).with_name("scout-agent.json") if base else Path("scout-agent.json")
        )
        self.llm_client = llm_client
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="scout-agent", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def status(self) -> dict[str, Any]:
        payload = load_status(self.status_path)
        payload.pop("_universe_names", None)
        return payload

    def _run(self) -> None:
        if self._stop.wait(self.initial_delay):
            return
        while not self._stop.is_set():
            try:
                scan_once(self.engine, self.market, status_path=self.status_path, llm_client=self.llm_client)
            except Exception as exc:
                try:
                    status = load_status(self.status_path)
                    status["last_error"] = str(exc)
                    status["checked_at"] = _now()
                    save_status(status, status_path)
                except Exception:
                    pass
            self._stop.wait(self.interval_seconds)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--status", action="store_true", help="print current scout status JSON")
    parser.add_argument("--once", action="store_true", help="run one scan against live local state files")
    parser.add_argument("--state", default=str(Path(__file__).resolve().parent.parent / "data" / "paper-state.json"))
    args = parser.parse_args(argv)
    status_path = Path(args.state).with_name("scout-agent.json")
    if args.status:
        payload = load_status(status_path)
        payload.pop("_universe_names", None)
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    if args.once:
        from paper_desk.engine import PaperEngine
        from paper_desk.market import HyperliquidMarket

        market = HyperliquidMarket()
        engine = PaperEngine(Path(args.state), market)
        status = scan_once(engine, market, status_path=status_path)
        status.pop("_universe_names", None)
        print(json.dumps(status, indent=2, sort_keys=True))
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
