"""Read-only Hyperliquid market data for the paper desk.

Only public ``POST /info`` reads are made. There is no signer, no key loader and
no code path that can reach ``/exchange``.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from typing import Any

MAINNET_INFO = "https://api.hyperliquid.xyz/info"

INTERVALS: dict[str, int] = {
    "1m": 60_000,
    "5m": 300_000,
    "15m": 900_000,
    "1h": 3_600_000,
    "4h": 14_400_000,
    "1d": 86_400_000,
}


class MarketError(RuntimeError):
    """A public market read failed or returned an unusable shape."""


class HyperliquidMarket:
    """Small cached client for the public endpoints the terminal needs."""

    def __init__(
        self,
        base_url: str = MAINNET_INFO,
        *,
        timeout: float = 12.0,
        cache_ttl: float = 2.0,
    ) -> None:
        self.base_url = base_url
        self.timeout = timeout
        self.cache_ttl = cache_ttl
        self._cache: dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    # -- transport ---------------------------------------------------------

    def _post(self, payload: dict[str, Any]) -> Any:
        body = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            self.base_url,
            data=body,
            headers={"Content-Type": "application/json", "User-Agent": "hypergrok-paper-desk/1"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise MarketError(f"public market read failed: {exc}") from exc
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise MarketError("public market read returned non-JSON") from exc

    def _cached(self, key: str, ttl: float, loader):
        now = time.monotonic()
        with self._lock:
            cached = self._cache.get(key)
            if cached and now - cached[0] < ttl:
                return cached[1]
        value = loader()
        with self._lock:
            self._cache[key] = (now, value)
        return value

    # -- market data -------------------------------------------------------

    @staticmethod
    def _levels(rows: list[dict[str, Any]]) -> list[tuple[float, float]]:
        levels: list[tuple[float, float]] = []
        for row in rows or []:
            try:
                price = float(row["px"])
                size = float(row["sz"])
            except (KeyError, TypeError, ValueError):
                continue
            if price > 0 and size > 0:
                levels.append((price, size))
        return levels

    def book(self, coin: str) -> dict[str, Any]:
        """Return normalized bids/asks. The raw book has no authentication."""

        def load() -> dict[str, Any]:
            raw = self._post({"type": "l2Book", "coin": coin})
            levels = raw.get("levels") or [[], []]
            bids = self._levels(levels[0] if len(levels) > 0 else [])
            asks = self._levels(levels[1] if len(levels) > 1 else [])
            bids.sort(key=lambda item: item[0], reverse=True)
            asks.sort(key=lambda item: item[0])
            return {"coin": coin, "time": raw.get("time"), "bids": bids, "asks": asks}

        return self._cached(f"book:{coin}", self.cache_ttl, load)

    def snapshot(self, coins: list[str]) -> dict[str, dict[str, Any]]:
        """Return a normalized market snapshot for the requested coins."""

        selected = tuple(dict.fromkeys(coin.upper() for coin in coins))

        def load() -> dict[str, dict[str, Any]]:
            meta, contexts = self._post({"type": "metaAndAssetCtxs"})
            mids = self._post({"type": "allMids"})
            universe = meta.get("universe") or []
            index = {row.get("name"): pos for pos, row in enumerate(universe)}
            result: dict[str, dict[str, Any]] = {}
            for coin in selected:
                pos = index.get(coin)
                if pos is None or pos >= len(contexts):
                    continue
                row = universe[pos]
                ctx = contexts[pos]
                mark = float(ctx.get("markPx") or 0)
                mid = float(ctx.get("midPx") or mids.get(coin) or mark)
                if mid <= 0 or mark <= 0:
                    continue
                prev = float(ctx.get("prevDayPx") or 0)
                funding = float(ctx.get("funding") or 0)
                open_interest = float(ctx.get("openInterest") or 0)
                spread_bps = None
                try:
                    book = self.book(coin)
                    if book["bids"] and book["asks"]:
                        best_bid = book["bids"][0][0]
                        best_ask = book["asks"][0][0]
                        spread_bps = (best_ask - best_bid) / mid * 10_000
                except MarketError:
                    pass
                result[coin] = {
                    "coin": coin,
                    "mid": mid,
                    "mark": mark,
                    "oracle": float(ctx.get("oraclePx") or mark),
                    "change_24h": (mid / prev - 1) * 100 if prev > 0 else 0.0,
                    "funding_hourly": funding,
                    "funding_annualized": funding * 24 * 365 * 100,
                    "premium": float(ctx.get("premium") or 0),
                    "open_interest": open_interest,
                    "open_interest_usd": open_interest * mark,
                    "volume_24h": float(ctx.get("dayNtlVlm") or 0),
                    "spread_bps": spread_bps,
                    "sz_decimals": int(row.get("szDecimals") or 0),
                    "max_leverage": int(row.get("maxLeverage") or 1),
                }
            return result

        key = "snapshot:" + ",".join(selected)
        return self._cached(key, self.cache_ttl, load)

    def universe(self) -> list[dict[str, Any]]:
        """Return the public perp universe with volume and 24h move, cached for a minute."""

        def load() -> list[dict[str, Any]]:
            meta, contexts = self._post({"type": "metaAndAssetCtxs"})
            rows: list[dict[str, Any]] = []
            for pos, row in enumerate(meta.get("universe") or []):
                if pos >= len(contexts):
                    continue
                name = str(row.get("name") or "")
                ctx = contexts[pos]
                try:
                    mark = float(ctx.get("markPx") or 0)
                    volume = float(ctx.get("dayNtlVlm") or 0)
                    prev = float(ctx.get("prevDayPx") or 0)
                except (TypeError, ValueError):
                    continue
                if not name or mark <= 0:
                    continue
                rows.append(
                    {
                        "name": name,
                        "mark": mark,
                        "volume_24h": volume,
                        "change_24h": (mark / prev - 1) * 100 if prev > 0 else 0.0,
                        "max_leverage": int(row.get("maxLeverage") or 1),
                        "sz_decimals": int(row.get("szDecimals") or 0),
                    }
                )
            return rows

        return self._cached("universe", 60.0, load)

    def candles(self, coin: str, interval: str, hours: int = 24) -> list[dict[str, Any]]:
        """Return normalized candles for the public chart."""

        if interval not in INTERVALS:
            raise MarketError(f"unsupported interval: {interval}")
        if not 1 <= hours <= 24 * 30:
            raise MarketError("chart window must be between 1 hour and 30 days")
        coin = coin.upper()
        window_ms = hours * 3_600_000
        end = int(time.time() * 1000)
        start = end - window_ms

        def load() -> list[dict[str, Any]]:
            raw = self._post(
                {
                    "type": "candleSnapshot",
                    "req": {
                        "coin": coin,
                        "interval": interval,
                        "startTime": start,
                        "endTime": end,
                    },
                }
            )
            if not isinstance(raw, list):
                raise MarketError("candle read returned an unexpected shape")
            rows: list[dict[str, Any]] = []
            for candle in raw:
                try:
                    rows.append(
                        {
                            "t": int(candle["t"]),
                            "T": int(candle["T"]),
                            "open": float(candle["o"]),
                            "close": float(candle["c"]),
                            "high": float(candle["h"]),
                            "low": float(candle["l"]),
                            "volume": float(candle["v"]),
                        }
                    )
                except (KeyError, TypeError, ValueError):
                    continue
            rows.sort(key=lambda row: row["t"])
            return rows

        key = f"candles:{coin}:{interval}:{hours}:{end // 10_000}"
        return self._cached(key, 8.0, load)

    def health(self) -> dict[str, Any]:
        mids = self._cached("health", 5.0, lambda: self._post({"type": "allMids"}))
        return {"ok": isinstance(mids, dict), "mids": len(mids) if isinstance(mids, dict) else 0}
