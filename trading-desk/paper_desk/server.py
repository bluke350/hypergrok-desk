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
import datetime as dt
import json
import mimetypes
import os
import sys
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from paper_desk import desk_agent, grok_tuner, live_readiness, llm_local, oos_watch, review, scout_agent  # noqa: E402
from paper_desk.auto import NEW_LISTING_DAYS, AutoTrader  # noqa: E402
from paper_desk.engine import AutoConflict, PaperEngine, PaperError, ResetConflict  # noqa: E402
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
        self.started_at = time.time()
        self.auto: AutoTrader | None = None
        self.desk_agent: desk_agent.DeskAgent | None = None
        self.scout_agent: scout_agent.ScoutAgent | None = None
        self.grok_overseer: Any = None
        # Last good marks let the terminal keep a frozen book on screen while
        # the public feed is down, instead of failing the whole state read.
        self.last_marks: dict[str, dict] = {}
        self.last_market_read: float | None = None


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _parse_iso(value: object) -> float | None:
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def health_payload(engine, started_at: float, now: float | None = None) -> dict:
    """Small, read-only liveness payload for external monitors."""
    current = time.time() if now is None else now
    auto = engine.auto_config()
    last_run = auto.get("last_run")
    last_run_ts = _parse_iso(last_run) if last_run else None
    age = max(0.0, current - last_run_ts) if last_run_ts is not None else None
    enabled = bool(auto.get("enabled"))
    stale_after = 120.0
    if not enabled:
        status = "ok"
        reason = None
    elif last_run_ts is None:
        status = "degraded"
        reason = "auto loop has not ticked"
    elif age > stale_after:
        status = "degraded"
        reason = "auto loop stale"
    else:
        status = "ok"
        reason = None
    payload = {
        "ok": status == "ok",
        "status": status,
        "service": "hypergrok-paper-desk",
        "paper_only": True,
        "mode": "paper",
        "feed": "Hyperliquid public /info",
        "write_path": "none",
        "started_at": _iso(started_at),
        "now": _iso(current),
        "uptime_seconds": round(max(0.0, current - started_at), 1),
        "auto": {
            "enabled": enabled,
            "last_run": last_run,
            "last_run_age_seconds": round(age, 1) if age is not None else None,
            "stale_after_seconds": stale_after,
            "last_error": auto.get("last_error"),
            "active_coin": auto.get("active_coin"),
            "revision": auto.get("revision"),
        },
    }
    if reason:
        payload["reason"] = reason
    return payload


AUTO_SETTINGS_KEYS = (
    "enabled",
    "coin",
    "strategy",
    "interval",
    "sizing",
    "max_drawdown_pct",
)


def auto_rejection_record(
    payload: dict,
    submitted_revision: object,
    current: dict | None,
    reason: str,
    client: str,
) -> dict:
    """Describe a refused auto-save so a stale tab is traceable after the fact."""
    requested = {
        key: payload.get(key) for key in AUTO_SETTINGS_KEYS if key in payload
    }
    current_settings = (
        {key: current.get(key) for key in AUTO_SETTINGS_KEYS} if current else None
    )
    return {
        "ts": _iso(time.time()),
        "event": "auto_save_rejected",
        "reason": reason,
        "client": client,
        "submitted_revision": submitted_revision,
        "current_revision": (current or {}).get("revision"),
        "current": current_settings,
        "requested": requested,
    }


def reset_rejection_record(
    submitted_revision: object,
    current_revision: int | None,
    reason: str,
    client: str,
) -> dict:
    """Describe a refused reset so a stale tab is traceable after the fact."""
    return {
        "ts": _iso(time.time()),
        "event": "reset_rejected",
        "reason": reason,
        "client": client,
        "submitted_revision": submitted_revision,
        "current_revision": current_revision,
    }


def decorate_state(state: dict, server: PaperHTTPServer) -> None:
    """Add shared read-only panels without letting the engine import them."""
    engine = server.engine
    state["feed"] = "Hyperliquid public /info"
    state["write_path"] = "none"
    state["forward_review"] = review.snapshot(
        engine.all_fills(), equity=float(state["account"]["equity"])
    )
    state["oos_watch"] = oos_watch.load_status(
        Path(engine.state_path).parent / "oos-watch.json"
    )
    try:
        agent = getattr(server, "desk_agent", None)
        state["desk_agent"] = (
            agent.status() if agent is not None
            else desk_agent.load_status(Path(engine.state_path).parent / "desk-agent.json")
        )
    except Exception:
        state["desk_agent"] = {"ok": False, "last_error": "desk-agent status unavailable"}
    try:
        scout = getattr(server, "scout_agent", None)
        state["scout_agent"] = (
            scout.status() if scout is not None
            else {k: v for k, v in scout_agent.load_status(Path(engine.state_path).parent / "scout-agent.json").items() if k != "_universe_names"}
        )
    except Exception:
        state["scout_agent"] = {"ok": False, "last_error": "scout-agent status unavailable"}
    try:
        overseer = getattr(server, "grok_overseer", None)
        state["grok_tuner"] = (
            overseer.status() if overseer is not None
            else grok_tuner.load_status(Path(engine.state_path).parent / "grok-tuner.json")
        )
    except Exception:
        state["grok_tuner"] = {"ok": False, "configured": False, "last_error": "grok-tuner status unavailable"}
    try:
        state["live_readiness"] = live_readiness.evaluate(state)
    except Exception:
        state["live_readiness"] = {"ok": False, "live_execution_enabled": False, "live_ready_paper_gates": False, "passed": 0, "total": 0, "gates": [], "next_actions": ["readiness unavailable"]}
    report = getattr(server.market, "feed_health", None)
    try:
        state["feed_health"] = report() if callable(report) else {
            "ok": True,
            "last_success_at": state.get("as_of"),
            "age_seconds": 0.0,
            "stalled": False,
            "stall_after_seconds": 90.0,
            "last_error": None,
            "reads": 0,
            "resolved_via": "unknown",
        }
    except Exception:
        state["feed_health"] = {"ok": False, "stalled": True, "last_error": "feed health unavailable"}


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

    def _log_auto_rejection(
        self, payload: dict, submitted_revision: object, reason: str
    ) -> None:
        try:
            current = self.server.engine.auto_config()
        except Exception:
            current = None
        record = auto_rejection_record(
            payload,
            submitted_revision,
            current,
            reason,
            self.client_address[0],
        )
        sys.stderr.write(f"[paper] {json.dumps(record, sort_keys=True)}\n")
        sys.stderr.flush()

    def _log_reset_rejection(self, submitted_revision: object, reason: str) -> None:
        try:
            current = self.server.engine.revision
        except Exception:
            current = None
        record = reset_rejection_record(
            submitted_revision, current, reason, self.client_address[0]
        )
        sys.stderr.write(f"[paper] {json.dumps(record, sort_keys=True)}\n")
        sys.stderr.flush()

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
                self._json(health_payload(self.server.engine, self.server.started_at))
                return
            if path == "/api/state":
                try:
                    self._json(self._state())
                except PaperError as exc:
                    # No usable marks yet: still answer so the terminal can
                    # render the feed-health banner instead of a blank page.
                    self._json(
                        {
                            "mode": "paper",
                            "error": str(exc),
                            "stale": True,
                            "stale_since": (
                                _iso(self.server.last_market_read)
                                if self.server.last_market_read
                                else None
                            ),
                            "feed_health": (
                                self.server.market.feed_health()
                                if hasattr(self.server.market, "feed_health")
                                else {"ok": False, "stalled": True}
                            ),
                        },
                        503,
                    )
                return
            if path == "/api/auto":
                self._json(
                    {
                        "ok": True,
                        "auto": self.server.engine.auto_config(),
                        "limits": {
                            "max_leverage": 3.0,
                            "stop_bps": 15.0,
                            "strategies": ["ema", "breakout", "auto"],
                            "universes": ["EVERY", "NEW", "DEX", "ALL", *COINS],
                            "sizing": ["normal", "aggressive"],
                            "intervals": ["1m", "5m", "15m"],
                            "max_drawdown_pct_limit": 90.0,
                            "new_listing_days": NEW_LISTING_DAYS,
                        },
                    }
                )
                return
            if path == "/api/live-readiness":
                try:
                    st = self._state()
                    payload = st.get("live_readiness") or live_readiness.evaluate(st)
                except Exception as exc:
                    payload = {"ok": False, "live_execution_enabled": False, "error": str(exc)}
                    self._json(payload, 503)
                    return
                self._json({"ok": True, "live_readiness": payload})
                return
            if path == "/api/grok-tuner":
                status_path = Path(self.server.engine.state_path).parent / "grok-tuner.json"
                self._json({"ok": True, "grok_tuner": grok_tuner.load_status(status_path)})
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
                revision = payload.get("revision")
                if revision is None:
                    self._log_auto_rejection(payload, None, "missing_revision")
                    self._error(
                        409,
                        "Auto settings changed elsewhere; refresh the desk before saving",
                    )
                    return
                try:
                    revision = int(revision)
                except (TypeError, ValueError):
                    raise PaperError("revision must be an integer") from None
                try:
                    auto = self.server.engine.set_auto(
                            bool(payload.get("enabled")),
                            coin=payload.get("coin"),
                            strategy=payload.get("strategy"),
                            interval=payload.get("interval"),
                            sizing=payload.get("sizing"),
                            max_drawdown_pct=payload.get("max_drawdown_pct"),
                            copy_enabled=(
                                bool(payload["copy_enabled"])
                                if "copy_enabled" in payload
                                else None
                            ),
                            copy_wallets=(
                                payload["copy_wallets"]
                                if "copy_wallets" in payload
                                else None
                            ),
                            copy_scale=(
                                payload["copy_scale"]
                                if "copy_scale" in payload
                                else None
                            ),
                            expected_revision=revision,
                        )
                except AutoConflict as exc:
                    self._log_auto_rejection(payload, revision, "stale_revision")
                    self._json(
                        {
                            "ok": False,
                            "error": str(exc),
                            "auto": self.server.engine.auto_config(),
                        },
                        409,
                    )
                    return
                if self.server.auto:
                    if auto.get("enabled"):
                        self.server.auto.start()
                    self.server.auto.wake()
                # The setting is already saved; a dead feed must not turn a
                # successful config change into an error response.
                try:
                    state = self._state()
                except PaperError:
                    state = None
                self._json({"ok": True, "auto": auto, "state": state})
                return
            if path == "/api/kill":
                if payload.get("confirm") != "kill":
                    raise PaperError('kill switch requires {"confirm": "kill"}')
                result = self.server.engine.kill_switch()
                if self.server.auto:
                    self.server.auto.stop()
                self._json({"ok": True, **result, "state": self._state()})
                return
            if path == "/api/reset":
                if payload.get("confirm") != "reset":
                    raise PaperError('reset requires {"confirm": "reset"}')
                revision = payload.get("revision")
                if revision is None:
                    self._log_reset_rejection(None, "missing_revision")
                    self._error(
                        409,
                        "Paper account changed elsewhere; refresh the desk before resetting",
                    )
                    return
                try:
                    revision = int(revision)
                except (TypeError, ValueError):
                    raise PaperError("revision must be an integer") from None
                try:
                    self.server.engine.reset(expected_revision=revision)
                except ResetConflict as exc:
                    self._log_reset_rejection(revision, "stale_revision")
                    self._json(
                        {
                            "ok": False,
                            "error": str(exc),
                            "revision": self.server.engine.revision,
                        },
                        409,
                    )
                    return
                self._json({"ok": True, "revision": self.server.engine.revision, "state": self._state()})
                return
            if path == "/api/grok-tune":
                # Advisory only: reads desk state and asks Grok for tuning
                # suggestions. Never places orders or changes config.
                status_path = Path(self.server.engine.state_path).parent / "grok-tuner.json"
                result = grok_tuner.run_once(self.server.engine, status_path=status_path)
                status = 200 if result.get("ok") else 503
                self._json({"ok": bool(result.get("ok")), "grok_tuner": result}, status)
                return
            if path == "/api/grok-apply":
                # Explicit user-confirmed apply of specific settings.
                # Grok cannot call this; the user picks the fields and the
                # server re-validates them before writing via set_auto.
                if payload.get("confirm") != "apply":
                    raise PaperError('grok apply requires {"confirm": "apply"}')
                try:
                    result = grok_tuner.apply_suggestions(self.server.engine, payload)
                except grok_tuner.GrokApplyError as exc:
                    self._json({"ok": False, "error": str(exc)}, 400)
                    return
                self._json({"ok": True, **result, "state": self._state()})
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
        engine = self.server.engine
        tracked = sorted(set(COINS) | set(engine.held_coins()))
        snapshot: dict | None = None
        stale = False
        try:
            snapshot = self.server.market.snapshot(tracked)
        except MarketError as exc:
            held = engine.held_coins()
            marks = self.server.last_marks
            if held and not all(coin in marks for coin in held):
                raise PaperError(f"market data unavailable: {exc}") from exc
            snapshot = {coin: marks[coin] for coin in tracked if coin in marks}
            stale = True
        else:
            self.server.last_marks.update(snapshot)
            self.server.last_market_read = time.time()
        # One snapshot per request: trigger/pending checks reuse it instead of
        # re-fetching every coin's book. Protective exits never act on frozen
        # (last-known) prices, so they only run on a fresh snapshot.
        if not stale and snapshot is not None:
            # Pending limits first so a filled order's new position is also
            # trigger-checked below against the same marks.
            try:
                engine.check_pending_orders(snapshot)
            except PaperError:
                pass
            try:
                engine.check_triggers(snapshot)
            except PaperError:
                # Protective exits need live marks. Never act on frozen prices.
                pass
            # Trigger/pending fills may have changed held coins; fetch any
            # newly held coin the pre-check snapshot did not cover.
            missing = [c for c in engine.held_coins() if c not in snapshot]
            if missing:
                try:
                    extra = self.server.market.snapshot(missing)
                except MarketError:
                    extra = {}
                snapshot.update(extra)
                self.server.last_marks.update(snapshot)
        assert snapshot is not None
        state = engine.state(snapshot)
        decorate_state(state, self.server)
        state["stale"] = stale
        state["stale_since"] = (
            _iso(self.server.last_market_read) if stale and self.server.last_market_read else None
        )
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
    oos = oos_watch.OOSWatcher(
        ages_path=engine.state_path.parent / "listing-ages.json",
        status_path=engine.state_path.parent / "oos-watch.json",
        results_dir=engine.state_path.parent / "oos-watch",
    )
    oos.start()
    llm_client = llm_local.OllamaClient()
    agent = desk_agent.DeskAgent(
        engine,
        market,
        status_path=engine.state_path.parent / "desk-agent.json",
        auto_trader=auto,
        llm_client=llm_client,
    )
    server.desk_agent = agent
    agent.start()
    scout = scout_agent.ScoutAgent(
        engine,
        market,
        status_path=engine.state_path.parent / "scout-agent.json",
        llm_client=llm_client,
    )
    server.scout_agent = scout
    scout.start()
    grok = grok_tuner.GrokOverseer(
        engine,
        status_path=engine.state_path.parent / "grok-tuner.json",
    )
    server.grok_overseer = grok
    grok.start()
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
        oos.stop()
        agent.stop()
        scout.stop()
        grok.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
