"""Paper-trading engine.

Fills walk the visible public L2 book; nothing here signs or sends an exchange
order. The account is a simplified USDC perp account: cash starts at the paper
equity, fees and realized PnL move cash, and unrealized PnL is marked to the
public mark price.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Protocol

FEE_BPS = 4.5
MAX_LEVERAGE = 3.0
MAX_POSITIONS = 3
STARTING_EQUITY = 10_000.0
STATE_VERSION = 1
MIN_NOTIONAL = 10.0


class PaperError(ValueError):
    """A paper order or state transition is not valid."""


class MarketSource(Protocol):
    def snapshot(self, coins: list[str]) -> dict[str, dict[str, Any]]: ...

    def book(self, coin: str) -> dict[str, Any]: ...


def _utc(ts: float | None = None) -> str:
    moment = dt.datetime.fromtimestamp(ts if ts is not None else time.time(), dt.timezone.utc)
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


class PaperEngine:
    def __init__(
        self,
        state_path: str | Path,
        market: MarketSource,
        *,
        starting_equity: float = STARTING_EQUITY,
        allowed_coins: tuple[str, ...] = ("BTC", "ETH", "SOL", "HYPE"),
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.state_path = Path(state_path)
        self.market = market
        self.starting_equity = float(starting_equity)
        self.allowed_coins = {coin.upper() for coin in allowed_coins}
        self.clock = clock
        self._lock = threading.RLock()
        self._state = self._load() or self._fresh()
        self._save()

    # -- persistence -------------------------------------------------------

    def _fresh(self) -> dict[str, Any]:
        now = _utc(self.clock())
        return {
            "version": STATE_VERSION,
            "created_at": now,
            "updated_at": now,
            "starting_equity": self.starting_equity,
            "cash": self.starting_equity,
            "realized_pnl": 0.0,
            "fees_paid": 0.0,
            "positions": {},
            "fills": [],
            "equity_curve": [{"t": now, "v": self.starting_equity}],
        }

    def _load(self) -> dict[str, Any] | None:
        if not self.state_path.is_file():
            return None
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
            if state.get("version") != STATE_VERSION:
                return None
            if not isinstance(state.get("positions"), dict):
                return None
            if not isinstance(state.get("fills"), list):
                return None
            return state
        except (OSError, json.JSONDecodeError, TypeError):
            return None

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.state_path.with_suffix(".tmp")
        temp.write_text(json.dumps(self._state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(temp, self.state_path)

    # -- marks -------------------------------------------------------------

    def _snapshot(self, coins: list[str] | None = None) -> dict[str, dict[str, Any]]:
        selected = list(coins or sorted(self.allowed_coins))
        try:
            return self.market.snapshot(selected)
        except Exception as exc:  # keep the API layer free of provider details
            raise PaperError(f"market data unavailable: {exc}") from exc

    def _mark(self, snapshot: dict[str, dict[str, Any]], coin: str) -> float:
        row = snapshot.get(coin)
        if not row:
            raise PaperError(f"no market data for {coin}")
        return float(row["mark"])

    def account(self, snapshot: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
        snapshot = snapshot or self._snapshot()
        unrealized = 0.0
        gross = 0.0
        margin = 0.0
        for coin, position in self._state["positions"].items():
            mark = self._mark(snapshot, coin)
            size = float(position["size"])
            entry = float(position["entry"])
            unrealized += (mark - entry) * size
            notional = abs(size) * mark
            gross += notional
            margin += notional / max(float(position["leverage"]), 1.0)
        cash = float(self._state["cash"])
        equity = cash + unrealized
        buying_power = max(0.0, equity * MAX_LEVERAGE - gross)
        realized_fills = [fill for fill in self._state["fills"] if fill.get("realized_pnl")]
        wins = sum(1 for fill in realized_fills if float(fill["realized_pnl"]) > 0)
        return {
            "starting_equity": float(self._state["starting_equity"]),
            "cash": cash,
            "equity": equity,
            "unrealized_pnl": unrealized,
            "realized_pnl": float(self._state["realized_pnl"]),
            "fees_paid": float(self._state["fees_paid"]),
            "gross_notional": gross,
            "margin_used": margin,
            "buying_power": buying_power,
            "return_pct": (equity / self.starting_equity - 1) * 100 if self.starting_equity else 0.0,
            "positions_open": len(self._state["positions"]),
            "closed_fills": len(realized_fills),
            "win_rate": (wins / len(realized_fills) * 100) if realized_fills else None,
        }

    def _touch_curve(self, equity: float) -> None:
        curve = self._state["equity_curve"]
        now = self.clock()
        last = curve[-1] if curve else None
        if last:
            try:
                last_ts = dt.datetime.fromisoformat(last["t"].replace("Z", "+00:00")).timestamp()
            except (ValueError, TypeError, KeyError):
                last_ts = 0.0
            if now - last_ts < 60:
                return
        curve.append({"t": _utc(now), "v": equity})
        del curve[:-500]

    # -- fills -------------------------------------------------------------

    @staticmethod
    def _walk(
        levels: list[tuple[float, float]],
        *,
        notional: float | None = None,
        qty: float | None = None,
    ) -> dict[str, float]:
        if not levels:
            raise PaperError("the public book is empty; try again")
        remaining_notional = float(notional or 0)
        remaining_qty = float(qty or 0)
        filled_notional = 0.0
        filled_qty = 0.0
        for price, size in levels:
            if notional is not None:
                take_notional = min(remaining_notional, price * size)
                if take_notional <= 0:
                    continue
                take_qty = take_notional / price
            else:
                take_qty = min(remaining_qty, size)
                if take_qty <= 0:
                    continue
                take_notional = take_qty * price
            filled_notional += take_notional
            filled_qty += take_qty
            if notional is not None:
                remaining_notional -= take_notional
                if remaining_notional <= 1e-9:
                    break
            else:
                remaining_qty -= take_qty
                if remaining_qty <= 1e-9:
                    break
        if filled_qty <= 0:
            raise PaperError("no visible liquidity to fill this order")
        if notional is not None and remaining_notional > max(1.0, notional * 0.005):
            covered = notional - remaining_notional
            raise PaperError(
                f"visible book covers only ${covered:,.0f} of ${notional:,.0f}; reduce the size"
            )
        if qty is not None and remaining_qty > 1e-9:
            raise PaperError("visible book cannot close the full position; reduce it manually")
        return {
            "qty": filled_qty,
            "price": filled_notional / filled_qty,
            "notional": filled_notional,
        }

    def _book_fill(self, coin: str, side: str, *, notional: float | None = None, qty: float | None = None) -> dict[str, float]:
        try:
            book = self.market.book(coin)
        except Exception as exc:
            raise PaperError(f"order book unavailable: {exc}") from exc
        levels = book.get("asks") if side == "buy" else book.get("bids")
        return self._walk(levels or [], notional=notional, qty=qty)

    # -- orders ------------------------------------------------------------

    def place_order(
        self,
        coin: str,
        side: str,
        notional: float,
        *,
        leverage: float = 1.0,
        stop_loss: float | None = None,
        take_profit: float | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            coin = str(coin).upper().strip()
            side = str(side).lower().strip()
            if coin not in self.allowed_coins:
                raise PaperError(f"{coin} is outside the paper desk's allowed markets")
            if side not in {"buy", "sell"}:
                raise PaperError("side must be buy or sell")
            try:
                notional = float(notional)
                leverage = float(leverage)
            except (TypeError, ValueError) as exc:
                raise PaperError("notional and leverage must be numbers") from exc
            if notional < MIN_NOTIONAL:
                raise PaperError(f"minimum paper order is ${MIN_NOTIONAL:.0f}")
            if not 1 <= leverage <= MAX_LEVERAGE:
                raise PaperError(f"leverage must be between 1x and {MAX_LEVERAGE:.0f}x")
            if stop_loss is not None:
                stop_loss = float(stop_loss)
                if stop_loss <= 0:
                    raise PaperError("stop loss must be positive")
            if take_profit is not None:
                take_profit = float(take_profit)
                if take_profit <= 0:
                    raise PaperError("take profit must be positive")

            snapshot = self._snapshot(sorted({coin, *self._state["positions"]}))
            equity = self.account(snapshot)["equity"]
            if equity <= 0:
                raise PaperError("paper equity is exhausted; reset the account")
            fill = self._book_fill(coin, side, notional=notional)
            return self._apply_fill(
                coin,
                side,
                fill,
                leverage=leverage,
                stop_loss=stop_loss,
                take_profit=take_profit,
                kind="market",
                snapshot=snapshot,
            )

    def _apply_fill(
        self,
        coin: str,
        side: str,
        fill: dict[str, float],
        *,
        leverage: float,
        stop_loss: float | None,
        take_profit: float | None,
        kind: str,
        snapshot: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        price = fill["price"]
        qty = fill["qty"]
        notional = fill["notional"]
        signed = qty if side == "buy" else -qty
        current = self._state["positions"].get(coin)
        old_size = float(current["size"]) if current else 0.0
        old_entry = float(current["entry"]) if current else 0.0
        new_size = old_size + signed

        same_direction = old_size == 0 or (new_size > 0) == (old_size > 0)
        opening = abs(new_size) > 1e-12 and (
            old_size == 0 or not same_direction or abs(new_size) > abs(old_size)
        )
        if current is None and abs(new_size) > 1e-12 and len(self._state["positions"]) >= MAX_POSITIONS:
            raise PaperError(f"the paper desk holds at most {MAX_POSITIONS} positions")
        if opening and abs(new_size) > 1e-12:
            equity = self.account(snapshot)["equity"]
            gross_other = 0.0
            for other_coin, position in self._state["positions"].items():
                if other_coin != coin:
                    gross_other += abs(float(position["size"])) * self._mark(snapshot, other_coin) if other_coin in snapshot else 0.0
            max_notional = max(0.0, equity * MAX_LEVERAGE - gross_other)
            if abs(new_size) * price > max_notional + 1e-6:
                raise PaperError(
                    f"order would exceed the {MAX_LEVERAGE:.0f}x paper limit "
                    f"(${abs(new_size) * price:,.0f} vs ${max_notional:,.0f} available)"
                )

        if new_size > 1e-12:
            if stop_loss is not None and stop_loss >= price:
                raise PaperError("a long stop loss must sit below the fill price")
            if take_profit is not None and take_profit <= price:
                raise PaperError("a long take profit must sit above the fill price")
        elif new_size < -1e-12:
            if stop_loss is not None and stop_loss <= price:
                raise PaperError("a short stop loss must sit above the fill price")
            if take_profit is not None and take_profit >= price:
                raise PaperError("a short take profit must sit below the fill price")

        fee = notional * FEE_BPS / 10_000
        realized = 0.0
        if current is not None and (old_size > 0) != (signed > 0):
            closed_qty = min(abs(signed), abs(old_size))
            if old_size > 0:
                realized = (price - old_entry) * closed_qty
            else:
                realized = (old_entry - price) * closed_qty

        self._state["cash"] = float(self._state["cash"]) - fee + realized
        self._state["fees_paid"] = float(self._state["fees_paid"]) + fee
        self._state["realized_pnl"] = float(self._state["realized_pnl"]) + realized

        if abs(new_size) <= 1e-12:
            self._state["positions"].pop(coin, None)
            action = "close"
        else:
            if current is None or abs(old_size) <= 1e-12:
                entry = price
                new_leverage = leverage
                action = "open"
            elif (old_size > 0) == (signed > 0):
                if abs(new_size) > abs(old_size):
                    entry = (old_entry * abs(old_size) + price * abs(signed)) / abs(new_size)
                    new_leverage = leverage
                    action = "add"
                else:
                    entry = old_entry
                    new_leverage = float(current["leverage"])
                    action = "reduce"
            else:
                entry = price
                new_leverage = leverage
                action = "flip"
            previous = current or {}
            self._state["positions"][coin] = {
                "coin": coin,
                "size": new_size,
                "entry": entry,
                "leverage": new_leverage,
                "stop_loss": stop_loss if stop_loss is not None else previous.get("stop_loss"),
                "take_profit": take_profit if take_profit is not None else previous.get("take_profit"),
                "opened_at": previous.get("opened_at") or _utc(self.clock()),
            }
            if abs(new_size) <= 1e-12:
                self._state["positions"].pop(coin, None)

        record = {
            "id": uuid.uuid4().hex[:10],
            "ts": _utc(self.clock()),
            "coin": coin,
            "side": side,
            "size": qty,
            "price": price,
            "notional": notional,
            "fee": fee,
            "realized_pnl": realized,
            "kind": kind if kind != "market" else action,
            "leverage": leverage,
        }
        self._state["fills"].append(record)
        del self._state["fills"][:-200]
        self._state["updated_at"] = _utc(self.clock())
        self._save()
        position = self._state["positions"].get(coin)
        return {
            "fill": record,
            "position": self._position_row(coin, position, snapshot[coin]) if position else None,
            "account": self.account(snapshot),
        }

    def close_position(self, coin: str, *, reason: str = "manual") -> dict[str, Any]:
        with self._lock:
            coin = str(coin).upper().strip()
            position = self._state["positions"].get(coin)
            if not position:
                raise PaperError(f"no open {coin} position")
            snapshot = self._snapshot(sorted({coin, *self._state["positions"]}))
            side = "sell" if float(position["size"]) > 0 else "buy"
            fill = self._book_fill(coin, side, qty=abs(float(position["size"])))
            return self._apply_fill(
                coin,
                side,
                fill,
                leverage=float(position["leverage"]),
                stop_loss=None,
                take_profit=None,
                kind=reason,
                snapshot=snapshot,
            )

    def check_triggers(self) -> list[dict[str, Any]]:
        """Close positions whose mark crossed their paper stop or target."""

        with self._lock:
            coins = list(self._state["positions"])
            if not coins:
                return []
            snapshot = self._snapshot(coins)
            closed: list[dict[str, Any]] = []
            for coin in coins:
                position = self._state["positions"].get(coin)
                if not position:
                    continue
                mark = self._mark(snapshot, coin)
                size = float(position["size"])
                stop = position.get("stop_loss")
                target = position.get("take_profit")
                reason = None
                if size > 0:
                    if stop is not None and mark <= float(stop):
                        reason = "stop_loss"
                    elif target is not None and mark >= float(target):
                        reason = "take_profit"
                else:
                    if stop is not None and mark >= float(stop):
                        reason = "stop_loss"
                    elif target is not None and mark <= float(target):
                        reason = "take_profit"
                if reason:
                    closed.append(self.close_position(coin, reason=reason))
            return closed

    # -- read models -------------------------------------------------------

    def _position_row(self, coin: str, position: dict[str, Any], market: dict[str, Any]) -> dict[str, Any]:
        size = float(position["size"])
        entry = float(position["entry"])
        mark = float(market["mark"])
        notional = abs(size) * mark
        unrealized = (mark - entry) * size
        margin = notional / max(float(position["leverage"]), 1.0)
        return {
            "coin": coin,
            "side": "long" if size > 0 else "short",
            "size": abs(size),
            "entry": entry,
            "mark": mark,
            "notional": notional,
            "unrealized_pnl": unrealized,
            "roe_pct": (unrealized / margin * 100) if margin > 0 else 0.0,
            "leverage": float(position["leverage"]),
            "stop_loss": position.get("stop_loss"),
            "take_profit": position.get("take_profit"),
            "opened_at": position.get("opened_at"),
        }

    def state(self, snapshot: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
        with self._lock:
            snapshot = snapshot or self._snapshot()
            account = self.account(snapshot)
            self._touch_curve(account["equity"])
            positions = [
                self._position_row(coin, position, snapshot[coin])
                for coin, position in self._state["positions"].items()
                if coin in snapshot
            ]
            return {
                "as_of": _utc(self.clock()),
                "mode": "paper",
                "account": account,
                "markets": snapshot,
                "positions": positions,
                "fills": list(reversed(self._state["fills"][-50:])),
                "equity_curve": list(self._state["equity_curve"]),
                "limits": {
                    "max_leverage": MAX_LEVERAGE,
                    "max_positions": MAX_POSITIONS,
                    "fee_bps": FEE_BPS,
                    "min_notional": MIN_NOTIONAL,
                },
            }

    def reset(self) -> None:
        with self._lock:
            self._state = self._fresh()
            self._save()
