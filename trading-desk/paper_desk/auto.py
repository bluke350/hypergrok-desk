"""Paper-only automatic desk.

The loop reads public candles and place simulated orders through ``PaperEngine``.
It has no key, no signer and no exchange-write path. Majors use all available
paper buying power at the desk's 3x cap. DEX alts are capped by visible depth
and a 0.5% equity risk budget with a wider stop, because thin books can gap.
"""

from __future__ import annotations

import datetime as dt
import threading
from typing import Any

from paper_desk.engine import AUTO_STOP_BPS, AUTO_TAKE_BPS, MAX_LEVERAGE, PaperError

AUTO_HOURS = {"1m": 2, "5m": 6, "15m": 12}
MAJORS = ("BTC", "ETH", "SOL", "HYPE")
STABLES = {"USDC", "USDT", "DAI", "USDE", "FDUSD", "PYUSD"}
DEX_MIN_VOLUME = 500_000.0
DEX_MAX_CANDIDATES = 16
DEX_STOP_BPS = 50.0
DEX_TAKE_BPS = 100.0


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
    return {
        "fast": fast_series[-1],
        "slow": slow_series[-1],
        "close": closes[-1],
        "signal": signal,
        "trend": "long" if last_delta > 0 else "short",
        "strength": abs(last_delta) / closes[-1] if closes[-1] else 0.0,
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
    return {
        "high": high,
        "low": low,
        "close": close,
        "signal": signal,
        "trend": "long" if close >= mid else "short",
        "strength": abs(close - mid) / close if close else 0.0,
    }


class AutoTrader:
    """Server-side paper bot over majors or liquid DEX movers, full 3x buying power."""

    def __init__(self, engine, market, *, tick_seconds: float = 10.0) -> None:
        self.engine = engine
        self.market = market
        self.tick_seconds = tick_seconds
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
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

    def step(self) -> dict[str, Any] | None:
        cfg = self.engine.auto_config()
        if not cfg.get("enabled"):
            return None

        mode = str(cfg.get("coin") or "DEX").upper()
        strategy = str(cfg.get("strategy") or "ema")
        interval = str(cfg.get("interval") or "1m")
        hours = AUTO_HOURS.get(interval, 2)

        if mode == "DEX":
            try:
                coins = self._dex_universe()
            except Exception as exc:
                self.engine.update_auto(last_run=_now(), last_error=f"DEX scan failed: {exc}")
                return None
        elif mode == "ALL":
            coins = list(MAJORS)
        else:
            coins = [mode]

        active = cfg.get("active_coin")
        if active and active not in coins:
            coins.append(active)
        for coin in coins:
            self.engine.allow_coin(coin)

        # Stops and resting limits still matter while the UI is closed.
        self.engine.check_pending_orders()
        self.engine.check_triggers()

        # Only mark the majors plus anything we actually hold; DEX scanning uses
        # candles, not a full market snapshot, so it stays light.
        held = self.engine.held_coins()
        snapshot = self.market.snapshot(sorted(set(MAJORS) | set(held)))
        state = self.engine.state(snapshot)

        last_fill = (state.get("fills") or [None])[0]
        if last_fill and last_fill.get("coin") in coins and last_fill.get("kind") in {
            "stop_loss",
            "take_profit",
        }:
            try:
                filled_at = dt.datetime.fromisoformat(
                    str(last_fill["ts"]).replace("Z", "+00:00")
                ).timestamp()
            except (KeyError, TypeError, ValueError):
                filled_at = 0.0
            if dt.datetime.now(dt.timezone.utc).timestamp() - filled_at < 60:
                self.engine.update_auto(
                    last_run=_now(),
                    last_signal=f"{last_fill['coin']} cooldown",
                    last_error=f"60s cooldown after {last_fill['kind']}",
                )
                return None

        positions = {row["coin"]: row for row in state["positions"]}
        if active and active not in positions:
            active = None
            self.engine.update_auto(active_coin=None)

        analyses: dict[str, dict[str, Any]] = {}
        for coin in coins:
            try:
                analysis = self._analysis(coin, strategy, interval, hours)
            except Exception:
                continue
            if analysis is not None:
                analyses[coin] = analysis
        if not analyses:
            self.engine.update_auto(
                last_run=_now(),
                last_error=f"waiting for enough {interval} candles across the {mode} universe",
            )
            return None

        current = positions.get(active) if active else None
        if current is not None:
            analysis = analyses.get(active)
            flip = analysis.get("signal") if analysis else None
            if flip and flip != current["side"]:
                closed = self.engine.close_position(active, reason="auto_flip")
                positions.pop(active, None)
                active = None
                self.engine.update_auto(active_coin=None)
            else:
                self.engine.update_auto(
                    last_run=_now(),
                    last_signal=f"{active} {current['side']}",
                    last_error=None,
                )
                return None
        else:
            closed = None

        # Rank flat coins by signal strength; only manage coins without an
        # existing manual position.
        candidates = [
            (coin, analysis)
            for coin, analysis in analyses.items()
            if coin not in positions
        ]
        candidates.sort(key=lambda item: item[1]["strength"], reverse=True)
        if not candidates:
            self.engine.update_auto(
                last_run=_now(),
                last_signal="scan",
                last_error=None,
            )
            return {"closed": closed, "opened": None}

        for coin, analysis in candidates:
            signal = analysis["signal"] or analysis["trend"]
            desired = "long" if signal == "long" else "short"
            account = self.engine.account(snapshot)
            available = float(account["buying_power"])
            if available < 10:
                self.engine.update_auto(
                    last_run=_now(),
                    last_signal=f"{coin} {desired}",
                    last_error="not enough paper buying power for another entry",
                )
                return {"closed": closed, "opened": None}

            # Majors can use the full 3x notional. DEX alts get a wider stop, a
            # 25% depth cap and a 0.5% equity risk budget because their books are
            # thinner and can gap through a 15 bps stop.
            is_major = coin in MAJORS
            stop_bps = AUTO_STOP_BPS if is_major else DEX_STOP_BPS
            take_bps = AUTO_TAKE_BPS if is_major else DEX_TAKE_BPS
            price = float(analysis["close"])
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
                levels = book.get("asks") if side == "buy" else book.get("bids")
                visible = sum(float(level[0]) * float(level[1]) for level in (levels or []))
                depth_fraction = 0.99 if is_major else 0.25
                risk_cap = (
                    float(account["equity"]) * 0.005 / (stop_bps / 10_000)
                    if account["equity"] > 0
                    else 0.0
                )
                notional = min(available, visible * depth_fraction, risk_cap)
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

            try:
                result = self.engine.place_order(
                    coin,
                    side,
                    notional,
                    leverage=effective_leverage,
                    stop_loss=stop_loss,
                    take_profit=take_profit,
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
                "stop_bps": stop_bps,
                "reason": f"{strategy}_{'cross' if analysis['signal'] else 'trend'}",
            }
            self.engine.update_auto(
                last_run=_now(),
                last_signal=f"{coin} {desired}",
                last_action=action,
                last_error=None,
                active_coin=coin,
            )
            return {"closed": closed, "opened": result}

        return {"closed": closed, "opened": None}
