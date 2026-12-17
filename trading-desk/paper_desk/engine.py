"""Paper-trading engine.

Fills walk the visible public L2 book; nothing here signs or sends an exchange
order. The account is a simplified USDC perp account: cash starts at the paper
equity, fees and realized PnL move cash, and unrealized PnL is marked to the
public mark price.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Protocol

FEE_BPS = 4.5
MAX_LEVERAGE = 3.0
MAX_POSITIONS = 10
STARTING_EQUITY = 1000.0
STATE_VERSION = 1
MIN_NOTIONAL = 10.0
AUTO_INTERVALS = {"1m", "5m", "15m"}
AUTO_STRATEGIES = {"ema", "breakout", "auto"}
AUTO_SIZING = {"normal", "aggressive"}
# Majors: 75/150 (2R, 2026-12-13). The old 15/45 bracket sat inside one
# median 15m bar (18-31 bps) and below a 9 bps round-trip fee, so noise
# stopped most major trades and fees ate the rest (23% wins live). At
# 75/150 the gated 15m backtest on BTC/ETH/SOL/HYPE went from about
# -$16k to -$3k on $40k over 30 days, in both halves. Same 2R shape.
# Risk backstop still caps size at 1% of equity at the stop distance.
AUTO_STOP_BPS = 75.0
AUTO_TAKE_BPS = 150.0
DEFAULT_MAX_DRAWDOWN_PCT = 10.0
# Public-wallet copy sleeve. Wallets are public addresses (observable on
# every trader profile); the desk only reads their positions and mirrors
# them into the paper book. No login, token, key or account is involved.
COPY_MAX_WALLETS = 3
COPY_DEFAULT_SCALE = 1.0
COPY_MIN_SCALE = 0.0
COPY_MAX_SCALE = 3.0
_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


class PaperError(ValueError):
    """A paper order or state transition is not valid."""


class AutoConflict(PaperError):
    """A client tried to save settings from a stale copy of the auto config."""


class ResetConflict(PaperError):
    """A client tried to reset the account from a stale copy of its state."""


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
        self.last_trigger_errors: list[dict[str, str]] = []
        self._save()

    # -- persistence -------------------------------------------------------

    def _fresh(self) -> dict[str, Any]:
        now = _utc(self.clock())
        return {
            "version": STATE_VERSION,
            "revision": 0,
            "created_at": now,
            "updated_at": now,
            "starting_equity": self.starting_equity,
            "cash": self.starting_equity,
            "realized_pnl": 0.0,
            "fees_paid": 0.0,
            "positions": {},
            "fills": [],
            "orders": [],
            "auto": {
                "enabled": False,
                "revision": 0,
                "coin": "EVERY",
                "strategy": "ema",
                "strategy_pick": None,
                "strategy_reason": None,
                "strategy_scores": None,
                "strategy_reviewed_at": None,
                "sizing": "normal",
                "active_coin": None,
                "interval": "1m",
                "leverage": MAX_LEVERAGE,
                "last_run": None,
                "last_signal": None,
                "last_action": None,
                "last_error": None,
                "max_drawdown_pct": DEFAULT_MAX_DRAWDOWN_PCT,
                "equity_peak": None,
                "paused_reason": None,
                "paused_at": None,
                "paused_drawdown_pct": None,
                "new_listings": None,
                "copy_enabled": False,
                "copy_wallets": [],
                "copy_scale": COPY_DEFAULT_SCALE,
                "copy_last_run": None,
                "copy_last_action": None,
                "copy_last_error": None,
                "copy_seen": {},
            },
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
            state.setdefault("revision", 0)
            state.setdefault("orders", [])
            if not isinstance(state["orders"], list):
                return None
            for order in state["orders"]:
                order.setdefault("status", "working")
            auto = state.setdefault("auto", {})
            auto.setdefault("enabled", False)
            auto.setdefault("revision", 0)
            auto.setdefault("coin", "EVERY")
            auto.setdefault("strategy", "ema")
            auto.setdefault("strategy_pick", None)
            auto.setdefault("strategy_reason", None)
            auto.setdefault("strategy_scores", None)
            auto.setdefault("strategy_reviewed_at", None)
            auto.setdefault("sizing", "normal")
            auto.setdefault("active_coin", None)
            auto.setdefault("interval", "1m")
            auto.setdefault("leverage", MAX_LEVERAGE)
            auto.setdefault("last_run", None)
            auto.setdefault("last_signal", None)
            auto.setdefault("last_action", None)
            auto.setdefault("last_error", None)
            auto.setdefault("max_drawdown_pct", DEFAULT_MAX_DRAWDOWN_PCT)
            auto.setdefault("equity_peak", None)
            auto.setdefault("paused_reason", None)
            auto.setdefault("paused_at", None)
            auto.setdefault("paused_drawdown_pct", None)
            auto.setdefault("new_listings", None)
            auto.setdefault("copy_enabled", False)
            auto.setdefault("copy_wallets", [])
            auto.setdefault("copy_scale", COPY_DEFAULT_SCALE)
            auto.setdefault("copy_last_run", None)
            auto.setdefault("copy_last_action", None)
            auto.setdefault("copy_last_error", None)
            auto.setdefault("copy_seen", {})
            return state
        except (OSError, json.JSONDecodeError, TypeError):
            return None

    def _bump_revision(self) -> None:
        self._state["revision"] = int(self._state.get("revision") or 0) + 1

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

    def _ensure_snapshot(
        self,
        snapshot: dict[str, dict[str, Any]] | None,
        coins: list[str],
    ) -> dict[str, dict[str, Any]]:
        """Return ``snapshot`` if it covers ``coins``, else fetch the missing ones.

        Lets the server fetch one snapshot per ``/api/state`` request and
        reuse it for trigger/pending checks instead of re-fetching the whole
        universe (with every coin's order book) two or three times per poll.
        When a fetch is needed it covers the caller's coins plus any held
        coins, matching what ``account``/``_apply_fill`` will look up.
        """
        if snapshot is not None and all(coin in snapshot for coin in coins):
            # Held coins not in `coins` are still looked up by account()/fills
            # inside close_position; fetch the union only if something held
            # is actually missing.
            held = set(self._state.get("positions", {}))
            if held.issubset(snapshot.keys()):
                return snapshot
        needed = sorted(set(coins) | set(self._state.get("positions", {})))
        fetched = self._snapshot(needed)
        if snapshot:
            merged = dict(snapshot)
            merged.update(fetched)
            return merged
        return fetched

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
        reserved = self._reserved_notional()
        buying_power = max(0.0, equity * MAX_LEVERAGE - gross - reserved)
        working_orders = [
            order for order in self._state.get("orders", []) if order.get("status") == "working"
        ]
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
            "reserved_notional": reserved,
            "pending_orders": len(working_orders),
            "buying_power": buying_power,
            "return_pct": (equity / self.starting_equity - 1) * 100 if self.starting_equity else 0.0,
            "positions_open": len(self._state["positions"]),
            "closed_fills": len(realized_fills),
            "win_rate": (wins / len(realized_fills) * 100) if realized_fills else None,
        }

    def _reserved_notional(self, exclude_order_id: str | None = None) -> float:
        """Gross notional reserved by working orders, optionally excluding one."""
        total = 0.0
        for order in self._state.get("orders", []):
            if order.get("status") != "working" or order.get("id") == exclude_order_id:
                continue
            total += float(order.get("qty", 0)) * float(order.get("limit_price", 0))
        return total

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
        allow_partial: bool = False,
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
        if qty is not None and remaining_qty > 1e-9 and not allow_partial:
            raise PaperError("visible book cannot close the full position; reduce it manually")
        return {
            "qty": filled_qty,
            "price": filled_notional / filled_qty,
            "notional": filled_notional,
        }

    def _book_fill(
        self,
        coin: str,
        side: str,
        *,
        notional: float | None = None,
        qty: float | None = None,
        limit: float | None = None,
        allow_partial: bool = False,
    ) -> dict[str, float]:
        try:
            book = self.market.book(coin)
        except Exception as exc:
            raise PaperError(f"order book unavailable: {exc}") from exc
        levels = book.get("asks") if side == "buy" else book.get("bids")
        if limit is not None:
            if side == "buy":
                levels = [(price, size) for price, size in (levels or []) if price <= limit]
            else:
                levels = [(price, size) for price, size in (levels or []) if price >= limit]
        return self._walk(
            levels or [], notional=notional, qty=qty, allow_partial=allow_partial
        )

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
        meta: dict[str, Any] | None = None,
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
                meta=meta,
            )

    def place_limit_order(
        self,
        coin: str,
        side: str,
        notional: float,
        limit_price: float,
        *,
        leverage: float = 1.0,
        stop_loss: float | None = None,
        take_profit: float | None = None,
    ) -> dict[str, Any]:
        """Place a GTC limit order, filling immediately only if the book crosses."""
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
                limit_price = float(limit_price)
            except (TypeError, ValueError) as exc:
                raise PaperError("notional, limit price and leverage must be numbers") from exc
            if notional < MIN_NOTIONAL:
                raise PaperError(f"minimum paper order is ${MIN_NOTIONAL:.0f}")
            if not 1 <= leverage <= MAX_LEVERAGE:
                raise PaperError(f"leverage must be between 1x and {MAX_LEVERAGE:.0f}x")
            if limit_price <= 0:
                raise PaperError("limit price must be positive")
            if stop_loss is not None:
                stop_loss = float(stop_loss)
                if stop_loss <= 0:
                    raise PaperError("stop loss must be positive")
            if take_profit is not None:
                take_profit = float(take_profit)
                if take_profit <= 0:
                    raise PaperError("take profit must be positive")
            if side == "buy":
                if stop_loss is not None and stop_loss >= limit_price:
                    raise PaperError("a long stop loss must sit below the limit price")
                if take_profit is not None and take_profit <= limit_price:
                    raise PaperError("a long take profit must sit above the limit price")
            else:
                if stop_loss is not None and stop_loss <= limit_price:
                    raise PaperError("a short stop loss must sit above the limit price")
                if take_profit is not None and take_profit >= limit_price:
                    raise PaperError("a short take profit must sit below the limit price")

            qty = notional / limit_price
            snapshot = self._snapshot(sorted({coin, *self._state["positions"]}))
            account = self.account(snapshot)
            if account["equity"] <= 0:
                raise PaperError("paper equity is exhausted; reset the account")
            reserve = qty * limit_price
            if reserve > account["buying_power"] + 1e-6:
                raise PaperError(
                    f"order reserves ${reserve:,.0f} but only ${account['buying_power']:,.0f} is available"
                )

            order = {
                "id": "ord_" + uuid.uuid4().hex[:10],
                "created_at": _utc(self.clock()),
                "coin": coin,
                "side": side,
                "qty": qty,
                "limit_price": limit_price,
                "notional": reserve,
                "leverage": leverage,
                "stop_loss": stop_loss,
                "take_profit": take_profit,
                "status": "working",
            }

            try:
                fill = self._book_fill(coin, side, qty=qty, limit=limit_price)
            except PaperError:
                fill = None
            if fill:
                result = self._apply_fill(
                    coin,
                    side,
                    fill,
                    leverage=leverage,
                    stop_loss=stop_loss,
                    take_profit=take_profit,
                    kind="limit",
                    snapshot=snapshot,
                )
                order["status"] = "filled"
                order["filled_at"] = _utc(self.clock())
                order["fill_id"] = result["fill"]["id"]
                self._state["orders"].append(order)
                self._prune_orders()
                self._save()
                result["order"] = dict(order)
                return result

            self._state["orders"].append(order)
            self._prune_orders()
            self._bump_revision()
            self._save()
            return {
                "order": dict(order),
                "fill": None,
                "position": None,
                "account": self.account(snapshot),
            }

    def _match_order(
        self, order: dict[str, Any], snapshot: dict[str, dict[str, Any]]
    ) -> dict[str, Any] | None:
        """Try to fill one working order; leave it working if the book cannot fill it."""
        try:
            fill = self._book_fill(
                order["coin"],
                order["side"],
                qty=float(order["qty"]),
                limit=float(order["limit_price"]),
            )
        except PaperError:
            return None
        try:
            result = self._apply_fill(
                order["coin"],
                order["side"],
                fill,
                leverage=float(order["leverage"]),
                stop_loss=order.get("stop_loss"),
                take_profit=order.get("take_profit"),
                kind="limit",
                snapshot=snapshot,
                exclude_order_id=order["id"],
            )
        except PaperError:
            return None
        order["status"] = "filled"
        order["filled_at"] = _utc(self.clock())
        order["fill_id"] = result["fill"]["id"]
        self._prune_orders()
        result["account"] = self.account(snapshot)
        result["order"] = dict(order)
        self._save()
        return result

    def check_pending_orders(
        self, snapshot: dict[str, dict[str, Any]] | None = None
    ) -> list[dict[str, Any]]:
        """Fill working limits that the public book now crosses."""
        with self._lock:
            working = [
                order
                for order in self._state.get("orders", [])
                if order.get("status") == "working"
            ]
            if not working:
                return []
            coins = {order["coin"] for order in working} | set(self._state["positions"])
            needed = sorted(coins)
            snapshot = self._ensure_snapshot(snapshot, needed)
            filled: list[dict[str, Any]] = []
            for order in working:
                result = self._match_order(order, snapshot)
                if result:
                    filled.append(result)
            return filled

    def cancel_order(self, order_id: str) -> dict[str, Any]:
        with self._lock:
            order_id = str(order_id or "")
            for order in self._state.get("orders", []):
                if order.get("id") == order_id and order.get("status") == "working":
                    order["status"] = "cancelled"
                    order["cancelled_at"] = _utc(self.clock())
                    self._prune_orders()
                    self._bump_revision()
                    self._save()
                    return {"order": dict(order), "account": self.account()}
            raise PaperError("working order not found")

    def _prune_orders(self) -> None:
        orders = self._state.get("orders", [])
        working = [order for order in orders if order.get("status") == "working"]
        terminal = [order for order in orders if order.get("status") != "working"][-40:]
        self._state["orders"] = terminal + working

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
        exclude_order_id: str | None = None,
        meta: dict[str, Any] | None = None,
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
            reserved_other = self._reserved_notional(exclude_order_id)
            max_notional = max(0.0, equity * MAX_LEVERAGE - gross_other - reserved_other)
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
            profile = (meta or {}).get("profile") or previous.get("profile")
            source_wallet = (meta or {}).get("source_wallet") or previous.get("source_wallet")
            self._state["positions"][coin] = {
                "coin": coin,
                "size": new_size,
                "entry": entry,
                "leverage": new_leverage,
                "stop_loss": stop_loss if stop_loss is not None else previous.get("stop_loss"),
                "take_profit": take_profit if take_profit is not None else previous.get("take_profit"),
                "opened_at": previous.get("opened_at") or _utc(self.clock()),
                "profile": profile,
                "source_wallet": source_wallet,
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
        if meta:
            record["meta"] = {
                str(key): value for key, value in meta.items() if value is not None
            }
        self._state["fills"].append(record)
        del self._state["fills"][:-200]
        self._state["updated_at"] = _utc(self.clock())
        self._bump_revision()
        self._save()
        position = self._state["positions"].get(coin)
        return {
            "fill": record,
            "position": self._position_row(coin, position, snapshot[coin]) if position else None,
            "account": self.account(snapshot),
        }

    def close_position(
        self,
        coin: str,
        *,
        reason: str = "manual",
        allow_partial: bool = False,
        snapshot: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            coin = str(coin).upper().strip()
            position = self._state["positions"].get(coin)
            if not position:
                raise PaperError(f"no open {coin} position")
            snapshot = self._ensure_snapshot(
                snapshot, sorted({coin, *self._state["positions"]})
            )
            side = "sell" if float(position["size"]) > 0 else "buy"
            fill = self._book_fill(
                coin,
                side,
                qty=abs(float(position["size"])),
                allow_partial=allow_partial,
            )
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

    def check_triggers(
        self, snapshot: dict[str, dict[str, Any]] | None = None
    ) -> list[dict[str, Any]]:
        """Close positions whose mark crossed their paper stop or target."""

        with self._lock:
            coins = list(self._state["positions"])
            if not coins:
                return []
            snapshot = self._ensure_snapshot(snapshot, coins)
            closed: list[dict[str, Any]] = []
            errors: list[dict[str, str]] = []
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
                    # Thin alt books often cover only part of a position. Take
                    # what is visible and leave the rest protected; a failed
                    # protective close must never take the whole state feed down.
                    try:
                        closed.append(
                            self.close_position(
                                coin, reason=reason, allow_partial=True, snapshot=snapshot
                            )
                        )
                    except PaperError as exc:
                        errors.append({"coin": coin, "reason": reason, "error": str(exc)})
            self.last_trigger_errors = errors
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
            "profile": position.get("profile"),
            "source_wallet": position.get("source_wallet") or ((position.get("meta") or {}).get("source_wallet") if isinstance(position.get("meta"), dict) else None),
        }

    def _order_row(self, order: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": order["id"],
            "created_at": order["created_at"],
            "coin": order["coin"],
            "side": order["side"],
            "qty": float(order["qty"]),
            "limit_price": float(order["limit_price"]),
            "notional": float(order["notional"]),
            "leverage": float(order["leverage"]),
            "stop_loss": order.get("stop_loss"),
            "take_profit": order.get("take_profit"),
            "status": order.get("status", "working"),
        }

    def daily_pnl(self) -> list[dict[str, Any]]:
        """Aggregate fills into UTC days for the paper journal."""
        buckets: dict[str, dict[str, Any]] = {}
        for fill in self._state["fills"]:
            day = str(fill.get("ts", ""))[:10]
            if len(day) != 10:
                continue
            row = buckets.setdefault(
                day,
                {
                    "date": day,
                    "fills": 0,
                    "volume_usd": 0.0,
                    "realized_pnl": 0.0,
                    "fees": 0.0,
                    "wins": 0,
                    "losses": 0,
                },
            )
            realized = float(fill.get("realized_pnl") or 0)
            row["fills"] += 1
            row["volume_usd"] += float(fill.get("notional") or 0)
            row["realized_pnl"] += realized
            row["fees"] += float(fill.get("fee") or 0)
            if realized > 0:
                row["wins"] += 1
            elif realized < 0:
                row["losses"] += 1
        rows: list[dict[str, Any]] = []
        for row in buckets.values():
            closed = row["wins"] + row["losses"]
            rows.append(
                {
                    "date": row["date"],
                    "fills": row["fills"],
                    "volume_usd": row["volume_usd"],
                    "realized_pnl": row["realized_pnl"],
                    "fees": row["fees"],
                    "net_pnl": row["realized_pnl"] - row["fees"],
                    "win_rate": (row["wins"] / closed * 100) if closed else None,
                }
            )
        return sorted(rows, key=lambda row: row["date"], reverse=True)

    def daily_pnl_csv(self) -> str:
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(
            ["date", "fills", "volume_usd", "realized_pnl", "fees", "net_pnl", "win_rate_pct"]
        )
        for row in self.daily_pnl():
            writer.writerow(
                [
                    row["date"],
                    row["fills"],
                    f"{row['volume_usd']:.8f}",
                    f"{row['realized_pnl']:.8f}",
                    f"{row['fees']:.8f}",
                    f"{row['net_pnl']:.8f}",
                    "" if row["win_rate"] is None else f"{row['win_rate']:.2f}",
                ]
            )
        return output.getvalue()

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
            orders = [
                self._order_row(order)
                for order in self._state.get("orders", [])
                if order.get("status") == "working"
            ]
            return {
                "as_of": _utc(self.clock()),
                "mode": "paper",
                "revision": int(self._state.get("revision") or 0),
                "account": account,
                "markets": snapshot,
                "positions": positions,
                "orders": orders,
                "auto": dict(self._state["auto"]),
                "trigger_errors": list(self.last_trigger_errors),
                "fills": list(reversed(self._state["fills"][-50:])),
                "journal": self.daily_pnl(),
                "equity_curve": list(self._state["equity_curve"]),
                "limits": {
                    "max_leverage": MAX_LEVERAGE,
                    "max_positions": MAX_POSITIONS,
                    "fee_bps": FEE_BPS,
                    "min_notional": MIN_NOTIONAL,
                },
            }

    def auto_config(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state["auto"])

    def set_auto(
        self,
        enabled: bool,
        *,
        coin: str | None = None,
        strategy: str | None = None,
        interval: str | None = None,
        sizing: str | None = None,
        max_drawdown_pct: float | None = None,
        copy_enabled: bool | None = None,
        copy_wallets: Any = None,
        copy_scale: float | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            auto = self._state["auto"]
            current_revision = int(auto.get("revision") or 0)
            if expected_revision is not None and int(expected_revision) != current_revision:
                raise AutoConflict(
                    "Auto settings changed elsewhere; refresh the desk before saving"
                )
            before_settings = (
                auto.get("enabled"),
                auto.get("coin"),
                auto.get("strategy"),
                auto.get("interval"),
                auto.get("sizing"),
                auto.get("max_drawdown_pct"),
                auto.get("copy_enabled"),
                tuple(auto.get("copy_wallets") or []),
                auto.get("copy_scale"),
            )
            was_enabled = bool(auto.get("enabled"))
            before = (auto.get("coin"), auto.get("strategy"), auto.get("interval"))
            if coin is not None:
                coin = str(coin).upper().strip()
                if coin not in {"ALL", "DEX", "NEW", "EVERY"} and coin not in self.allowed_coins:
                    raise PaperError(f"{coin} is outside the paper desk's allowed markets")
                auto["coin"] = coin
            if strategy is not None:
                strategy = str(strategy).lower().strip()
                if strategy not in AUTO_STRATEGIES:
                    raise PaperError(
                        f"auto strategy must be one of {', '.join(sorted(AUTO_STRATEGIES))}"
                    )
                auto["strategy"] = strategy
            if interval is not None:
                interval = str(interval).lower().strip()
                if interval not in AUTO_INTERVALS:
                    raise PaperError(f"auto interval must be one of {', '.join(sorted(AUTO_INTERVALS))}")
                auto["interval"] = interval
            if sizing is not None:
                sizing = str(sizing).lower().strip()
                if sizing not in AUTO_SIZING:
                    raise PaperError(f"auto sizing must be one of {', '.join(sorted(AUTO_SIZING))}")
                auto["sizing"] = sizing
            if max_drawdown_pct is not None:
                try:
                    max_drawdown_pct = float(max_drawdown_pct)
                except (TypeError, ValueError) as exc:
                    raise PaperError("max drawdown must be a number") from exc
                if not 0 <= max_drawdown_pct <= 90:
                    raise PaperError("max drawdown must be between 0 and 90 percent")
                auto["max_drawdown_pct"] = max_drawdown_pct
            if copy_enabled is not None:
                auto["copy_enabled"] = bool(copy_enabled)
            if copy_wallets is not None:
                if isinstance(copy_wallets, str):
                    raw_wallets = [part for part in copy_wallets.replace(";", ",").split(",") if part.strip()]
                elif isinstance(copy_wallets, (list, tuple)):
                    raw_wallets = list(copy_wallets)
                else:
                    raise PaperError("copy wallets must be a list of public addresses")
                cleaned: list[str] = []
                for raw in raw_wallets:
                    address = str(raw or "").strip().lower()
                    if not address or address in cleaned:
                        continue
                    if not _ADDRESS_RE.match(address):
                        raise PaperError(
                            "copy wallets must be public 0x addresses (40 hex chars); "
                            "never paste keys, tokens or passwords"
                        )
                    cleaned.append(address)
                if len(cleaned) > COPY_MAX_WALLETS:
                    raise PaperError(f"at most {COPY_MAX_WALLETS} copy wallets")
                if cleaned != list(auto.get("copy_wallets") or []):
                    # A new target must not inherit the old target's open
                    # mirrors or cooldowns; start its seen-set empty.
                    auto["copy_seen"] = {}
                    auto["copy_last_action"] = None
                auto["copy_wallets"] = cleaned
            if copy_scale is not None:
                try:
                    copy_scale = float(copy_scale)
                except (TypeError, ValueError) as exc:
                    raise PaperError("copy scale must be a number") from exc
                if not COPY_MIN_SCALE <= copy_scale <= COPY_MAX_SCALE:
                    raise PaperError(
                        f"copy scale must be between {COPY_MIN_SCALE:g} and {COPY_MAX_SCALE:g}"
                    )
                auto["copy_scale"] = copy_scale
            auto["enabled"] = bool(enabled)
            auto["leverage"] = MAX_LEVERAGE
            auto["last_error"] = None
            if (auto.get("coin"), auto.get("strategy"), auto.get("interval")) != before:
                # A different universe, rule or timeframe invalidates the
                # agent's previous pick; it will score the new setup next tick.
                auto["strategy_pick"] = None
                auto["strategy_reason"] = None
                auto["strategy_scores"] = None
                auto["strategy_reviewed_at"] = None
            if auto["enabled"] and not was_enabled:
                # A fresh run baselines its own peak; resetting only on the
                # off-to-on edge keeps a settings change from hiding a loss.
                auto["equity_peak"] = None
                auto["paused_reason"] = None
                auto["paused_at"] = None
                auto["paused_drawdown_pct"] = None
            after_settings = (
                auto.get("enabled"),
                auto.get("coin"),
                auto.get("strategy"),
                auto.get("interval"),
                auto.get("sizing"),
                auto.get("max_drawdown_pct"),
                auto.get("copy_enabled"),
                tuple(auto.get("copy_wallets") or []),
                auto.get("copy_scale"),
            )
            if after_settings != before_settings:
                auto["revision"] = current_revision + 1
            self._state["updated_at"] = _utc(self.clock())
            self._save()
            return dict(auto)

    def note_auto_equity(self, equity: float) -> dict[str, Any] | None:
        """Track the auto run's equity peak and halt it at the set drawdown.

        Returns the halt result when the guard fires, otherwise None. The
        guard flattens paper positions so an unattended loss cannot compound.
        """
        with self._lock:
            auto = self._state["auto"]
            if not auto.get("enabled"):
                return None
            try:
                equity = float(equity)
            except (TypeError, ValueError):
                return None
            if equity <= 0:
                return None
            peak = auto.get("equity_peak")
            changed = False
            if peak is None or equity > float(peak):
                auto["equity_peak"] = equity
                peak = equity
                changed = True
            try:
                threshold = float(auto.get("max_drawdown_pct") or 0)
            except (TypeError, ValueError):
                threshold = 0.0
            drawdown = max(0.0, (float(peak) - equity) / float(peak) * 100)
            if threshold > 0 and drawdown + 1e-9 >= threshold:
                return self._halt(
                    reason="drawdown_pause",
                    signal="auto pause",
                    paused_reason=(
                        f"auto-paused at {drawdown:.2f}% drawdown "
                        f"(limit {threshold:.2f}%)"
                    ),
                    paused_drawdown_pct=drawdown,
                )
            if changed:
                self._state["updated_at"] = _utc(self.clock())
                self._save()
            return None

    def kill_switch(self) -> dict[str, Any]:
        """Pause auto, cancel working limits and flatten every paper position."""
        with self._lock:
            return self._halt(reason="kill_switch", signal="kill switch")

    def _halt(
        self,
        *,
        reason: str,
        signal: str,
        paused_reason: str | None = None,
        paused_drawdown_pct: float | None = None,
    ) -> dict[str, Any]:
        """Shared hard stop: clear auto, cancel, flatten, then optionally note why."""
        with self._lock:
            auto = self._state["auto"]
            auto["enabled"] = False
            auto["active_coin"] = None
            auto["last_signal"] = signal
            auto["last_error"] = None
            auto["paused_reason"] = paused_reason
            auto["paused_at"] = _utc(self.clock()) if paused_reason else None
            auto["paused_drawdown_pct"] = paused_drawdown_pct
            cancelled: list[str] = []
            for order in self._state.get("orders", []):
                if order.get("status") == "working":
                    order["status"] = "cancelled"
                    order["cancelled_at"] = _utc(self.clock())
                    cancelled.append(order["id"])
            self._prune_orders()
            self._state["updated_at"] = _utc(self.clock())
            self._bump_revision()
            self._save()

            closed: list[dict[str, Any]] = []
            errors: list[dict[str, str]] = []
            for coin in list(self._state["positions"]):
                try:
                    closed.append(self.close_position(coin, reason=reason))
                except PaperError as exc:
                    errors.append({"coin": coin, "error": str(exc)})
            return {
                "auto": dict(auto),
                "closed": closed,
                "cancelled_orders": cancelled,
                "errors": errors,
            }

    def allow_coin(self, coin: str) -> str:
        coin = str(coin).upper().strip()
        if not coin or len(coin) > 20 or not coin.isalnum():
            raise PaperError("invalid market symbol")
        with self._lock:
            self.allowed_coins.add(coin)
        return coin

    def held_coins(self) -> list[str]:
        with self._lock:
            return sorted(self._state["positions"])

    def all_fills(self) -> list[dict[str, Any]]:
        """Full fill ledger, oldest first, for reports beyond the API's 50-fill window."""
        with self._lock:
            return list(self._state["fills"])

    def update_auto(self, **fields: Any) -> dict[str, Any]:
        allowed = {
            "last_run",
            "last_signal",
            "last_action",
            "last_error",
            "active_coin",
            "new_listings",
            "strategy_pick",
            "strategy_reason",
            "strategy_scores",
            "strategy_reviewed_at",
            "copy_last_run",
            "copy_last_action",
            "copy_last_error",
            "copy_seen",
        }
        with self._lock:
            auto = self._state["auto"]
            for key, value in fields.items():
                if key in allowed:
                    auto[key] = value
            self._save()
            return dict(auto)

    @property
    def revision(self) -> int:
        with self._lock:
            return int(self._state.get("revision") or 0)

    def reset(self, expected_revision: int | None = None) -> None:
        with self._lock:
            current = int(self._state.get("revision") or 0)
            if expected_revision is not None and int(expected_revision) != current:
                raise ResetConflict(
                    "Paper account changed elsewhere; refresh the desk before resetting"
                )
            self._state = self._fresh()
            # Keep the token monotonic across a reset so a tab holding the
            # pre-reset revision can never match the fresh account.
            self._state["revision"] = current + 1
            self._save()
