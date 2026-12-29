#!/usr/bin/env python3
"""Offline tests for local Ollama advisory summaries. No network, paper only."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from paper_desk import llm_local
from paper_desk.desk_agent import check_once as desk_check_once
from paper_desk.scout_agent import scan_once
from paper_desk.engine import PaperEngine
from test_paper_engine import FakeMarket


class FakeLLM:
    def __init__(self, text="Calm paper desk; watch fee drag.", *, fail=False, calls=None):
        self.enabled = True
        self.model_name = "qwen2.5:7b"
        self.min_seconds = 600.0
        self._text = text
        self._fail = fail
        self.calls = calls if calls is not None else []

    def complete(self, system, user):
        self.calls.append((system, user))
        if self._fail:
            raise RuntimeError("ollama down")
        return self._text


class _FakeResp:
    def __init__(self, payload):
        self._raw = json.dumps(payload).encode()

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class LlmLocalAgentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.market = FakeMarket()
        self.engine = PaperEngine(Path(self.temp.name) / "paper-state.json", self.market)

    def test_desk_summary_stored_and_throttled(self):
        self.engine.set_auto(True, coin="EVERY", interval="15m", sizing="normal")
        fake = FakeLLM("Status calm. Watch fee drag and churn.")
        path = Path(self.temp.name) / "desk-agent.json"
        s1 = desk_check_once(self.engine, self.market, status_path=path, llm_client=fake)
        self.assertTrue(s1["llm"]["enabled"])
        self.assertEqual(s1["llm"]["model"], "qwen2.5:7b")
        self.assertIn("fee drag", s1["llm"]["summary"])
        self.assertTrue(s1["health"]["ok"])
        s2 = desk_check_once(self.engine, self.market, status_path=path, llm_client=fake)
        self.assertEqual(len(fake.calls), 1)  # throttled within min_seconds
        self.assertEqual(s2["llm"]["summary"], s1["llm"]["summary"])

    def test_desk_llm_failure_is_fail_soft(self):
        self.engine.set_auto(True, coin="EVERY", interval="15m", sizing="normal")
        path = Path(self.temp.name) / "desk-agent.json"
        status = desk_check_once(
            self.engine, self.market, status_path=path, llm_client=FakeLLM(fail=True)
        )
        self.assertTrue(status["health"]["ok"])
        self.assertIn("recommendations", status)
        self.assertIn("ollama down", status["llm"]["error"])

    def test_scout_summary_and_no_trade_side_effects(self):
        self.market.universe_rows = [
            {"name": "RUNNER", "mark": 5.0, "volume_24h": 900_000.0, "change_24h": 18.0, "max_leverage": 10, "sz_decimals": 2},
        ]
        path = Path(self.temp.name) / "scout-agent.json"
        before = self.engine.state()
        status = scan_once(self.engine, self.market, status_path=path, llm_client=FakeLLM("RUNNER leads; treat as watch-only."))
        self.assertIn("watch-only", status["llm"]["summary"])
        self.assertTrue(status["findings"])
        after = self.engine.state()
        self.assertEqual(after["positions"], before["positions"])
        self.assertEqual(after["auto"]["enabled"], before["auto"]["enabled"])

    def test_client_parses_chat_and_resolves_model(self):
        calls = []

        bodies = []

        def fake_urlopen(request, timeout=None):
            url = request.full_url
            calls.append(url)
            if url.endswith("/api/tags"):
                return _FakeResp({"models": [{"name": "other:1b"}, {"name": "qwen2.5:7b"}]})
            bodies.append(json.loads(request.data.decode("utf-8")))
            return _FakeResp({"message": {"content": "  Short   summary  "}})

        client = llm_local.OllamaClient(base_url="http://127.0.0.1:11434", model="missing:7b", enabled=True)
        with mock.patch("paper_desk.llm_local.urllib.request.urlopen", side_effect=fake_urlopen):
            self.assertEqual(client.complete("sys", "user"), "Short summary")
            self.assertEqual(client.complete("sys", "user", num_predict=900, json_mode=True), "Short summary")
            schema = {"type": "object", "properties": {"summary": {"type": "string"}}}
            self.assertEqual(client.complete("sys", "user", num_predict=900, response_schema=schema), "Short summary")
        self.assertEqual(client.model_name, "qwen2.5:7b")
        self.assertEqual(bodies[0]["options"]["num_predict"], 220)
        self.assertNotIn("format", bodies[0])
        self.assertEqual(bodies[1]["options"]["num_predict"], 900)
        self.assertEqual(bodies[1]["format"], "json")
        self.assertEqual(bodies[2]["format"]["type"], "object")

    def test_client_disabled_via_env(self):
        with mock.patch.dict("os.environ", {"DESK_LLM_ENABLED": "0"}):
            self.assertFalse(llm_local.OllamaClient().enabled)


if __name__ == "__main__":
    unittest.main()
