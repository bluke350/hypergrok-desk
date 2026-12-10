"""Paper-only automatic desk.

The loop reads public candles and place simulated orders through ``PaperEngine``.
It has no key, no signer and no exchange-write path. It uses all available paper
buying power at the desk's 3x cap and attaches a tight stop so the theoretical
entry risk stays under the desk's 0.5% equity limit.
"""

from __future__ import annotations

import datetime as dt
import threading
from typing import Any

from paper_desk.engine import AUTO_STOP_BPS, AUTO_TAKE_BPS, MAX_LEVERAGE, PaperError

AUTO_HOURS = {"1m": 2, "5m": 6, "15m": 12}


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
    }


class AutoTrader:
    """Server-side paper bot: EMA 9/21 on 1m candles, full 3x buying power."""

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

    def step(self) -> dict[str, Any] | None:
        cfg = self.engine.auto_config()
        if not cfg.get("enabled"):
            return None

        coin = str(cfg.get("coin") or "BTC")
        interval = str(cfg.get("interval") or "1m")
        hours = AUTO_HOURS.get(interval, 2)

        # Stops and resting limits still matter while the UI is closed.
        self.engine.check_pending_orders()
        self.engine.check_triggers()

        state = self.engine.state()
        last_fill = (state.get("fills") or [None])[0]
        if last_fill and last_fill.get("coin") == coin and last_fill.get("kind") in {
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
                    last_signal=("short" if last_fill.get("side") == "buy" else "long"),
                    last_error=f"60s cooldown after {last_fill['kind']}",
                )
                return None

        analysis = analyze(self.market.candles(coin, interval, hours))
        if analysis is None:
            self.engine.update_auto(
                last_run=_now(),
                last_error=f"waiting for enough {interval} candles on {coin}",
            )
            return None

        positions = {row["coin"]: row for row in state["positions"]}
        current = positions.get(coin)
        signal = analysis["signal"]
        # On a fresh start, enter with the prevailing trend instead of waiting for a cross.
        if current is None:
            signal = signal or analysis["trend"]
        if signal is None:
            self.engine.update_auto(
                last_run=_now(),
                last_signal=analysis["trend"],
                last_error=None,
            )
            return None

        desired = "long" if signal == "long" else "short"
        if current is not None and current["side"] == desired:
            self.engine.update_auto(
                last_run=_now(),
                last_signal=desired,
                last_error=None,
            )
            return None

        closed = None
        if current is not None:
            closed = self.engine.close_position(coin, reason="auto_flip")

        account = self.engine.account()
        available = float(account["buying_power"])
        if available < 10:
            self.engine.update_auto(
                last_run=_now(),
                last_signal=desired,
                last_error="not enough paper buying power for another entry",
            )
            return {"closed": closed, "opened": None}

        # Full available notional at the desk cap. The stop is 15 bps from the
        # signal price, so a full 3x entry risks about 0.45% of equity at entry.
        notional = available
        price = float(analysis["close"])
        if desired == "long":
            stop_loss = price * (1 - AUTO_STOP_BPS / 10_000)
            take_profit = price * (1 + AUTO_TAKE_BPS / 10_000)
            side = "buy"
        else:
            stop_loss = price * (1 + AUTO_STOP_BPS / 10_000)
            take_profit = price * (1 - AUTO_TAKE_BPS / 10_000)
            side = "sell"

        try:
            result = self.engine.place_order(
                coin,
                side,
                notional,
                leverage=MAX_LEVERAGE,
                stop_loss=stop_loss,
                take_profit=take_profit,
            )
        except PaperError as exc:
            self.engine.update_auto(
                last_run=_now(),
                last_signal=desired,
                last_error=str(exc),
            )
            return {"closed": closed, "opened": None, "error": str(exc)}

        fill = result["fill"]
        action = {
            "ts": _now(),
            "side": desired,
            "coin": coin,
            "notional": float(fill["notional"]),
            "price": float(fill["price"]),
            "leverage": MAX_LEVERAGE,
            "reason": "ema_cross" if analysis["signal"] else "ema_trend",
        }
        self.engine.update_auto(
            last_run=_now(),
            last_signal=desired,
            last_action=action,
            last_error=None,
        )
        return {"closed": closed, "opened": result}
