import unittest
from paper_desk import live_readiness

class LiveReadinessTests(unittest.TestCase):
    def test_fail_closed_on_live_execution(self):
        state = {"account": {"starting_equity": 100}, "auto": {"enabled": True}, "fills": [], "equity_curve": [], "journal": [], "forward_review": {"verdict": "insufficient_sample"}, "feed_health": {"ok": True}, "grok_tuner": {}}
        out = live_readiness.evaluate(state)
        self.assertFalse(out["live_execution_enabled"])
        self.assertFalse(out["live_ready_paper_gates"])
        self.assertEqual(out["target_live_usd"], 20.0)
        names = {g["name"] for g in out["gates"]}
        self.assertIn("sample_closed_trades", names)

    def test_metrics_positive_net(self):
        fills = [
            {"kind": "auto_flip", "ts": "2026-01-01T00:00:00Z", "realized_pnl": 2.0, "fee": 0.1},
            {"kind": "auto_flip", "ts": "2026-01-02T00:00:00Z", "realized_pnl": -1.0, "fee": 0.1},
        ]
        state = {"account": {"starting_equity": 100}, "auto": {"enabled": True}, "fills": fills, "equity_curve": [{"equity": 100}, {"equity": 101}], "journal": [{}]*1, "forward_review": {"verdict": "ok"}, "feed_health": {"ok": True}, "grok_tuner": {}}
        out = live_readiness.evaluate(state)
        self.assertAlmostEqual(out["metrics"]["net_after_fees"], 0.8, places=3)
        self.assertAlmostEqual(out["metrics"]["span_days"], 1.0, places=3)
