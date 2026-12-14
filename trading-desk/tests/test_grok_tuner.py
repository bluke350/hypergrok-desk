import os
import unittest
from pathlib import Path
from unittest.mock import patch

from paper_desk import grok_tuner


class GrokTunerTests(unittest.TestCase):
    def test_extract_json_object_plain(self):
        payload = grok_tuner._extract_json_object('{"summary":"ok","confidence":"low","recommendations":[],"watchouts":[]}')
        self.assertEqual(payload["summary"], "ok")

    def test_extract_json_object_wrapped(self):
        payload = grok_tuner._extract_json_object("here you go\n```json\n{\"summary\":\"x\",\"confidence\":\"high\",\"recommendations\":[],\"watchouts\":[]}\n```")
        self.assertEqual(payload["confidence"], "high")

    def test_normalize_advice_bounds_and_defaults(self):
        advice = grok_tuner.normalize_advice({
            "summary": "s",
            "confidence": "banana",
            "recommendations": [
                {"setting": "cooldown_bars", "current": 10, "suggested": 20, "reason": "lower churn", "priority": "high"},
                "bad",
            ] * 10,
            "watchouts": ["w1", 2],
        })
        self.assertEqual(advice["confidence"], "low")
        self.assertEqual(len(advice["recommendations"]), 5)
        self.assertEqual(advice["recommendations"][0]["setting"], "cooldown_bars")
        self.assertEqual(advice["watchouts"][0], "w1")

    def test_load_status_reports_configured_without_exposing_key(self):
        with patch.dict(os.environ, {"XAI_API_KEY": "secret-value"}, clear=False):
            status = grok_tuner.load_status(Path("/tmp/definitely-no-grok-tuner.json"))
        self.assertTrue(status["configured"])
        self.assertNotIn("secret-value", str(status))
        self.assertNotIn("api_key", status)

    def test_read_secret_falls_back_to_secrets_file(self):
        secrets = Path("/tmp/grok-test-secrets")
        secrets.write_text("# comment\nXAI_API_KEY=file-secret\n", encoding="utf-8")
        try:
            with patch.dict(os.environ, {"XAI_API_KEY": ""}, clear=False):
                os.environ.pop("XAI_API_KEY", None)
                with patch.object(grok_tuner, "_SECRETS_FILE", secrets):
                    self.assertEqual(grok_tuner._read_secret("XAI_API_KEY"), "file-secret")
                    self.assertTrue(grok_tuner._xai_configured())
        finally:
            secrets.unlink(missing_ok=True)

    def test_is_de_risk_copy_scale(self):
        self.assertTrue(grok_tuner._is_de_risk({"copy_scale": 1.0}, "copy_scale", 0.5))
        self.assertFalse(grok_tuner._is_de_risk({"copy_scale": 0.5}, "copy_scale", 1.0))
        advice = {"recommendations": []}
        class E:
            def auto_config(self):
                return {"enabled": True, "coin": "EVERY", "strategy": "ema", "interval": "1m", "sizing": "normal", "max_drawdown_pct": 10, "copy_enabled": True, "copy_scale": 1.0, "revision": 1}
            def set_auto(self, enabled, **kw):
                out = dict(self.auto_config()); out.update({k: v for k, v in kw.items() if v is not None}); out["enabled"] = enabled; out["revision"] = 2
                return out
        result = grok_tuner.safe_auto_apply(E(), {"recommendations": [{"setting": "copy_scale", "suggested": 0.5}]})
        self.assertEqual(result["applied"], {"copy_scale": 0.5})

    def test_auto_apply_safe_default_on(self):
        import importlib
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GROK_OVERSEER_AUTO_APPLY_SAFE", None)
            m = importlib.reload(grok_tuner)
            self.assertTrue(m.AUTO_APPLY_SAFE)

    def test_run_once_missing_key_is_reported_not_raised(self):
        class FakeEngine:
            def auto_config(self):
                return {"enabled": False, "interval": "1m", "sizing": "normal", "strategy": "ema"}
            def all_fills(self):
                return []
            def state(self, snapshot):
                return {"account": {"starting_equity": 100, "equity": 100, "cash": 100, "buying_power": 300, "realized_pnl": 0, "unrealized_pnl": 0, "return_pct": 0}, "positions": []}
            def daily_pnl(self):
                return []
            def held_coins(self):
                return []

        with patch.dict(os.environ, {}, clear=True):
            # preserve no XAI key and no secrets-file fallback
            os.environ.pop("XAI_API_KEY", None)
            out = Path("/tmp/grok-tuner-test.json")
            with patch.object(grok_tuner, "_SECRETS_FILE", Path("/tmp/no-such-grok-secrets")):
                status = grok_tuner.run_once(FakeEngine(), status_path=out)
        self.assertFalse(status["ok"])
        self.assertIn("XAI_API_KEY", status["last_error"])
        self.assertTrue(out.exists())
        out.unlink(missing_ok=True)

    def test_validate_apply_accepts_known_fields(self):
        clean = grok_tuner.validate_apply_payload({"confirm":"apply","settings":{"sizing":"normal","interval":"5m","max_drawdown_pct":15}})
        self.assertEqual(clean["sizing"], "normal")
        self.assertEqual(clean["interval"], "5m")
        self.assertEqual(clean["max_drawdown_pct"], 15.0)

    def test_validate_apply_rejects_risky_or_unknown(self):
        for bad in ({"leverage": 10}, {"copy_enabled": True}, {"universe": "NEW"}, {"sizing": "conservative"}, {"interval": "7x"}):
            with self.assertRaises(grok_tuner.GrokApplyError):
                grok_tuner.validate_apply_payload(bad)

    def test_validate_apply_flat_form(self):
        clean = grok_tuner.validate_apply_payload({"sizing":"aggressive"})
        self.assertEqual(clean, {"sizing":"aggressive"})

    def test_profit_digest_zero_trades(self):
        class E:
            def all_fills(self): return []
        d = grok_tuner._profit_digest(E(), {}, {"account": {"equity": 100, "starting_equity": 100}, "equity_curve": []})
        self.assertEqual(d["closed_trades"], 0)
        self.assertIsNone(d["expectancy_per_trade"])

    def test_is_de_risk_and_safe_auto_apply_blocks_risk_up(self):
        self.assertTrue(grok_tuner._is_de_risk({"sizing":"aggressive"}, "sizing", "normal"))
        self.assertFalse(grok_tuner._is_de_risk({"sizing":"normal"}, "sizing", "aggressive"))
        self.assertTrue(grok_tuner._is_de_risk({"interval":"1m"}, "interval", "15m"))
        self.assertFalse(grok_tuner._is_de_risk({"interval":"15m"}, "interval", "1m"))
        self.assertTrue(grok_tuner._is_de_risk({"max_drawdown_pct":10}, "max_drawdown_pct", 5))
        self.assertFalse(grok_tuner._is_de_risk({"max_drawdown_pct":5}, "max_drawdown_pct", 10))

    def test_safe_auto_apply_only_derisks(self):
        class E:
            def auto_config(self):
                return {"enabled": True, "coin": "EVERY", "strategy": "auto", "interval": "1m", "sizing": "aggressive", "max_drawdown_pct": 10, "copy_enabled": False, "copy_scale": 1.0, "revision": 1}
            def set_auto(self, enabled, **kw):
                out = dict(self.auto_config()); out.update({k: v for k, v in kw.items() if v is not None}); out["enabled"] = enabled; out["revision"] = 2
                return out
        advice = {"recommendations": [
            {"setting": "sizing", "suggested": "normal"},
            {"setting": "interval", "suggested": "15m"},
            {"setting": "strategy", "suggested": "ema"},
        ]}
        result = grok_tuner.safe_auto_apply(E(), advice)
        self.assertEqual(result["applied"], {"sizing": "normal", "interval": "15m"})
        self.assertEqual(len(result["blocked"]), 1)
        self.assertEqual(result["blocked"][0]["setting"], "strategy")

    def test_normalize_advice_includes_next_check(self):
        self.assertIsNone(grok_tuner.normalize_advice({})["next_check"])
        a = grok_tuner.normalize_advice({"next_check": "collect 10 more closes; pass if expectancy>0"})
        self.assertIn("10 more", a["next_check"])

