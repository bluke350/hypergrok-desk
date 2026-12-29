"""Read-only Hyperliquid market data for the paper desk.

Only public ``POST /info`` reads are made. There is no signer, no key loader and
no code path that can reach ``/exchange``.
"""

from __future__ import annotations

import http.client
import json
import socket
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import urlparse

MAINNET_INFO = "https://api.hyperliquid.xyz/info"
LISTING_LOOKBACK_DAYS = 120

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


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connect to a pinned address but verify the real hostname.

    Some networks answer plain DNS with NXDOMAIN for exchanges they filter
    while HTTPS works fine. Pinning the address keeps certificate checks
    against the API hostname, so a resolver workaround cannot silently point
    the desk at a different server.
    """

    def __init__(self, host: str, address: str, *, timeout: float) -> None:
        super().__init__(host, timeout=timeout)
        self._address = address

    def connect(self) -> None:
        sock = socket.create_connection((self._address, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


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
        # Feed health is tracked here so the terminal can show the last good
        # read instead of a blank page when the public endpoint stalls.
        self._last_success: float | None = None
        self._last_error: str | None = None
        self._reads = 0
        self._resolved_via = "dns"
        self._doh: tuple[float, list[str]] | None = None
        self._doh_lock = threading.Lock()
        self._pin_preferred = False
        self._inflight: dict[str, threading.Event] = {}
        self._cache_version = 0

    # -- transport ---------------------------------------------------------

    def _record(self, *, ok: bool = False, error: str | None = None) -> None:
        with self._lock:
            if ok:
                self._last_success = time.time()
                self._last_error = None
                self._reads += 1
            else:
                self._last_error = error

    def feed_health(self, *, stall_after: float = 90.0) -> dict[str, Any]:
        """Report the last successful public read and whether the feed stalled."""
        now = time.time()
        with self._lock:
            last = self._last_success
            error = self._last_error
            reads = self._reads
            resolved = self._resolved_via
        age = None if last is None else max(0.0, now - last)
        return {
            "ok": error is None and age is not None and age <= stall_after,
            "last_success_at": (
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(last)) if last else None
            ),
            "age_seconds": None if age is None else round(age, 1),
            "stalled": last is None or age > stall_after,
            "stall_after_seconds": stall_after,
            "last_error": error,
            "reads": reads,
            "resolved_via": resolved,
        }

    def _post(self, payload: dict[str, Any]) -> Any:
        body = json.dumps(payload).encode("utf-8")
        try:
            raw = self._read(body)
        except MarketError as exc:
            self._record(error=str(exc))
            raise
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            message = "public market read returned non-JSON"
            self._record(error=message)
            raise MarketError(message) from exc
        self._record(ok=True)
        return value

    @staticmethod
    def _is_dns_error(exc: BaseException) -> bool:
        reason = getattr(exc, "reason", exc)
        return (
            isinstance(reason, socket.gaierror)
            or isinstance(exc, socket.gaierror)
            or "Name or service not known" in str(exc)
        )

    def _read(self, body: bytes) -> bytes:
        request = urllib.request.Request(
            self.base_url,
            data=body,
            headers={"Content-Type": "application/json", "User-Agent": "hypergrok-paper-desk/1"},
            method="POST",
        )
        # Once plain DNS has failed for this host (some ISPs answer NXDOMAIN
        # for exchange domains they filter), skip the doomed lookup on every
        # call and go straight to the DoH-pinned connection. TLS hostname
        # verification still happens against the real API hostname inside
        # _PinnedHTTPSConnection, so pinning cannot redirect the feed.
        if self._pin_preferred:
            addresses = self._doh_addresses()
            if addresses:
                return self._pinned_first(body, addresses)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.read()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if not self._is_dns_error(exc):
                raise MarketError(f"public market read failed: {exc}") from exc
            self._pin_preferred = True
            # Resolver fallback only: DoH finds the real address, then the
            # request is pinned to it with normal TLS hostname verification.
            addresses = self._doh_addresses()
            if not addresses:
                raise MarketError(
                    f"public market read failed: {exc}; DNS-over-HTTPS found no address"
                ) from exc
            try:
                return self._pinned_first(body, addresses)
            except (OSError, http.client.HTTPException) as retry:
                raise MarketError(
                    f"public market read failed: {exc}; pinned retry failed: {retry}"
                ) from retry

    def _pinned_first(self, body: bytes, addresses: list[str]) -> bytes:
        """Post via the first pinned address, trying the rest in order.

        CloudFront answers on several IPs; one slow or dead edge address must
        not stall the whole feed. The previous behaviour retried only the
        first address once, with the full request timeout on each leg.
        """
        last_error: Exception | None = None
        for address in addresses:
            try:
                return self._post_pinned(address, body)
            except (OSError, http.client.HTTPException, MarketError) as exc:
                last_error = exc
                continue
        raise MarketError(f"public market read failed: pinned retry failed: {last_error}")

    def _post_pinned(self, address: str, body: bytes) -> bytes:
        parsed = urlparse(self.base_url)
        host = parsed.hostname or ""
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        connection = _PinnedHTTPSConnection(host, address, timeout=self.timeout)
        try:
            connection.request(
                "POST",
                path,
                body=body,
                headers={"Content-Type": "application/json", "User-Agent": "hypergrok-paper-desk/1"},
            )
            response = connection.getresponse()
            raw = response.read()
            if response.status >= 400:
                raise MarketError(f"public market read failed: HTTP {response.status}")
        finally:
            connection.close()
        with self._lock:
            self._resolved_via = "doh-pinned"
        return raw

    def _doh_addresses(self) -> list[str]:
        """Resolve the API host over DoH; cached, including an empty result.

        The cache holds the shortest TTL the providers returned (clamped to
        30-300s) instead of a flat five minutes: serving long-expired
        CloudFront addresses is one way a healthy feed suddenly stalls.
        Single-flight so concurrent ticks do not stampede the resolvers.
        """
        now = time.monotonic()
        with self._doh_lock:
            cached = self._doh
            if cached and now < cached[0]:
                return list(cached[1])
        host = urlparse(self.base_url).hostname or ""
        addresses: list[str] = []
        ttl_seconds = 60.0
        for url in (
            f"https://dns.google/resolve?name={host}&type=A",
            f"https://cloudflare-dns.com/dns-query?name={host}&type=A",
            f"https://one.one.one.one/dns-query?name={host}&type=A",
        ):
            try:
                request = urllib.request.Request(
                    url, headers={"accept": "application/dns-json"}
                )
                with urllib.request.urlopen(
                    request, timeout=min(self.timeout, 8.0)
                ) as response:
                    payload = json.loads(response.read())
            except (urllib.error.URLError, TimeoutError, OSError, ValueError):
                continue
            ttls: list[float] = []
            for row in payload.get("Answer") or []:
                data = str(row.get("data") or "")
                if row.get("type") != 1 or not data:
                    continue
                try:
                    socket.inet_aton(data)
                except OSError:
                    continue
                addresses.append(data)
                try:
                    ttls.append(float(row.get("TTL") or 60))
                except (TypeError, ValueError):
                    pass
            if addresses:
                if ttls:
                    ttl_seconds = min(300.0, max(30.0, min(ttls)))
                break
        # Dedupe, preserving provider order (Google lists fresh edges first).
        seen: set[str] = set()
        unique: list[str] = []
        for address in addresses:
            if address not in seen:
                seen.add(address)
                unique.append(address)
        with self._doh_lock:
            self._doh = (time.monotonic() + (ttl_seconds if unique else 60.0), unique)
        return list(unique)

    def _cached(self, key: str, ttl: float, loader, *, stale_on_error: bool = False):
        """Cache a loader result with single-flight de-duplication.

        The terminal polls every few seconds while the auto loop ticks on its
        own schedule; without single-flight every caller that misses the TTL
        launches its own duplicate fetch of the same request, which is how a
        0.6s read became a 15s queue. Followers wait for the leader's result
        (bounded by the transport timeout) instead of fetching again.

        ``stale_on_error`` returns the last good value when a refresh fails, so
        a single transient DNS/transport blip does not blank the whole desk.
        The error is still recorded in feed health via ``_post``/``_record``.
        """
        while True:
            now = time.monotonic()
            with self._lock:
                cached = self._cache.get(key)
                if cached and now - cached[0] < ttl:
                    return cached[1]
                stale = cached[1] if cached else None
                event = self._inflight.get(key)
                if event is None:
                    event = threading.Event()
                    self._inflight[key] = event
                    leader = True
                else:
                    leader = False
            if leader:
                try:
                    value = loader()
                except BaseException:
                    with self._lock:
                        self._inflight.pop(key, None)
                    event.set()
                    if stale_on_error and stale is not None:
                        return stale
                    raise
                with self._lock:
                    self._cache[key] = (time.monotonic(), value)
                    self._cache_version += 1
                    self._inflight.pop(key, None)
                event.set()
                return value
            # Follower: wait briefly for the leader, then re-check the cache.
            event.wait(timeout=self.timeout + 2.0)
            with self._lock:
                cached = self._cache.get(key)
                if cached and time.monotonic() - cached[0] < ttl:
                    return cached[1]
            if key not in self._inflight:
                # Leader finished without caching; loop to retry/become leader.
                continue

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

        return self._cached(f"book:{coin}", self.cache_ttl, load, stale_on_error=True)

    def _meta_and_ctxs(self):
        return self._cached(
            "meta", 5.0, lambda: self._post({"type": "metaAndAssetCtxs"}), stale_on_error=True
        )

    def _all_mids(self):
        return self._cached("mids", 5.0, lambda: self._post({"type": "allMids"}), stale_on_error=True)

    def snapshot(self, coins: list[str]) -> dict[str, dict[str, Any]]:
        """Return a normalized market snapshot for the requested coins.

        Meta/contexts, mids and every coin's book are fetched concurrently:
        the desk cannot use a snapshot until the slowest leg returns, and
        the legs are independent public reads, so wall-clock time is one
        round-trip instead of one per coin (previously 7 coins at up to
        ~1.3s each, serially, several times per state request).
        """

        selected = tuple(dict.fromkeys(coin.upper() for coin in coins))

        def book_spread(coin: str, mid: float):
            try:
                book = self.book(coin)
            except MarketError:
                return None
            if book["bids"] and book["asks"]:
                best_bid = book["bids"][0][0]
                best_ask = book["asks"][0][0]
                return (best_ask - best_bid) / mid * 10_000
            return None

        def load() -> dict[str, dict[str, Any]]:
            def fetch_meta_mids():
                return self._meta_and_ctxs(), self._all_mids()

            with ThreadPoolExecutor(max_workers=2) as pool:
                meta, mids = pool.submit(fetch_meta_mids).result()
            meta, contexts = meta
            universe = meta.get("universe") or []
            index = {row.get("name"): pos for pos, row in enumerate(universe)}
            rows: dict[str, tuple[dict[str, Any], Any, Any, float]] = {}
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
                rows[coin] = (row, ctx, mid, mark)
            spreads: dict[str, float | None] = {}
            if rows:
                with ThreadPoolExecutor(max_workers=min(8, len(rows))) as pool:
                    futures = {
                        pool.submit(book_spread, coin, mid): coin
                        for coin, (_row, _ctx, mid, _mark) in rows.items()
                    }
                    for future, coin in futures.items():
                        spreads[coin] = future.result()
            result: dict[str, dict[str, Any]] = {}
            for coin, (row, ctx, mid, mark) in rows.items():
                prev = float(ctx.get("prevDayPx") or 0)
                funding = float(ctx.get("funding") or 0)
                open_interest = float(ctx.get("openInterest") or 0)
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
                    "spread_bps": spreads.get(coin),
                    "sz_decimals": int(row.get("szDecimals") or 0),
                    "max_leverage": int(row.get("maxLeverage") or 1),
                }
            return result

        key = "snapshot:" + ",".join(selected)
        return self._cached(key, self.cache_ttl, load, stale_on_error=True)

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

    def listing_age_days(self, coin: str) -> float | None:
        """Days since the first public daily candle, or None without history.

        Hyperliquid's public metadata has no listing date, so the first daily
        candle is the honest proxy. Cached for six hours; this is a read-only
        candle query with no key.
        """
        coin = coin.upper()

        def load() -> float | None:
            end = int(time.time() * 1000)
            start = end - LISTING_LOOKBACK_DAYS * 86_400_000
            raw = self._post(
                {
                    "type": "candleSnapshot",
                    "req": {
                        "coin": coin,
                        "interval": "1d",
                        "startTime": start,
                        "endTime": end,
                    },
                }
            )
            if not isinstance(raw, list):
                raise MarketError("daily candle read returned an unexpected shape")
            stamps = [int(row["t"]) for row in raw if isinstance(row, dict) and row.get("t")]
            if not stamps:
                return None
            return (end - min(stamps)) / 86_400_000

        return self._cached(f"listing:{coin}", 6 * 3600.0, load)

    def candles_between(
        self, coin: str, interval: str, start_ms: int, end_ms: int
    ) -> list[dict[str, Any]]:
        """Return public candles for an explicit range, paging past the 5k cap.

        Used by research backtests that need history from before the chart
        window. Read-only and uncached; no key is involved.
        """
        if interval not in INTERVALS:
            raise MarketError(f"unsupported interval: {interval}")
        start_ms, end_ms = int(start_ms), int(end_ms)
        if start_ms >= end_ms:
            raise MarketError("candle range must end after it starts")
        coin = coin.upper()
        step = INTERVALS[interval]
        rows: dict[int, dict[str, Any]] = {}
        cursor = start_ms
        while cursor < end_ms:
            raw = self._post(
                {
                    "type": "candleSnapshot",
                    "req": {
                        "coin": coin,
                        "interval": interval,
                        "startTime": cursor,
                        "endTime": end_ms,
                    },
                }
            )
            if not isinstance(raw, list):
                raise MarketError("candle read returned an unexpected shape")
            batch: list[dict[str, Any]] = []
            for candle in raw:
                try:
                    batch.append(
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
            batch.sort(key=lambda row: row["t"])
            added = 0
            for row in batch:
                if row["t"] not in rows:
                    rows[row["t"]] = row
                    added += 1
            if not batch or not added:
                break
            cursor = max(cursor + step, batch[-1]["t"] + step)
        return sorted(rows.values(), key=lambda row: row["t"])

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

    @staticmethod
    def _normalize_positions(raw: Any) -> tuple[list[dict[str, Any]], float]:
        """Normalize a ``clearinghouseState`` payload into copy targets.

        Returns ``(positions, account_value)`` where each position has the
        coin, signed size, entry price, notional at the mark and leverage.
        Malformed rows are skipped rather than failing the whole read: a copy
        sleeve must never open on a guess.
        """
        if not isinstance(raw, dict):
            raise MarketError("clearinghouse state returned an unexpected shape")
        account_value = 0.0
        summary = raw.get("marginSummary")
        if isinstance(summary, dict):
            try:
                account_value = float(summary.get("accountValue") or 0)
            except (TypeError, ValueError):
                account_value = 0.0
        positions: list[dict[str, Any]] = []
        for wrapper in raw.get("assetPositions") or []:
            row = wrapper.get("position") if isinstance(wrapper, dict) else None
            if not isinstance(row, dict):
                continue
            coin = str(row.get("coin") or "").upper().strip()
            if not coin:
                continue
            try:
                size = float(row.get("szi") or 0)
                entry = float(row.get("entryPx") or 0)
                notional = abs(float(row.get("positionValue") or 0))
            except (TypeError, ValueError):
                continue
            if size == 0:
                continue
            if notional <= 0:
                notional = abs(size) * entry
            leverage_raw = row.get("leverage") or {}
            try:
                leverage = float(leverage_raw.get("value") or 1)
            except (TypeError, ValueError):
                leverage = 1.0
            positions.append(
                {
                    "coin": coin,
                    "size": size,
                    "side": "long" if size > 0 else "short",
                    "entry": entry,
                    "notional": notional,
                    "leverage": leverage,
                }
            )
        return positions, account_value

    def user_positions(self, address: str) -> tuple[list[dict[str, Any]], float]:
        """Return a wallet's open perp positions from the public state read.

        ``clearinghouseState`` needs no authentication: anyone can read any
        wallet's public positions. That is the read-only copy feed — the desk
        mirrors these into its paper book. No key is involved and none is
        accepted here. Cached briefly so a 10s tick does not hammer the API.
        """
        address = str(address or "").strip()

        def load() -> tuple[list[dict[str, Any]], float]:
            raw = self._post({"type": "clearinghouseState", "user": address})
            return self._normalize_positions(raw)

        return self._cached(f"positions:{address.lower()}", 5.0, load)

    def health(self) -> dict[str, Any]:
        mids = self._cached("health", 5.0, lambda: self._post({"type": "allMids"}))
        ok = isinstance(mids, dict)
        return {
            "ok": ok,
            "mids": len(mids) if ok else 0,
            "resolved_via": self.feed_health()["resolved_via"],
        }
