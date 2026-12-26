#!/usr/bin/env python3
"""Local Ollama LLM helper for paper-desk agents (advisory only).

Uses a locally installed Ollama model (default ``qwen2.5:7b`` on
``http://127.0.0.1:11434``) via stdlib ``urllib`` only. This module never
places orders, never touches ``/exchange``, never reads secrets, and never
changes desk config. Agent LLM output is a short summary/watchout string
stored in the agent status JSON (``llm.summary``); on any failure the
existing rule-based recommendations/findings are kept unchanged.

Env knobs:
  - ``DESK_LLM_ENABLED``: unset/``1`` enables; ``0``/``false``/``no``/``off``
    disables (agents then report ``llm.enabled=false`` and stay rule-only).
  - ``OLLAMA_BASE_URL``: default ``http://127.0.0.1:11434``.
  - ``OLLAMA_MODEL``: default ``qwen2.5:7b``; if that exact tag is absent
    the client falls back to an installed ``qwen2.5`` 7B tag from
    ``GET /api/tags``.
  - ``DESK_LLM_TIMEOUT_SECONDS``: default ``60``.
  - ``DESK_LLM_MIN_SECONDS``: minimum seconds between LLM calls per agent,
    default ``600`` (the 60s rule-based loops are never blocked by the LLM).
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any, Callable

DEFAULT_BASE_URL = "http://127.0.0.1:11434"
DEFAULT_MODEL = "qwen2.5:7b"
DEFAULT_TIMEOUT_SECONDS = 60.0
DEFAULT_MIN_SECONDS = 600.0


def _env_bool(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off", ""} if raw.strip() else default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name) or default)
    except (TypeError, ValueError):
        return default


class OllamaClient:
    """Minimal, fail-soft Ollama ``/api/chat`` client. Construction does no I/O."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        model: str | None = None,
        timeout_seconds: float | None = None,
        min_seconds: float | None = None,
        enabled: bool | None = None,
    ) -> None:
        self.base_url = (base_url or os.environ.get("OLLAMA_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.model = model or os.environ.get("OLLAMA_MODEL") or DEFAULT_MODEL
        self.timeout_seconds = (
            float(timeout_seconds) if timeout_seconds is not None
            else _env_float("DESK_LLM_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS)
        )
        self.min_seconds = (
            float(min_seconds) if min_seconds is not None
            else _env_float("DESK_LLM_MIN_SECONDS", DEFAULT_MIN_SECONDS)
        )
        self.enabled = _env_bool("DESK_LLM_ENABLED", True) if enabled is None else bool(enabled)
        self._resolved_model: str | None = None

    # -- HTTP helpers --------------------------------------------------
    def _request_json(self, path: str, payload: dict[str, Any] | None, *, timeout: float) -> dict[str, Any]:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            self.base_url + path,
            data=data,
            headers={"Content-Type": "application/json", "User-Agent": "hypergrok-paper-desk/1"},
            method="GET" if payload is None else "POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            raise RuntimeError(f"Ollama HTTP {exc.code}: {detail}") from exc
        except (TimeoutError, urllib.error.URLError, OSError) as exc:
            raise RuntimeError(f"Ollama request failed: {exc}") from exc
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
        if not isinstance(parsed, dict):
            raise RuntimeError("Ollama response was not a JSON object")
        return parsed

    def resolve_model(self) -> str:
        """Return the configured model, falling back to an installed Qwen2.5 7B tag."""
        if self._resolved_model:
            return self._resolved_model
        resolved = self.model
        try:
            tags = self._request_json("/api/tags", None, timeout=min(5.0, self.timeout_seconds))
            names = [str(m.get("name") or "") for m in (tags.get("models") or []) if isinstance(m, dict)]
            if self.model in names:
                resolved = self.model
            else:
                for pred in (
                    lambda n: n.startswith("qwen2.5") and "7b" in n,
                    lambda n: "qwen2.5" in n and "7b" in n,
                    lambda n: "qwen" in n and "7b" in n,
                ):
                    hit = next((n for n in names if pred(n)), None)
                    if hit:
                        resolved = hit
                        break
        except Exception:
            resolved = self.model
        self._resolved_model = resolved
        return resolved

    @property
    def model_name(self) -> str:
        return self._resolved_model or self.model

    def complete(
        self,
        system: str,
        user: str,
        *,
        num_predict: int = 220,
        json_mode: bool = False,
        response_schema: dict[str, Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> str:
        """One bounded chat completion. Raises RuntimeError on any failure."""
        body = {
            "model": self.resolve_model(),
            "stream": False,
            "temperature": 0.2,
            "options": {"num_predict": max(1, int(num_predict))},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        if response_schema is not None:
            body["format"] = response_schema
        elif json_mode:
            body["format"] = "json"
        timeout = self.timeout_seconds if timeout_seconds is None else float(timeout_seconds)
        payload = self._request_json("/api/chat", body, timeout=timeout)
        message = payload.get("message") or {}
        content = message.get("content") or ""
        if isinstance(content, list):
            content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
        text = " ".join(str(content).split()).strip()
        if not text:
            raise RuntimeError("Ollama returned empty content")
        return text


def _parse_llm_json(text: str) -> dict[str, Any] | None:
    """Best-effort parse of a JSON object from model output."""
    raw = str(text or "").strip()
    if not raw:
        return None
    # accept a plain JSON object or an object wrapped in text/fences
    candidates = [raw]
    if "{" in raw and "}" in raw:
        candidates.append(raw[raw.find("{"): raw.rfind("}") + 1])
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except Exception:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def enrich_llm(
    llm_state: Any,
    client: Any,
    system: str,
    user: str,
    *,
    now_ts: float,
    now_iso: str,
    parse_iso: Callable[[object], float | None],
    cap: int = 900,
) -> dict[str, Any]:
    """Return the next ``llm`` status dict. Never raises.

    Preserves the previous summary when disabled or throttled; records an
    error (and still stamps ``checked_at`` to throttle retries) on failure.

    If the model returns JSON with ``summary``/``action``/``reason``, those
    fields are stored. Otherwise the whole reply is stored as ``summary``.
    """
    state: dict[str, Any] = dict(llm_state) if isinstance(llm_state, dict) else {}
    state.setdefault("provider", "ollama")
    if client is None or not getattr(client, "enabled", False):
        state["enabled"] = False
        state.setdefault("model", getattr(client, "model_name", DEFAULT_MODEL) if client else DEFAULT_MODEL)
        return state
    state["enabled"] = True
    state["model"] = getattr(client, "model_name", DEFAULT_MODEL)
    last = parse_iso(state.get("checked_at"))
    min_seconds = float(getattr(client, "min_seconds", DEFAULT_MIN_SECONDS) or 0)
    if last is not None and now_ts - last < min_seconds:
        return state
    try:
        text = client.complete(system, user)
        parsed = _parse_llm_json(text)
        if parsed:
            summary = parsed.get("summary") if parsed.get("summary") is not None else text
            state["summary"] = " ".join(str(summary).split()).strip()[:cap]
            action = parsed.get("action")
            state["recommendation"] = " ".join(str(action).split()).strip().lower()[:60] if action else None
            reason = parsed.get("reason")
            state["recommendation_reason"] = " ".join(str(reason).split()).strip()[:300] if reason else None
        else:
            state["summary"] = " ".join(str(text).split()).strip()[:cap]
        state["error"] = None
        state["model"] = getattr(client, "model_name", state.get("model", DEFAULT_MODEL))
    except Exception as exc:  # fail-soft: rule-based output stays untouched
        state["error"] = str(exc)[:300]
        state.setdefault("summary", None)
    state["checked_at"] = now_iso
    return state
