"""Paper-only automatic desk.

The loop reads public candles and place simulated orders through ``PaperEngine``.
It has no key, no signer and no exchange-write path. All sleeves are capped by
visible depth and an equity risk budget (stop distance plus a gap buffer), so a
gapped stop cannot exceed the configured risk fraction. Majors keep their tighter
75/150 bps brackets and a generous depth cap; DEX alts and new listings use wider
brackets. The aggressive sizing profile raises the risk/depth budget but never the
3x paper leverage limit.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from paper_desk.engine import AUTO_STOP_BPS, AUTO_TAKE_BPS, MAX_LEVERAGE, MAX_POSITIONS, PaperError
from paper_desk.strategy_agent import choose_strategy

AUTO_HOURS = {"1m": 2, "5m": 6, "15m": 12}
# The selected interval stays primary (it owns exits, brackets and sizing).
# When flat, fresh crosses from the other two intervals are also eligible
# entries, so the desk scans all three candle intervals every tick instead
# of only the chosen one. Cached candle reads keep this cheap.
SCAN_INTERVALS = ("1m", "5m", "15m")
SCOUT_STATUS = "scout-agent.json"
SCOUT_FRESH_CROSS_BONUS = 25.0
SCOUT_NEW_LISTING_BONUS = 10.0
SCOUT_TOP_MOVER_BONUS = 5.0
SCOUT_MAX_AGE_SECONDS = 600.0
# New idea filters (test one at a time; all on for now).
# Only enter on a fresh EMA/breakout cross, not on an old trend.
FRESH_CROSS_ONLY = True
# Require the 1h trend to agree with the trade direction.
HTF_TREND_FILTER = True
# Skip coins with wide spread or thin visible book.
MAX_SPREAD_BPS = 25.0
MIN_VISIBLE_NOTIONAL = 1000.0
# Stop new entries after this realized loss in one UTC day.
DAILY_LOSS_LIMIT_PCT = 2.0
# Favour DEX and new listings over majors in candidate ranking.
DEX_PRIORITY_BONUS = 5.0
MAJORS = ("BTC", "ETH", "SOL", "HYPE")
STABLES = {"USDC", "USDT", "DAI", "USDE", "FDUSD", "PYUSD"}
DEX_MIN_VOLUME = 500_000.0
DEX_MAX_CANDIDATES = 16
# 50 bps was noise-level on 1m DEX alts (median |bar| 8-16 bps, p90 25-45 bps):
# a 50 bps stop was hit within 10 bars 18-59% of the time, and thin books gapped
# 18-82 bps past the trigger. 150/300 keeps the same 2R shape clear of one-bar
# noise; the risk cap below also budgets for gap-through-stop slippage.
DEX_STOP_BPS = 150.0
DEX_TAKE_BPS = 300.0
# Per-coin pause after a stop/take/flip on every non-NEW sleeve (NEW keeps its
# longer 36-bar rule). The old flat 60s desk pause let the bot re-enter the
# same coin minutes later (PONS was traded three times in 35 minutes).
COOLDOWN_BARS = 10
DEX_CONFIRM_BARS = 3
# Extra adverse move budgeted in the risk cap for non-major sleeves, on top of
# the stop distance: thin books fill well past the stop trigger.
GAP_BUFFER_BPS = 50.0
NEW_LISTING_DAYS = 60.0
NEW_LISTING_MIN_VOLUME = 50_000.0
NEW_LISTING_MAX_CANDIDATES = 12
NEW_LISTING_AGE_CHECKS_PER_STEP = 4
NEW_LISTING_AGE_TTL = 6 * 3600
NEW_LISTING_RETRY_SECONDS = 300
# Tuned on 1h and 15m public candles: the raw EMA cross made 827 trades in 14
# days across three listings and lost money to fees. Requiring a confirmed
# trend, holding through noise and cooling off after an exit cut that to 26
# trades with a positive net in both intervals.
NEW_STOP_BPS = 100.0
NEW_TAKE_BPS = 200.0
NEW_CONFIRM_BARS = 3
NEW_EXIT_CONFIRM_BARS = 3
NEW_MIN_HOLD_BARS = 36
NEW_COOLDOWN_BARS = 36
# The agent re-scores EMA and breakout on a cadence matched to the desk
# interval. A single four-hour review with a 120-bar window made sense on
# slower intervals, but on 1m it scored the last two hours: a fresh 25-bar
# trend could be vetoed by chop that ended an hour earlier, and the veto then
# stood for hours. On 1m the agent therefore reviews every 30 minutes over
# the last 45 bars, so it tracks the regime the entries actually trade. It
# still needs more data than the entry scan's short window.
STRATEGY_CHOICES = {"ema", "breakout", "flat"}
STRATEGY_REVIEW_SECONDS = 4 * 3600
STRATEGY_REVIEW_SECONDS_BY_INTERVAL: dict[str, int] = {
    "1m": 30 * 60,
    "5m": STRATEGY_REVIEW_SECONDS,
    "15m": STRATEGY_REVIEW_SECONDS,
}
STRATEGY_LOOKBACK_BARS: dict[str, int] = {"1m": 45, "5m": 120, "15m": 120}
STRATEGY_MIN_BARS_BY_INTERVAL: dict[str, int] = {"1m": 25, "5m": 60, "15m": 60}
STRATEGY_MIN_HOURS = {"1m": 6, "5m": 24, "15m": 72}
STRATEGY_MAX_COINS = 8
INTERVAL_SECONDS = {"1m": 60, "5m": 300, "15m": 900}
from paper_desk.sizing_tweak import SIZING_PROFILES  # noqa: E402
# "risk" is a backstop equity-loss budget at the stop distance (stop + gap
# buffer). "deploy_frac" is the primary target share of available paper
# buying power. Normal is now the smaller confidence profile (~50% deploy,
# 1% risk backstop); aggressive (~90% deploy) remains manual opt-in.


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def ema_series(values: list[float], period: int) -> list[float]:
    """Return an EMA series aligned with ``values``, starting at index period - 1."""
    if len(values) < period:
        return []
    seed = sum(values[:period]) / period
    result = [seed]
    multiplier = 2 / (period + 1)
    for value in values[period:]:
        seed = (value - seed) * multiplier + seed
        result.append(seed)
    return result


def _bar_volatility(closes: list[float], *, bars: int = 60) -> float:
    """Median absolute one-bar return over the last ``bars`` closes.

    Used to normalize signal strength: raw EMA distance scales with a coin's
    own volatility, so ranking by it systematically picked the wildest (and
    most exhausted) DEX alts over calm majors with cleaner trends.
    """
    window = closes[-bars:] if len(closes) > bars else closes
    moves = sorted(
        abs(window[i] / window[i - 1] - 1.0)
        for i in range(1, len(window))
        if window[i - 1] > 0
    )
    if not moves:
        return 0.0
    middle = len(moves) // 2
    if len(moves) % 2:
        return moves[middle]
    return (moves[middle - 1] + moves[middle]) / 2


def analyze(candles: list[dict[str, Any]], *, fast: int = 9, slow: int = 21) -> dict[str, Any] | None:
    """Return the EMA trend and a crossover signal, or None until there is enough data."""
    closes = [float(row["close"]) for row in candles if float(row.get("close") or 0) > 0]
    if len(closes) < slow + 2:
        return None
    fast_series = ema_series(closes, fast)
    slow_series = ema_series(closes, slow)
    if len(fast_series) < 2 or len(slow_series) < 2:
        return None
    # Both series end at the latest close; their recent deltas are the last two points.
    previous_delta = fast_series[-2] - slow_series[-2]
    last_delta = fast_series[-1] - slow_series[-1]
    signal = None
    if last_delta > 0 and previous_delta <= 0:
        signal = "long"
    elif last_delta < 0 and previous_delta >= 0:
        signal = "short"
    trend = "long" if last_delta > 0 else "short"
    trend_age = 1
    for fast_value, slow_value in zip(reversed(fast_series[:-1]), reversed(slow_series[:-1])):
        side = "long" if fast_value - slow_value > 0 else "short"
        if side != trend:
            break
        trend_age += 1
    strength = abs(last_delta) / closes[-1] if closes[-1] else 0.0
    vol = _bar_volatility(closes)
    return {
        "fast": fast_series[-1],
        "slow": slow_series[-1],
        "close": closes[-1],
        "signal": signal,
        "trend": trend,
        "trend_age": trend_age,
        "strength": strength,
        "vol": vol,
        # Volatility-normalized strength: ~"how many typical bars" of edge.
        # Ranking candidates by this stops the scan from always taking the
        # most volatile coin on the board.
        "score": strength / vol if vol > 0 else strength,
    }


def analyze_breakout(
    candles: list[dict[str, Any]], *, lookback: int = 20
) -> dict[str, Any] | None:
    """Return a Donchian breakout signal over the preceding ``lookback`` closes."""
    closes = [float(row["close"]) for row in candles if float(row.get("close") or 0) > 0]
    if len(closes) < lookback + 2:
        return None
    prior = closes[-(lookback + 1) : -1]
    high = max(prior)
    low = min(prior)
    close = closes[-1]
    mid = (high + low) / 2
    signal = None
    if close > high:
        signal = "long"
    elif close < low:
        signal = "short"
    trend = "long" if close >= mid else "short"
    trend_age = 1
    for index in range(len(closes) - 2, lookback - 1, -1):
        prior = closes[index - lookback : index]
        past_mid = (max(prior) + min(prior)) / 2
        side = "long" if closes[index] >= past_mid else "short"
        if side != trend:
            break
        trend_age += 1
    strength = abs(close - mid) / close if close else 0.0
    vol = _bar_volatility(closes)
    return {
        "high": high,
        "low": low,
        "close": close,
        "signal": signal,
        "trend": trend,
        "trend_age": trend_age,
        "strength": strength,
        "vol": vol,
        "score": strength / vol if vol > 0 else strength,
    }


def held_bars(position: dict[str, Any], interval: str) -> float:
    """Bars since a position opened, for the new-listing minimum hold."""
    opened = position.get("opened_at")
    seconds = INTERVAL_SECONDS.get(interval, 60)
    if not opened:
        return 10**9
    try:
        moment = dt.datetime.fromisoformat(str(opened).replace("Z", "+00:00"))
        elapsed = (dt.datetime.now(dt.timezone.utc) - moment).total_seconds()
    except (TypeError, ValueError):
        return 10**9
    return max(0.0, elapsed / seconds)


class AutoTrader:
    """Server-side paper bot over majors, DEX movers and new listings."""

    def __init__(self, engine, market, *, tick_seconds: float = 10.0) -> None:
        self.engine = engine
        self.market = market
        self.tick_seconds = tick_seconds
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        state_path = getattr(engine, "state_path", None)
        self._listing_cache_path = (
            Path(state_path).with_name("listing-ages.json") if state_path else None
        )
        self._listing_ages: dict[str, float | None] = {}
        self._listing_checked: dict[str, float] = {}
        self._listing_retry: dict[str, float] = {}
        self._last_candidates: list[dict[str, Any]] = []
        self._listing_ages, self._listing_checked = self._load_listing_cache()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="paper-auto", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def wake(self) -> None:
        self._wake.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.step()
            except Exception as exc:  # the bot must not take the HTTP server down
                try:
                    self.engine.update_auto(last_run=_now(), last_error=str(exc))
                except Exception:
                    pass
            self._wake.wait(self.tick_seconds)
            self._wake.clear()

    def _analysis(self, coin: str, strategy: str, interval: str, hours: int):
        candles = self.market.candles(coin, interval, hours)
        if strategy == "breakout":
            return analyze_breakout(candles)
        return analyze(candles)

    def _dex_universe(self) -> list[str]:
        rows = self.market.universe()
        eligible = [
            row
            for row in rows
            if row["name"].isupper()
            and row["name"] not in STABLES
            and row["volume_24h"] >= DEX_MIN_VOLUME
            and row["max_leverage"] >= int(MAX_LEVERAGE)
        ]
        by_volume = sorted(eligible, key=lambda row: row["volume_24h"], reverse=True)[:10]
        movers = sorted(
            [row for row in eligible if row["volume_24h"] >= 250_000.0],
            key=lambda row: abs(row["change_24h"]),
            reverse=True,
        )[:8]
        names: list[str] = []
        for row in by_volume + movers:
            if row["name"] not in names:
                names.append(row["name"])
        return names[:DEX_MAX_CANDIDATES]

    def _universe(
        self, mode: str
    ) -> tuple[list[str], dict[str, str], int, list[str]]:
        """Return coins, their rule sleeve, pending lookups and scan warnings.

        ``EVERY`` combines the four majors, the liquid DEX basket and the
        recent-listing scan. A failure in one sleeve must not stop the others,
        so those errors come back as warnings instead of aborting the step.
        """
        warnings: list[str] = []
        pending = 0
        if mode == "EVERY":
            coins = []
            modes = {}
            try:
                dex_coins = self._dex_universe()
            except Exception as exc:
                warnings.append(f"DEX scan failed: {exc}")
                dex_coins = []
            for coin in dex_coins:
                modes.setdefault(coin, "DEX")
                if coin not in coins:
                    coins.append(coin)
            try:
                new_coins, pending = self._new_listing_universe()
            except Exception as exc:
                warnings.append(f"new-listing scan failed: {exc}")
                new_coins = []
            for coin in new_coins:
                modes[coin] = "NEW"
                if coin not in coins:
                    coins.append(coin)
            # Majors last so DEX/new listings are favoured.
            for coin in MAJORS:
                modes.setdefault(coin, "MAJOR")
                if coin not in coins:
                    coins.append(coin)
            return coins, modes, pending, warnings
        if mode == "NEW":
            coins, pending = self._new_listing_universe()
            return coins, {coin: "NEW" for coin in coins}, pending, warnings
        if mode == "DEX":
            coins = self._dex_universe()
            return coins, {coin: "DEX" for coin in coins}, 0, warnings
        if mode == "ALL":
            coins = list(MAJORS)
            return coins, {coin: "MAJOR" for coin in coins}, 0, warnings
        return [mode], {mode: "MAJOR" if mode in MAJORS else "DEX"}, 0, warnings

    @staticmethod
    def _position_mode(
        coin: str, position: dict[str, Any], coin_modes: dict[str, str]
    ) -> str:
        """Return the rule sleeve that owns an open position."""
        profile = str(position.get("profile") or "").lower()
        if profile == "copy":
            # A copied position is owned by its source wallet, even on a
            # major: only the copy sleeve (or stop/take) may close it.
            return "COPY"
        if coin in MAJORS:
            return "MAJOR"
        if profile == "new":
            return "NEW"
        if profile in {"major", "dex"}:
            return profile.upper()
        return coin_modes.get(coin, "DEX")

    def _load_listing_cache(self) -> tuple[dict[str, float | None], dict[str, float]]:
        """Best-effort load of persisted listing ages; a bad file is ignored."""
        path = self._listing_cache_path
        if path is None or not path.is_file():
            return {}, {}
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, TypeError):
            return {}, {}
        if not isinstance(payload, dict):
            return {}, {}
        raw_ages = payload.get("ages")
        raw_checked = payload.get("checked_at")
        ages: dict[str, float | None] = {}
        if isinstance(raw_ages, dict):
            for coin, value in raw_ages.items():
                if isinstance(coin, str) and (value is None or isinstance(value, (int, float))):
                    ages[coin] = None if value is None else float(value)
        checked: dict[str, float] = {}
        if isinstance(raw_checked, dict):
            for coin, value in raw_checked.items():
                if isinstance(coin, str) and isinstance(value, (int, float)):
                    checked[coin] = float(value)
        return ages, checked

    def _save_listing_cache(self) -> None:
        path = self._listing_cache_path
        if path is None:
            return
        payload = {
            "version": 1,
            "ages": self._listing_ages,
            "checked_at": self._listing_checked,
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.with_suffix(".tmp")
            temp.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
            os.replace(temp, path)
        except OSError:
            pass

    def _new_listing_universe(self) -> tuple[list[str], int]:
        """Return perps first seen within ``NEW_LISTING_DAYS`` and a pending count.

        Age comes from the first public daily candle. The scan checks a small
        bounded number of uncached symbols per tick, quietest first, because the
        public endpoint rate-limits bursts; anything left is retried on a later
        tick and a failed lookup backs off for five minutes. Returns
        ``(names, pending)`` where pending is how many eligible markets still
        need an age lookup.
        """
        rows = self.market.universe()
        eligible = [
            row
            for row in rows
            if row["name"].isupper()
            and row["name"] not in STABLES
            and row["volume_24h"] >= NEW_LISTING_MIN_VOLUME
            and row["max_leverage"] >= int(MAX_LEVERAGE)
        ]
        eligible.sort(key=lambda row: row["volume_24h"])
        now = time.time()
        pending = 0
        fresh = 0
        matches: list[tuple[float, str]] = []
        for row in eligible:
            coin = row["name"]
            checked = self._listing_checked.get(coin)
            if checked is not None and now - checked < NEW_LISTING_AGE_TTL:
                age = self._listing_ages.get(coin)
            else:
                if now < self._listing_retry.get(coin, 0.0):
                    pending += 1
                    continue
                if fresh >= NEW_LISTING_AGE_CHECKS_PER_STEP:
                    pending += 1
                    continue
                fresh += 1
                try:
                    age = self.market.listing_age_days(coin)
                except Exception:
                    age = None
                    self._listing_retry[coin] = now + NEW_LISTING_RETRY_SECONDS
                    pending += 1
                else:
                    self._listing_checked[coin] = now
                    self._listing_ages[coin] = age
            if age is not None and age <= NEW_LISTING_DAYS:
                matches.append((age, coin))
        if fresh:
            self._save_listing_cache()
        matches.sort()
        self._last_candidates = [
            {"coin": coin, "age_days": round(age, 1)}
            for age, coin in matches[:NEW_LISTING_MAX_CANDIDATES]
        ]
        return [coin for _, coin in matches[:NEW_LISTING_MAX_CANDIDATES]], pending

    def _entry_strategy(self, state: dict[str, Any], coin: str | None) -> str:
        """Return the rule that opened ``coin``'s position, for exit management.

        When the agent stands aside it stops new entries, but an open position
        still has to be managed. The entry fill's ``meta.strategy`` keeps that
        consistent even after the agent's current pick becomes ``flat``.
        """
        if not coin:
            return "ema"
        for fill in state.get("fills") or []:
            if fill.get("coin") != coin:
                continue
            meta = fill.get("meta") if isinstance(fill.get("meta"), dict) else {}
            strategy = str(meta.get("strategy") or "").lower()
            if strategy in {"ema", "breakout"}:
                return strategy
        return "ema"

    def _strategy_for(
        self, cfg: dict[str, Any], mode: str, coins: list[str], interval: str
    ) -> str:
        """Return the effective strategy, letting the agent pick when configured."""
        pick = str(cfg.get("strategy_pick") or "ema").lower()
        if pick not in STRATEGY_CHOICES:
            pick = "ema"
        review_seconds = STRATEGY_REVIEW_SECONDS_BY_INTERVAL.get(
            interval, STRATEGY_REVIEW_SECONDS
        )
        reviewed = cfg.get("strategy_reviewed_at")
        if reviewed:
            try:
                age = time.time() - dt.datetime.fromisoformat(
                    str(reviewed).replace("Z", "+00:00")
                ).timestamp()
            except (TypeError, ValueError):
                age = review_seconds + 1
            if age < review_seconds:
                return pick

        hours = max(AUTO_HOURS.get(interval, 2), STRATEGY_MIN_HOURS.get(interval, 6))
        samples: dict[str, list[dict[str, Any]]] = {}
        for coin in coins[:STRATEGY_MAX_COINS]:
            try:
                candles = self.market.candles(coin, interval, hours)
            except Exception:
                continue
            if candles:
                samples[coin] = candles
            # The review is infrequent but scans up to eight coins; keep the
            # burst gentle so the public endpoint does not rate-limit the desk.
            time.sleep(0.2)
        choice = choose_strategy(
            samples,
            current=pick,
            lookback=STRATEGY_LOOKBACK_BARS.get(interval, 120),
            min_bars=STRATEGY_MIN_BARS_BY_INTERVAL.get(interval, 60),
        )
        self.engine.update_auto(
            strategy_pick=choice["strategy"],
            strategy_reason=choice["reason"],
            strategy_scores=choice["scores"],
            strategy_reviewed_at=_now(),
        )
        return str(choice["strategy"])

    def _copy_targets(self, cfg: dict[str, Any], state: dict[str, Any]) -> list[dict[str, Any]]:
        """Return normalized copy requests from the configured public wallets.

        Fail-closed: any read error raises so the caller opens nothing this
        tick. The desk's normal scan still runs on a copy-feed outage.
        """
        wallets = cfg.get("copy_wallets") or []
        if not cfg.get("copy_enabled") or not wallets:
            return []
        if not hasattr(self.market, "user_positions"):
            raise PaperError("market source cannot read wallet positions")
        scale = float(cfg.get("copy_scale") or 1.0)
        if scale <= 0:
            return []
        seen = cfg.get("copy_seen") if isinstance(cfg.get("copy_seen"), dict) else {}
        targets: list[dict[str, Any]] = []
        for wallet in wallets:
            address = str(wallet or "").strip().lower()
            rows, account_value = self.market.user_positions(address)
            for row in rows or []:
                coin = str(row.get("coin") or "").upper().strip()
                if not coin or coin in STABLES:
                    continue
                try:
                    notional = float(row.get("notional") or 0)
                except (TypeError, ValueError):
                    continue
                if notional <= 0:
                    continue
                # Proportional to the copied wallet's own size, so a huge
                # wallet does not turn into a huge paper position.
                desired = notional * scale
                if account_value > 0:
                    # Keep the ratio sane: never mirror more than ~3x the
                    # fraction of the wallet's account the position represents.
                    desired = min(desired, account_value * 3.0 * scale)
                entry_seen = seen if isinstance(seen, dict) else {}
                age_seconds = None
                opened = row.get("opened_at")
                if opened:
                    try:
                        age_seconds = max(0.0, time.time() - float(opened))
                    except (TypeError, ValueError):
                        age_seconds = None
                targets.append(
                    {
                        "coin": coin,
                        "side": str(row.get("side") or ("long" if float(row.get("size") or 0) > 0 else "short")),
                        "notional": desired,
                        "leverage": float(row.get("leverage") or 1.0),
                        "source_wallet": address,
                        "source_entry": float(row.get("entry") or 0),
                        "age_seconds": age_seconds,
                    }
                )
        targets.sort(key=lambda item: item["notional"], reverse=True)
        return targets

    def _cooldown_seconds(self, coin_mode: str, interval: str) -> int:
        if coin_mode == "NEW":
            return NEW_COOLDOWN_BARS * INTERVAL_SECONDS.get(interval, 60)
        return COOLDOWN_BARS * INTERVAL_SECONDS.get(interval, 60)

    def _copy_step(self, cfg: dict[str, Any], interval: str, sizing: str):
        """Mirror one public wallet position into the paper book, or None.

        Returns a step-result dict when a copy entry opened (or a copied
        position was closed because the source exited), and None when no
        copy action applies this tick so the normal scan can proceed.
        Fail-closed: exceptions propagate to the caller, never a guess entry.
        """
        targets = self._copy_targets(cfg, self.engine.state())
        state = self.engine.state()
        positions = {row["coin"]: row for row in state["positions"]}
        seen = cfg.get("copy_seen") if isinstance(cfg.get("copy_seen"), dict) else {}
        now_iso = _now()
        copied_coins = {
            coin
            for coin, row in positions.items()
            if str(row.get("profile") or "").lower() == "copy"
        }
        target_by_coin = {t["coin"]: t for t in targets}
        for coin in sorted(copied_coins):
            target = target_by_coin.get(coin)
            held = positions[coin]
            if target is None or target["side"] != held["side"]:
                self.engine.allow_coin(coin)
                closed = self.engine.close_position(coin, reason="copy_exit")
                self.engine.update_auto(
                    copy_last_run=now_iso,
                    copy_last_error=None,
                    copy_last_action={
                        "ts": now_iso,
                        "action": "close",
                        "coin": coin,
                        "reason": "source_exited",
                        "source_wallet": str(held.get("source_wallet") or cfg["copy_wallets"][0]),
                    },
                )
                return {"closed": closed, "opened": None, "copied": True}
        if not targets:
            self.engine.update_auto(copy_last_run=now_iso, copy_last_error=None)
            return None
        cooldown_until: dict[str, float] = {}
        for fill in state.get("fills") or []:
            if fill.get("kind") not in {"stop_loss", "take_profit", "auto_flip", "copy_exit"}:
                continue
            try:
                filled_at = dt.datetime.fromisoformat(str(fill["ts"]).replace("Z", "+00:00")).timestamp()
            except (KeyError, TypeError, ValueError):
                continue
            seconds = self._cooldown_seconds("DEX", interval)
            if time.time() - filled_at < seconds:
                cooldown_until.setdefault(str(fill.get("coin")), filled_at + seconds)
        account = self.engine.account()
        profile = SIZING_PROFILES.get(sizing, SIZING_PROFILES["normal"])
        for target in targets:
            coin = target["coin"]
            if coin in positions or coin in cooldown_until:
                continue
            if len(positions) >= MAX_POSITIONS:
                break
            is_major = coin in MAJORS
            stop_bps, take_bps = (AUTO_STOP_BPS, AUTO_TAKE_BPS) if is_major else (DEX_STOP_BPS, DEX_TAKE_BPS)
            try:
                self.engine.allow_coin(coin)
                snap = self.market.snapshot([coin])
                price = float(snap[coin]["mark"])
            except Exception:
                continue
            if price <= 0:
                continue
            side = "buy" if target["side"] == "long" else "sell"
            if side == "buy":
                stop_loss, take_profit = price * (1 - stop_bps / 10_000), price * (1 + take_bps / 10_000)
            else:
                stop_loss, take_profit = price * (1 + stop_bps / 10_000), price * (1 - take_bps / 10_000)
            try:
                book = self.market.book(coin)
                levels = book.get("asks") if side == "buy" else book.get("bids")
                visible = sum(float(l[0]) * float(l[1]) for l in (levels or []))
            except Exception:
                continue
            # Majors stay deep/liquid; DEX/NEW carry the gap buffer because
            # thin books have printed 18-82 bps past the trigger.
            depth_fraction = 0.99 if is_major else profile["depth"]
            risk_fraction = profile["risk"]
            risk_distance = stop_bps if is_major else (stop_bps + GAP_BUFFER_BPS)
            risk_cap = (
                float(account["equity"]) * risk_fraction / (risk_distance / 10_000)
                if risk_fraction > 0 and float(account["equity"]) > 0
                else float("inf")
            )
            notional = min(
                float(target["notional"]),
                float(account["buying_power"]) * float(profile.get("deploy_frac", 0.90)),
                visible * depth_fraction,
                risk_cap,
            )
            if notional < 10:
                continue
            leverage = max(1.0, min(MAX_LEVERAGE, notional / float(account["equity"])) if float(account["equity"]) > 0 else 1.0)
            if not self.engine.auto_config().get("enabled"):
                return None
            try:
                result = self.engine.place_order(
                    coin,
                    side,
                    notional,
                    leverage=leverage,
                    stop_loss=stop_loss,
                    take_profit=take_profit,
                    meta={
                        "profile": "copy",
                        "stop_bps": stop_bps,
                        "take_bps": take_bps,
                        "sizing": sizing,
                        "strategy": "copy",
                        "source_wallet": target["source_wallet"],
                        "source_entry": target["source_entry"],
                    },
                )
            except PaperError as exc:
                self.engine.update_auto(copy_last_run=now_iso, copy_last_error=str(exc))
                continue
            fill = result["fill"]
            seen = dict(seen) if isinstance(seen, dict) else {}
            seen[coin] = {
                "wallet": target["source_wallet"],
                "side": target["side"],
                "opened_at": now_iso,
                "source_entry": target["source_entry"],
            }
            self.engine.update_auto(
                copy_last_run=now_iso,
                copy_last_error=None,
                copy_seen=seen,
                copy_last_action={
                    "ts": now_iso,
                    "action": "open",
                    "coin": coin,
                    "side": target["side"],
                    "notional": float(fill["notional"]),
                    "price": float(fill["price"]),
                    "source_wallet": target["source_wallet"],
                    "source_entry": target["source_entry"],
                    "stop_bps": stop_bps,
                    "take_bps": take_bps,
                },
                active_coin=coin,
            )
            return {"closed": None, "opened": result, "copied": True}
        self.engine.update_auto(copy_last_run=now_iso, copy_last_error=None)
        return None

    def _scout_boosts(self) -> dict[str, float]:
        """Read scout-agent findings and return a per-coin score bonus.

        Advisory only. Fresh scout crosses/new listings get priority so the
        auto desk explores where the scout sees movement. Stale or missing
        scout data returns an empty map (fail-soft).
        """
        path = self.engine.state_path.parent / SCOUT_STATUS
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, TypeError):
            return {}
        if not isinstance(payload, dict):
            return {}
        checked = payload.get("checked_at")
        try:
            ts = dt.datetime.fromisoformat(str(checked).replace("Z", "+00:00")).timestamp()
        except (TypeError, ValueError):
            return {}
        if time.time() - ts > SCOUT_MAX_AGE_SECONDS:
            return {}
        boosts: dict[str, float] = {}
        for finding in payload.get("findings") or []:
            if not isinstance(finding, dict):
                continue
            coin = str(finding.get("coin") or "").upper()
            if not coin:
                continue
            bonus = SCOUT_TOP_MOVER_BONUS
            if finding.get("fresh_cross"):
                bonus += SCOUT_FRESH_CROSS_BONUS
            flags = finding.get("flags") or []
            reason = str(finding.get("reason") or "")
            if "new_listing" in flags or reason == "new_listing":
                bonus += SCOUT_NEW_LISTING_BONUS
            boosts[coin] = max(boosts.get(coin, 0.0), float(bonus))
        for coin in payload.get("new_listings") or []:
            name = str(coin).upper()
            if name:
                boosts[name] = max(boosts.get(name, 0.0), SCOUT_NEW_LISTING_BONUS)
        return boosts

    def step(self) -> dict[str, Any] | None:
        cfg = self.engine.auto_config()
        if not cfg.get("enabled"):
            return None

        # Protective exits must run even when a universe scan is warming up or
        # failed, so manage risk before choosing fresh entries.
        self.engine.check_pending_orders()
        self.engine.check_triggers()

        mode = str(cfg.get("coin") or "EVERY").upper()
        universe_label = "all universes" if mode == "EVERY" else mode
        configured_strategy = str(cfg.get("strategy") or "ema")
        interval = str(cfg.get("interval") or "1m")
        sizing = str(cfg.get("sizing") or "normal").lower()
        hours = AUTO_HOURS.get(interval, 2)

        # Evaluate the drawdown guard before any universe scan can fail. The
        # guard flattens the paper book and clears the auto flag itself.
        held_now = self.engine.held_coins()
        snapshot = self.market.snapshot(sorted(set(MAJORS) | set(held_now)))
        if self.engine.note_auto_equity(float(self.engine.account(snapshot)["equity"])):
            self.engine.update_auto(last_run=_now())
            return {"paused": True}

        # Public-wallet copy sleeve: mirrored entries share this desk's book,
        # risk caps, 150/300 (or major 75/150) brackets and cooldowns. It runs
        # before the EMA scan so a copied position is not lost to the agent's
        # flat gate, and it fails closed: a bad read opens nothing this tick
        # while the normal desk scan below still runs.
        if cfg.get("copy_enabled") and cfg.get("copy_wallets"):
            try:
                opened = self._copy_step(cfg, interval, sizing)
            except Exception as exc:
                self.engine.update_auto(
                    copy_last_run=_now(),
                    copy_last_error=f"copy feed unavailable: {exc}",
                )
                opened = None
            if opened is not None:
                return opened

        try:
            coins, coin_modes, pending, scan_warnings = self._universe(mode)
        except Exception as exc:
            label = "new-listing" if mode == "NEW" else "DEX"
            self.engine.update_auto(
                last_run=_now(), last_error=f"{label} scan failed: {exc}"
            )
            return None
        if mode in {"NEW", "EVERY"} and not any(
            warning.startswith("new-listing") for warning in scan_warnings
        ):
            self.engine.update_auto(
                new_listings={
                    "checked_at": _now(),
                    "pending": pending,
                    "coins": list(self._last_candidates),
                }
            )
        if not coins:
            if mode == "NEW":
                message = (
                    f"new-listing scan warming up · {pending} markets left"
                    if pending
                    else f"no perps listed in the last {NEW_LISTING_DAYS:.0f} days with enough volume"
                )
            else:
                message = f"no eligible {mode} markets right now"
            self.engine.update_auto(last_run=_now(), last_signal="scan", last_error=message)
            return None

        # A stale active_coin (for example after a manual close) must not leak
        # back into the universe and win the signal ranking. Only keep managing
        # it when it still has an open position.
        active = cfg.get("active_coin")
        if active and active not in coins and active in self.engine.held_coins():
            coins.append(active)
            coin_modes.setdefault(active, "DEX")
        for coin in coins:
            self.engine.allow_coin(coin)

        strategy = (
            self._strategy_for(cfg, mode, coins, interval)
            if configured_strategy == "auto"
            else configured_strategy
        )

        state = self.engine.state(snapshot)

        def cooldown_for(coin_mode: str) -> float:
            if coin_mode == "NEW":
                return NEW_COOLDOWN_BARS * INTERVAL_SECONDS.get(interval, 60)
            return COOLDOWN_BARS * INTERVAL_SECONDS.get(interval, 60)

        def fill_mode(fill: dict[str, Any]) -> str:
            meta = fill.get("meta") if isinstance(fill.get("meta"), dict) else {}
            if str(meta.get("profile") or "").lower() == "new":
                return "NEW"
            return coin_modes.get(str(fill.get("coin")), "DEX")

        cooldown_until: dict[str, float] = {}
        for fill in state.get("fills") or []:
            kind = fill.get("kind")
            if kind not in {"stop_loss", "take_profit", "auto_flip"}:
                continue
            try:
                filled_at = dt.datetime.fromisoformat(
                    str(fill["ts"]).replace("Z", "+00:00")
                ).timestamp()
            except (KeyError, TypeError, ValueError):
                continue
            seconds = cooldown_for(fill_mode(fill))
            if time.time() - filled_at < seconds:
                cooldown_until.setdefault(str(fill.get("coin")), filled_at + seconds)

        # Every sleeve now keeps its own per-coin cooldown after an exit (see
        # cooldown_until above); the old flat 60s desk pause is gone because it
        # allowed same-coin re-entry within minutes of a stop-out. When the
        # most recent exit is still cooling, surface that instead of a fresh
        # signal so the panel does not look stuck. Per-symbol only: a cooling
        # coin is skipped as a candidate below, but it must never idle the
        # whole desk — other coins stay tradable and an open position in a
        # different coin must still be managed this tick. (The old early
        # return here blocked every entry for the full NEW cooldown — 36
        # bars, up to ~3h on 5m — after one XTEN take-profit.)
        last_fill = (state.get("fills") or [None])[0]
        if (
            last_fill
            and last_fill.get("coin") in coins
            and last_fill.get("kind") in {"stop_loss", "take_profit"}
            and str(last_fill.get("coin")) in cooldown_until
        ):
            seconds = int(cooldown_for(fill_mode(last_fill)))
            self.engine.update_auto(
                last_run=_now(),
                last_signal=f"{last_fill['coin']} cooldown",
                last_error=f"{seconds}s cooldown after {last_fill['kind']}",
            )
            # No early return: fall through so other coins can be scanned and
            # any open position managed; `cooldown_until` below still keeps
            # this coin itself out of the entry candidates.

        positions = {row["coin"]: row for row in state["positions"]}
        if active and active not in positions:
            active = None
            self.engine.update_auto(active_coin=None)
        if active:
            coin_modes[active] = self._position_mode(
                active, positions[active], coin_modes
            )

        # Standing aside suppresses new entries only. Open positions are
        # still managed by the rule that opened them (EMA if it cannot be
        # found). With several holdings, manage every open position each tick.
        manage_strategy = strategy if strategy != "flat" else "ema"
        analyses: dict[str, dict[str, Any]] = {}
        for coin in coins:
            try:
                analysis = self._analysis(coin, manage_strategy, interval, hours)
            except Exception:
                continue
            if analysis is not None:
                analyses[coin] = analysis
        if not analyses:
            self.engine.update_auto(
                last_run=_now(),
                last_error="; ".join(scan_warnings)
                or f"waiting for enough {interval} candles across the {universe_label} universe",
            )
            return None

        # Keep modes and entry strategy per held coin.
        for held_coin in list(positions):
            coin_modes.setdefault(held_coin, "DEX")
            coin_modes[held_coin] = self._position_mode(
                held_coin, positions[held_coin], coin_modes
            )

        closed = None
        # Manage exits for all open positions, not just one active coin.
        for held_coin in list(positions):
            if held_coin not in analyses:
                continue
            pos = positions[held_coin]
            mode = coin_modes.get(held_coin, "DEX")
            if mode == "COPY":
                # Only the copy sleeve (or stop/take) closes a copied
                # position; the source wallet owns the exit decision.
                continue
            if strategy == "flat":
                ms = self._entry_strategy(state, held_coin)
            else:
                ms = strategy
            analysis = analyses.get(held_coin)
            if ms != manage_strategy:
                try:
                    alt = self._analysis(held_coin, ms, interval, hours)
                    if alt is not None:
                        analysis = alt
                except Exception:
                    pass
            if not analysis:
                continue
            exit_signal = False
            if mode == "NEW":
                exit_signal = (
                    analysis["trend"] != pos["side"]
                    and int(analysis.get("trend_age") or 0) >= NEW_EXIT_CONFIRM_BARS
                    and held_bars(pos, interval) >= NEW_MIN_HOLD_BARS
                )
            else:
                flip = analysis.get("signal")
                exit_signal = bool(flip) and flip != pos["side"]
            if exit_signal:
                try:
                    result = self.engine.close_position(held_coin, reason="auto_flip")
                    closed = result
                except Exception:
                    continue
                cooldown_until[held_coin] = time.time() + cooldown_for(mode)
                positions.pop(held_coin, None)
                if active == held_coin:
                    active = None
                    self.engine.update_auto(active_coin=None)

        if positions:
            if active is None or active not in positions:
                active = next(iter(positions))
                self.engine.update_auto(active_coin=active)

        if strategy == "flat":
            # Neither rule has a positive recent score. Keep the book flat and
            # let the next scheduled review decide when an edge is back.
            self.engine.update_auto(
                last_run=_now(),
                last_signal="stand aside · no edge",
                last_error="; ".join(scan_warnings) or None,
            )
            return {"closed": closed, "opened": None}

        if len(positions) >= MAX_POSITIONS:
            self.engine.update_auto(
                last_run=_now(),
                last_signal=f"{len(positions)} positions",
                last_error="; ".join(scan_warnings) or None,
            )
            return {"closed": closed, "opened": None}

        # Daily loss limit: stop new entries after a bad UTC day.
        day = _now()[:10]
        day_net = 0.0
        for fill in state.get("fills") or []:
            ts = str(fill.get("ts") or "")
            if not ts.startswith(day):
                continue
            day_net += float(fill.get("realized_pnl") or 0.0) - float(fill.get("fee") or 0.0)
        account_now = self.engine.account(snapshot)
        equity_now = float(account_now.get("equity") or 0.0)
        day_limit = -abs(DAILY_LOSS_LIMIT_PCT) / 100.0 * equity_now if equity_now > 0 else 0.0
        if equity_now > 0 and day_net <= day_limit:
            self.engine.update_auto(
                last_run=_now(),
                last_signal="daily loss limit",
                last_error=f"daily net {day_net:.2f} USD hit {DAILY_LOSS_LIMIT_PCT:.2f}% limit",
            )
            return {"closed": closed, "opened": None}

        # Rank flat coins by volatility-normalized score (trend strength in
        # units of the coin's own typical bar); only manage coins without an
        # existing manual position. Ranking by raw strength systematically
        # selected the wildest DEX alt over a steadier major trend.
        candidates = [
            (coin, analysis)
            for coin, analysis in analyses.items()
            if coin not in positions
        ]
        scout_boosts = self._scout_boosts()
        def _rank(item):
            coin, an = item
            bonus = scout_boosts.get(coin, 0.0)
            if coin_modes.get(coin, "DEX") != "MAJOR":
                bonus += DEX_PRIORITY_BONUS
            return an.get("score", an["strength"]) + bonus
        candidates.sort(key=_rank, reverse=True)
        # Multi-interval scan: pool fresh-cross candidates from the other two
        # intervals ahead of primary trend-following entries. Exits, brackets
        # and sizing still belong to the selected interval; a slower-interval
        # entry is then managed by the primary rule like any other position.
        # Only fresh crosses qualify here (trend-only entries would triple
        # turnover), and coins already tried on the primary interval keep
        # their primary analysis. Per-coin cooldowns still apply below.
        primary_candidates = list(candidates)
        cross_pool: list[tuple[str, dict[str, Any]]] = []
        if strategy != "flat":
            for other_interval in SCAN_INTERVALS:
                if other_interval == interval:
                    continue
                for coin, _ in primary_candidates:
                    if coin in cooldown_until:
                        continue
                    try:
                        other = self._analysis(
                            coin, strategy, other_interval,
                            AUTO_HOURS.get(other_interval, 2),
                        )
                    except Exception:
                        continue
                    if other is not None and other.get("signal"):
                        other = dict(other)
                        other["interval"] = other_interval
                        cross_pool.append((coin, other))
            cross_pool.sort(
                key=lambda item: item[1].get("score", item[1]["strength"]) + scout_boosts.get(item[0], 0.0),
                reverse=True,
            )
        seen_candidates: set[str] = set()
        ordered_candidates: list[tuple[str, dict[str, Any]]] = []
        for coin, analysis in cross_pool + primary_candidates:
            if coin in seen_candidates:
                continue
            seen_candidates.add(coin)
            ordered_candidates.append((coin, analysis))
        candidates = ordered_candidates
        if not candidates:
            self.engine.update_auto(
                last_run=_now(),
                last_signal="scan",
                last_error="; ".join(scan_warnings) or None,
            )
            return {"closed": closed, "opened": None}

        for coin, analysis in candidates:
            coin_mode = coin_modes.get(coin, "DEX")
            # Every sleeve respects its per-coin cooldown (NEW keeps 36 bars,
            # the rest 10). DEX/NEW primary entries also need a confirmed
            # trend (3 bars): on 1m a one-bar flicker is noise. A pooled
            # slower-interval candidate is only ever a *fresh cross*, though
            # — the cross itself is the confirmation, and its trend_age is
            # 1 by construction — so the trend-age gate applies to primary
            # (selected-interval) analyses only.
            if coin in cooldown_until:
                continue
            if analysis.get("interval") is None:
                if coin_mode == "NEW":
                    if int(analysis.get("trend_age") or 0) < NEW_CONFIRM_BARS:
                        continue
                elif coin_mode == "DEX":
                    if int(analysis.get("trend_age") or 0) < DEX_CONFIRM_BARS:
                        continue
            signal = analysis.get("signal")
            if FRESH_CROSS_ONLY and not signal:
                continue
            if not signal:
                signal = analysis.get("trend")
            if not signal:
                continue
            desired = "long" if signal == "long" else "short"
            # A slower-interval cross enters in the cross direction even if
            # the primary interval's trend currently leans the other way;
            # the primary rule manages the exit from here.
            entry_interval = str(analysis.get("interval") or interval)

            if HTF_TREND_FILTER:
                try:
                    htf = self._analysis(coin, strategy, "1h", 72)
                except Exception:
                    htf = None
                if htf is None or htf.get("trend") != desired:
                    continue
            account = self.engine.account(snapshot)
            available = float(account["buying_power"])
            if available < 10:
                self.engine.update_auto(
                    last_run=_now(),
                    last_signal=f"{coin} {desired}",
                    last_error="not enough paper buying power for another entry",
                )
                return {"closed": closed, "opened": None}

            # Majors can use a deep fraction of the visible book, but every
            # sleeve now respects the same equity risk budget. The old major
            # path (depth 0.99, risk 0.0 = uncapped) let a $100 account take
            # ~$300 notional at 3x against a 15 bps stop, so a routine gap
            # stop-out cost far more than the configured risk fraction.
            # DEX alts and new listings get a wider stop plus a depth cap
            # because their books are thinner and can gap through a 15 bps
            # stop. Aggressive sizing raises those caps but never the 3x
            # paper leverage limit.
            is_major = coin in MAJORS
            if coin_mode == "NEW":
                stop_bps, take_bps = NEW_STOP_BPS, NEW_TAKE_BPS
            elif is_major:
                stop_bps, take_bps = AUTO_STOP_BPS, AUTO_TAKE_BPS
            else:
                stop_bps, take_bps = DEX_STOP_BPS, DEX_TAKE_BPS
            profile = SIZING_PROFILES.get(sizing, SIZING_PROFILES["normal"])
            price = float(analysis["close"])
            # A pooled slower-interval close can lag the live mark; bracket
            # off the live snapshot price when we have it so the stop/take
            # sit on the correct side of the actual fill.
            snap_row = snapshot.get(coin) if isinstance(snapshot, dict) else None
            if snap_row and float(snap_row.get("mark") or 0) > 0:
                price = float(snap_row["mark"])
            if desired == "long":
                stop_loss = price * (1 - stop_bps / 10_000)
                take_profit = price * (1 + take_bps / 10_000)
                side = "buy"
            else:
                stop_loss = price * (1 + stop_bps / 10_000)
                take_profit = price * (1 - take_bps / 10_000)
                side = "sell"

            try:
                book = self.market.book(coin)
                bids = book.get("bids") or []
                asks = book.get("asks") or []
                if bids and asks:
                    best_bid = float(bids[0][0])
                    best_ask = float(asks[0][0])
                    mid = (best_bid + best_ask) / 2 if (best_bid + best_ask) > 0 else 0.0
                    spread_bps = ((best_ask - best_bid) / mid * 10_000) if mid > 0 else 9999.0
                else:
                    spread_bps = 9999.0
                if spread_bps > MAX_SPREAD_BPS:
                    continue
                levels = asks if side == "buy" else bids
                visible = sum(float(level[0]) * float(level[1]) for level in (levels or []))
                if visible < MIN_VISIBLE_NOTIONAL:
                    continue
                depth_fraction = 0.99 if is_major else profile["depth"]
                risk_fraction = profile["risk"]
                # Budget for the stop plus a gap-through slippage buffer on
                # non-major sleeves: observed DEX fills landed 18-82 bps past
                # the trigger, so sizing to the trigger alone understates risk.
                # Majors use the stop distance only (liquid book) so the desk
                # can deploy the requested ~90% of available paper buying power.
                risk_distance_bps = stop_bps if is_major else (stop_bps + GAP_BUFFER_BPS)
                risk_cap = (
                    float(account["equity"]) * risk_fraction / (risk_distance_bps / 10_000)
                    if risk_fraction > 0 and float(account["equity"]) > 0
                    else float("inf")
                )
                # Deploy profile deploy_frac (normal ~50%, aggressive ~90%)
                # by default; depth and the risk cap keep thin/volatile
                # names from over-sizing.
                notional = min(available * float(profile.get("deploy_frac", 0.90)), visible * depth_fraction, risk_cap)
            except Exception:
                continue
            if notional < 10:
                continue
            effective_leverage = max(
                1.0,
                min(MAX_LEVERAGE, notional / float(account["equity"]))
                if float(account["equity"]) > 0
                else 1.0,
            )

            # A kill switch can land while this step is scanning. Re-read the
            # flag right before entry so an in-flight step cannot reopen a
            # position after the desk was flattened.
            if not self.engine.auto_config().get("enabled"):
                return {"closed": closed, "opened": None}

            if mode == "EVERY":
                profile = "new" if coin_mode == "NEW" else ("major" if is_major else "dex")
            else:
                profile = "new" if mode == "NEW" else mode.lower()

            try:
                result = self.engine.place_order(
                    coin,
                    side,
                    notional,
                    leverage=effective_leverage,
                    stop_loss=stop_loss,
                    take_profit=take_profit,
                    meta={
                        "profile": profile,
                        "stop_bps": stop_bps,
                        "take_bps": take_bps,
                        "sizing": sizing,
                        "strategy": strategy,
                    },
                )
            except PaperError as exc:
                self.engine.update_auto(
                    last_run=_now(),
                    last_signal=f"{coin} {desired}",
                    last_error=str(exc),
                )
                continue

            fill = result["fill"]
            action = {
                "ts": _now(),
                "side": desired,
                "coin": coin,
                "notional": float(fill["notional"]),
                "price": float(fill["price"]),
                "leverage": effective_leverage,
                "strategy": strategy,
                "sizing": sizing,
                "stop_bps": stop_bps,
                "score": float(analysis.get("score") or 0.0),
                "trend_age": int(analysis.get("trend_age") or 0),
                "reason": f"{strategy}_{'cross' if analysis['signal'] else 'trend'}",
                "interval": entry_interval,
            }
            self.engine.update_auto(
                last_run=_now(),
                last_signal=f"{coin} {desired}",
                last_action=action,
                last_error=None,
                active_coin=coin,
            )
            return {"closed": closed, "opened": result}

        if not positions:
            # No position and no entry: do not leave a closed coin's old
            # side/name on the panel as if it were still the live signal.
            self.engine.update_auto(
                last_run=_now(),
                last_signal="scan",
                last_error="; ".join(scan_warnings) or None,
            )
        return {"closed": closed, "opened": None}
