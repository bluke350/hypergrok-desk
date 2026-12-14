#!/usr/bin/env python3
"""Scheduled post-XTEN newer-listing out-of-sample check.

The desk learned the NEW profile on XTEN. This watcher waits for a perp listed
after XTEN to reach 15 days, then runs the same tuned rule on that coin's first
15 days (early window) and, once there is at least a day of data after day 15,
on the day-15 onward window. Results are stored as JSON under
``data/oos-watch/`` and summarized in ``data/oos-watch.json``.

It is read-only: public candles only, no key and no exchange write. The server
starts one in-process watcher every six hours; running this file directly does
the same check once, which is convenient for cron or a manual run.

Usage:
    python3 paper_desk/oos_watch.py
    python3 paper_desk/oos_watch.py --dry-run
    python3 paper_desk/oos_watch.py --force
    python3 paper_desk/oos_watch.py --status
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

DESK_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = DESK_DIR / "data"
AGES_PATH = DATA_DIR / "listing-ages.json"
STATUS_PATH = DATA_DIR / "oos-watch.json"
RESULTS_DIR = DATA_DIR / "oos-watch"
REFERENCE = "XTEN"
MIN_AGE_DAYS = 15.0
LATE_START_DAY = 15.0
LATE_DAYS = 30.0
INTERVALS = ("15m", "1h")
CHECK_SECONDS = 6 * 3600
INITIAL_DELAY_SECONDS = 180.0
RULE = {
    "stop_bps": 100.0,
    "take_bps": 200.0,
    "confirm": 3,
    "exit_confirm": 3,
    "min_hold": 36,
    "cooldown": 36,
}


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def read_ages(path: Path = AGES_PATH) -> dict[str, float]:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return {}
    ages = payload.get("ages") if isinstance(payload, dict) else None
    if not isinstance(ages, dict):
        return {}
    return {
        str(coin): float(age)
        for coin, age in ages.items()
        if isinstance(age, (int, float))
    }


def due_coins(
    ages: dict[str, float],
    *,
    reference: str = REFERENCE,
    min_age: float = MIN_AGE_DAYS,
) -> list[tuple[str, float]]:
    """Coins younger than the reference that have reached the minimum age."""
    reference_age = ages.get(reference)
    if reference_age is None:
        return []
    selected = [
        (coin, float(age))
        for coin, age in ages.items()
        if coin != reference and float(age) >= min_age and float(age) < reference_age
    ]
    selected.sort(key=lambda item: item[1])
    return selected


def load_status(path: Path = STATUS_PATH) -> dict[str, Any]:
    default = {
        "version": 1,
        "reference": REFERENCE,
        "min_age_days": MIN_AGE_DAYS,
        "checked_at": None,
        "last_error": None,
        "runs": {},
    }
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return default
    if not isinstance(payload, dict):
        return default
    payload.setdefault("version", 1)
    payload.setdefault("reference", REFERENCE)
    payload.setdefault("min_age_days", MIN_AGE_DAYS)
    payload.setdefault("checked_at", None)
    payload.setdefault("last_error", None)
    payload.setdefault("runs", {})
    if not isinstance(payload["runs"], dict):
        payload["runs"] = {}
    return payload


def save_status(status: dict[str, Any], path: Path = STATUS_PATH) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(status, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temp, path)


def _run_completed(entry: dict[str, Any], window: str, interval: str) -> bool:
    result = entry.get("windows", {}).get(window, {}).get(interval)
    return isinstance(result, dict) and bool(result.get("ok"))


def _summarize_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return {}
    totals = payload.get("totals") if isinstance(payload, dict) else None
    normal = totals.get("normal") if isinstance(totals, dict) else None
    if not isinstance(normal, dict):
        return {}
    return {
        "trades": int(normal.get("trades") or 0),
        "wins": int(normal.get("wins") or 0),
        "net": round(float(normal.get("net") or 0.0), 2),
        "fees": round(float(normal.get("fees") or 0.0), 2),
        "max_drawdown_pct": round(float(normal.get("max_drawdown_pct") or 0.0), 2),
    }


def run_one(
    coin: str,
    window: str,
    interval: str,
    age_days: float,
    *,
    start_day: float,
    days: float,
    results_dir: Path = RESULTS_DIR,
) -> dict[str, Any]:
    """Run ``backtest_new_listings.py`` for one coin/window/interval."""
    results_dir = Path(results_dir)
    results_dir.mkdir(parents=True, exist_ok=True)
    output = results_dir / f"{coin.lower()}-{window}-{interval}.json"
    command = [
        sys.executable,
        str(DESK_DIR / "tools" / "backtest_new_listings.py"),
        "--coins",
        coin,
        "--max-age",
        "500",
        "--newer-than",
        REFERENCE,
        "--min-age",
        str(MIN_AGE_DAYS),
        "--start-day",
        f"{start_day:g}",
        "--days",
        f"{days:g}",
        "--interval",
        interval,
        "--stop-bps",
        f"{RULE['stop_bps']:g}",
        "--take-bps",
        f"{RULE['take_bps']:g}",
        "--confirm",
        str(RULE["confirm"]),
        "--exit-confirm",
        str(RULE["exit_confirm"]),
        "--min-hold",
        str(RULE["min_hold"]),
        "--cooldown",
        str(RULE["cooldown"]),
        "--json",
        str(output),
    ]
    started = time.time()
    try:
        completed = subprocess.run(
            command,
            cwd=str(DESK_DIR),
            capture_output=True,
            text=True,
            timeout=600,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "ok": False,
            "window": window,
            "interval": interval,
            "start_day": start_day,
            "days": days,
            "age_days": round(age_days, 2),
            "error": str(exc),
            "ran_at": _now(),
            "seconds": round(time.time() - started, 1),
        }
    summary = _summarize_json(output) if completed.returncode == 0 else {}
    error = "" if completed.returncode == 0 else (completed.stderr or completed.stdout).strip()[-500:]
    return {
        "ok": completed.returncode == 0,
        "window": window,
        "interval": interval,
        "start_day": start_day,
        "days": days,
        "age_days": round(age_days, 2),
        "exit_code": completed.returncode,
        "error": error,
        "path": str(output),
        "ran_at": _now(),
        "seconds": round(time.time() - started, 1),
        **summary,
    }


def check(
    *,
    force: bool = False,
    dry_run: bool = False,
    ages_path: Path = AGES_PATH,
    status_path: Path = STATUS_PATH,
    results_dir: Path = RESULTS_DIR,
) -> dict[str, Any]:
    """Run every due window once and persist the outcome."""
    ages = read_ages(ages_path)
    status = load_status(status_path)
    due = due_coins(ages)
    status["checked_at"] = _now()
    status["last_error"] = None
    if not due:
        status["note"] = (
            f"no perp listed after {REFERENCE} has reached {MIN_AGE_DAYS:.0f} days"
        )
        save_status(status, status_path)
        return status

    for coin, age in due:
        entry = status["runs"].setdefault(
            coin,
            {
                "coin": coin,
                "first_seen": _now(),
                "age_days": round(age, 2),
                "status": "pending",
                "windows": {},
            },
        )
        entry["age_days"] = round(age, 2)
        entry["last_checked"] = _now()
        entry.setdefault("windows", {})

        windows: list[tuple[str, float, float]] = [("early", 0.0, MIN_AGE_DAYS)]
        if age >= LATE_START_DAY + 1.0:
            windows.append(("late", LATE_START_DAY, LATE_DAYS))

        for window, start_day, days in windows:
            entry["windows"].setdefault(window, {})
            for interval in INTERVALS:
                if not force and _run_completed(entry, window, interval):
                    continue
                if dry_run:
                    print(
                        f"would run {coin} {window} {interval} "
                        f"(day {start_day:g}-{start_day + days:g}, age {age:.2f}d)"
                    )
                    continue
                print(f"oos-watch: running {coin} {window} {interval} at {age:.2f}d", flush=True)
                result = run_one(
                    coin,
                    window,
                    interval,
                    age,
                    start_day=start_day,
                    days=days,
                    results_dir=results_dir,
                )
                entry["windows"][window][interval] = result
                save_status(status, status_path)
                if not result.get("ok"):
                    status["last_error"] = f"{coin} {window} {interval}: {result.get('error')}"

        early_done = all(
            _run_completed(entry, "early", interval) for interval in INTERVALS
        )
        late_done = all(
            _run_completed(entry, "late", interval) for interval in INTERVALS
        )
        entry["status"] = (
            "complete"
            if early_done and late_done
            else "partial"
            if early_done
            else "pending"
        )
        if not late_done and age < LATE_START_DAY + 1.0:
            entry["next"] = (
                f"day-15 window starts at age {LATE_START_DAY + 1:.0f}d"
            )
        save_status(status, status_path)

    return status


class OOSWatcher:
    """Daemon thread that runs :func:`check` on a slow schedule."""

    def __init__(
        self,
        *,
        interval_seconds: float = CHECK_SECONDS,
        initial_delay: float = INITIAL_DELAY_SECONDS,
        ages_path: Path = AGES_PATH,
        status_path: Path = STATUS_PATH,
        results_dir: Path = RESULTS_DIR,
    ) -> None:
        self.interval_seconds = float(interval_seconds)
        self.initial_delay = float(initial_delay)
        self.ages_path = Path(ages_path)
        self.status_path = Path(status_path)
        self.results_dir = Path(results_dir)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="oos-watch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        if self._stop.wait(self.initial_delay):
            return
        while not self._stop.is_set():
            try:
                check(
                    ages_path=self.ages_path,
                    status_path=self.status_path,
                    results_dir=self.results_dir,
                )
            except Exception as exc:  # the watcher must never take the server down
                try:
                    status = load_status(self.status_path)
                    status["checked_at"] = _now()
                    status["last_error"] = str(exc)
                    save_status(status, self.status_path)
                except Exception:
                    pass
            self._stop.wait(self.interval_seconds)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="re-run completed windows")
    parser.add_argument("--dry-run", action="store_true", help="show what would run")
    parser.add_argument("--status", action="store_true", help="print the current status and exit")
    args = parser.parse_args(argv)
    if args.status:
        print(json.dumps(load_status(), indent=2, sort_keys=True))
        return 0
    status = check(force=args.force, dry_run=args.dry_run)
    print(json.dumps(status, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
