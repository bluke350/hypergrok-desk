#!/usr/bin/env python3
"""Serve the local paper-trading terminal.

Run from the desk folder:

    python3 paper_desk/server.py

The server binds to loopback by default, serves the terminal from ``web/`` and
exposes a small JSON API. All market access is a public Hyperliquid ``/info``
read; the process holds no key and has no exchange-write route.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from paper_desk.auto import AutoTrader  # noqa: E402
from paper_desk.engine import PaperEngine, PaperError  # noqa: E402
from paper_desk.market import HyperliquidMarket, MarketError  # noqa: E402

WEB_ROOT = Path(__file__).resolve().parent / "web"
MAX_BODY = 64 * 1024
COINS = ("BTC", "ETH", "SOL", "HYPE")
STATE_PATH = Path(__file__).resolve().parent.parent / "data" / "paper-state.json"


class PaperHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, handler, engine: PaperEngine, market: HyperliquidMarket):
        super().__init__(address, handler)
        self.engine = engine
        self.market = market
        self.auto: AutoTrader | None = None


class Handler(BaseHTTPRequestHandler):
    server_version = "HyperGrokPaper/1.0"
    protocol_version = "HTTP/1.1"

    # -- responses ---------------------------------------------------------

    def _headers(
        self,
        status: int,
        content_type: str,
        length: int,
        extra: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; connect-src 'self'; img-src 'self' data:; "
            "style-src 'self'; script-src 'self'; base-uri 'none'; frame-ancestors 'none'",
        )
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()

    def _json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload, allow_nan=False).encode("utf-8")
        self._headers(status, "application/json; charset=utf-8", len(body))
        self.wfile.write(body)

    def _raw(
        self,
        body: bytes,
        content_type: str,
        filename: str | None = None,
    ) -> None:
        extra = (
            {"Content-Disposition": f'attachment; filename="{filename}"'}
            if filename
            else None
        )
        self._headers(200, content_type, len(body), extra)
        self.wfile.write(body)

    def _error(self, status: int, message: str) -> None:
        self._json({"error": message}, status)

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError as exc:
            raise PaperError("invalid content length") from exc
        if length <= 0:
            return {}
        if length > MAX_BODY:
            raise PaperError("request body is too large")
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise PaperError("request body must be JSON") from exc
        if not isinstance(payload, dict):
            raise PaperError("request body must be an object")
        return payload

    # -- routes ------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path == "/api/health":
                self._json(
                    {
                        "ok": True,
                        "mode": "paper",
                        "feed": "Hyperliquid public /info",
                        "write_path": "none",
                    }
                )
                return
            if path == "/api/state":
                self.server.engine.check_pending_orders()
                self.server.engine.check_triggers()
                tracked = sorted(set(COINS) | set(self.server.engine.held_coins()))
                snapshot = self.server.market.snapshot(tracked)
                state = self.server.engine.state(snapshot)
                state["feed"] = "Hyperliquid public /info"
                state["write_path"] = "none"
                self._json(state)
                return
            if path == "/api/auto":
                self._json(
                    {
                        "ok": True,
                        "auto": self.server.engine.auto_config(),
                        "limits": {
                            "max_leverage": 3.0,
                            "stop_bps": 15.0,
                            "strategies": ["ema", "breakout"],
                            "universes": ["DEX", "ALL", *COINS],
                        },
                    }
                )
                return
            if path == "/api/journal.csv":
                body = self.server.engine.daily_pnl_csv().encode("utf-8")
                self._raw(
                    body,
                    "text/csv; charset=utf-8",
                    "paper-daily-pnl.csv",
                )
                return
            if path == "/api/candles":
                query = parse_qs(parsed.query)
                coin = (query.get("coin") or ["BTC"])[0].upper()
                interval = (query.get("interval") or ["5m"])[0]
                hours_text = (query.get("hours") or ["24"])[0]
                if coin not in COINS:
                    self._error(400, f"unsupported coin: {coin}")
                    return
                try:
                    hours = int(hours_text)
                except ValueError:
                    self._error(400, "hours must be an integer")
                    return
                candles = self.server.market.candles(coin, interval, hours)
                self._json({"coin": coin, "interval": interval, "candles": candles})
                return
            if path == "/favicon.ico":
                self._headers(204, "image/x-icon", 0)
                return
            if path.startswith("/api/"):
                self._error(404, "unknown API route")
                return
            self._static(path)
        except PaperError as exc:
            self._error(400 if path.startswith("/api/") else 503, str(exc))
        except MarketError as exc:
            self._error(503, str(exc))
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            traceback.print_exc()
            self._error(500, "internal paper-desk error")

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            payload = self._body()
            if path == "/api/order":
                order_type = str(payload.get("order_type", "market")).lower()
                if order_type == "limit":
                    result = self.server.engine.place_limit_order(
                        coin=payload.get("coin", ""),
                        side=payload.get("side", ""),
                        notional=payload.get("notional", 0),
                        limit_price=payload.get("limit_price", 0),
                        leverage=payload.get("leverage", 1),
                        stop_loss=payload.get("stop_loss"),
                        take_profit=payload.get("take_profit"),
                    )
                elif order_type == "market":
                    result = self.server.engine.place_order(
                        coin=payload.get("coin", ""),
                        side=payload.get("side", ""),
                        notional=payload.get("notional", 0),
                        leverage=payload.get("leverage", 1),
                        stop_loss=payload.get("stop_loss"),
                        take_profit=payload.get("take_profit"),
                    )
                else:
                    raise PaperError("order_type must be market or limit")
                result["state"] = self._state()
                self._json({"ok": True, **result})
                return
            if path == "/api/cancel":
                result = self.server.engine.cancel_order(payload.get("order_id", ""))
                result["state"] = self._state()
                self._json({"ok": True, **result})
                return
            if path == "/api/close":
                result = self.server.engine.close_position(payload.get("coin", ""))
                result["state"] = self._state()
                self._json({"ok": True, **result})
                return
            if path == "/api/auto":
                auto = self.server.engine.set_auto(
                    bool(payload.get("enabled")),
                    coin=payload.get("coin"),
                    strategy=payload.get("strategy"),
                    interval=payload.get("interval"),
                )
                if self.server.auto:
                    self.server.auto.wake()
                self._json({"ok": True, "auto": auto, "state": self._state()})
                return
            if path == "/api/reset":
                if payload.get("confirm") != "reset":
                    raise PaperError('reset requires {"confirm": "reset"}')
                self.server.engine.reset()
                self._json({"ok": True, "state": self._state()})
                return
            self._error(404, "unknown API route")
        except PaperError as exc:
            self._error(400, str(exc))
        except MarketError as exc:
            self._error(503, str(exc))
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            traceback.print_exc()
            self._error(500, "internal paper-desk error")

    def _state(self) -> dict:
        self.server.engine.check_pending_orders()
        self.server.engine.check_triggers()
        tracked = sorted(set(COINS) | set(self.server.engine.held_coins()))
        snapshot = self.server.market.snapshot(tracked)
        state = self.server.engine.state(snapshot)
        state["feed"] = "Hyperliquid public /info"
        state["write_path"] = "none"
        return state

    def do_HEAD(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path.startswith("/api/"):
            self._headers(200, "application/json; charset=utf-8", 0)
            return
        self._static(path, head_only=True)

    def _static(self, path: str, *, head_only: bool = False) -> None:
        relative = path.lstrip("/") or "index.html"
        root = WEB_ROOT.resolve()
        candidate = (root / relative).resolve()
        if candidate != root and root not in candidate.parents:
            self._error(404, "not found")
            return
        if candidate.is_dir():
            candidate = candidate / "index.html"
        if not candidate.is_file():
            self._error(404, "not found")
            return
        content_type = mimetypes.guess_type(str(candidate))[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type in {"application/javascript", "application/json"}:
            content_type += "; charset=utf-8"
        body = candidate.read_bytes()
        self._headers(200, content_type, len(body))
        if not head_only:
            self.wfile.write(body)

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write(f"[paper] {self.address_string()} {fmt % args}\n")


def build_server(
    host: str = "127.0.0.1",
    port: int = 8787,
    state_path: Path = STATE_PATH,
    *,
    market: HyperliquidMarket | None = None,
) -> PaperHTTPServer:
    market = market or HyperliquidMarket()
    engine = PaperEngine(state_path, market)
    return PaperHTTPServer((host, port), Handler, engine, market)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Serve the HyperGrok paper-trading terminal.")
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default: loopback)")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--state", default=str(STATE_PATH), help="paper state JSON path")
    args = parser.parse_args(argv)

    market = HyperliquidMarket()
    try:
        health = market.health()
        feed = f"public /info ok ({health['mids']} mids)"
    except MarketError as exc:
        feed = f"public /info unavailable: {exc}"
    engine = PaperEngine(Path(args.state), market)
    server = PaperHTTPServer((args.host, args.port), Handler, engine, market)
    auto = AutoTrader(engine, market)
    server.auto = auto
    auto.start()
    url = f"http://{args.host}:{args.port}"
    print("HYPERGROK PAPER DESK", flush=True)
    print("simulated fills · no key · no exchange writes", flush=True)
    print(f"feed: {feed}", flush=True)
    print(f"state: {Path(args.state).resolve()}", flush=True)
    print(f"open: {url}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        auto.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
