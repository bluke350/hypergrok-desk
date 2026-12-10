#!/usr/bin/env python3
"""Automated tests for the exchange-approval-gate preflight.

These drive the real `gate_check` and `role_pass` entry points against temporary desk
folders, so the block cases run in one command instead of by hand. They use the pinned
checkout for release verification and skip if it is absent or not at the pin.

  python3 tools/test_preflight.py -v

Covered:
  - Execution Trader blocked while the gate is unverified (exit 5, no pass written)
  - read-only role allowed and its pass records the gate state
  - --require-gate blocks a read-only role
  - a verified gate unlocks the Execution Trader but the pass stays prompt-only (no send)
  - a verified gate with no key still leaves no key material behind
  - a merely declared gate does not unlock it
  - partial coverage is refused at record time
  - key material blocks every role (exit 2)
  - key-like text in --ask is refused (exit 3)

Standard library only. No network, no key, no order.
"""

from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gate_check  # noqa: E402
import role_pass  # noqa: E402

CHECKOUT = Path(__file__).resolve().parents[2] / "hypergrok"
DESK_MD = "# Desk record\n\n- engagement level: research\n- status: research-only\n"
# Assembled at runtime: a literal on disk would be (correctly) flagged by gate_check.
FAKE_KEY = "0x" + "11" * 32
GATE_ARGS = [
    "--record",
    "--runtime",
    "Grok Bot",
    "--control",
    "Auto-review Ask first",
    "--covers",
    "sdk,script,http",
    "--evidence",
    "test fixture only; not a real readback",
]


def call(module_main, argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = module_main(argv)
    return code, out.getvalue(), err.getvalue()


class PreflightTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not (CHECKOUT / ".git").exists():
            raise unittest.SkipTest(f"no checkout at {CHECKOUT}")
        ok, _facts, problems = role_pass.verify_release(CHECKOUT)
        if not ok:
            raise unittest.SkipTest("checkout is not the pinned release: " + "; ".join(problems))

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.desk = Path(self._tmp.name)
        (self.desk / "desk.md").write_text(DESK_MD, encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def pass_file(self, role: str) -> Path | None:
        files = sorted((self.desk / "passes").glob(f"*-{role}.md"))
        return files[-1] if files else None

    def record_gate(self, *, confirmed: bool) -> tuple[int, str]:
        argv = ["--desk-root", str(self.desk), *GATE_ARGS]
        if confirmed:
            argv.append("--confirm-verified")
        code, out, _err = call(gate_check.main, argv)
        return code, out

    # --- block cases -----------------------------------------------------

    def test_execution_trader_blocked_without_gate(self) -> None:
        code, _out, err = call(
            role_pass.main,
            ["--role", "execution-trader", "--ask", "Execute HG-20261210-01.",
             "--desk-root", str(self.desk), "--checkout", str(CHECKOUT)],
        )
        self.assertEqual(code, 5)
        self.assertIn("BLOCKED preflight", err)
        self.assertIsNone(self.pass_file("execution-trader"))

    def test_require_gate_blocks_read_only_role(self) -> None:
        code, _out, _err = call(
            role_pass.main,
            ["--role", "market-analyst", "--ask", "Brief us on BTC.", "--require-gate",
             "--desk-root", str(self.desk), "--checkout", str(CHECKOUT)],
        )
        self.assertEqual(code, 5)
        self.assertIsNone(self.pass_file("market-analyst"))

    def test_partial_coverage_refused(self) -> None:
        code, _out, _err = call(
            gate_check.main,
            ["--desk-root", str(self.desk), "--record", "--runtime", "Grok Bot",
             "--control", "x", "--covers", "sdk", "--evidence", "test"],
        )
        self.assertEqual(code, 1)

    def test_declared_gate_does_not_unlock(self) -> None:
        code, _out = self.record_gate(confirmed=False)
        self.assertEqual(code, 1)
        code, _out, _err = call(
            role_pass.main,
            ["--role", "execution-trader", "--ask", "Execute HG-20261210-01.",
             "--desk-root", str(self.desk), "--checkout", str(CHECKOUT)],
        )
        self.assertEqual(code, 5)

    def test_key_material_blocks_every_role(self) -> None:
        (self.desk / "leak.md").write_text(f"leaked: {FAKE_KEY}\n", encoding="utf-8")
        for role in ("market-analyst", "execution-trader"):
            code, _out, err = call(
                role_pass.main,
                ["--role", role, "--ask", "Brief us on BTC.",
                 "--desk-root", str(self.desk), "--checkout", str(CHECKOUT)],
            )
            self.assertEqual(code, 2, role)
            self.assertIn("key material present", err)
            self.assertIsNone(self.pass_file(role))

    def test_secret_in_ask_refused(self) -> None:
        code, _out, err = call(
            role_pass.main,
            ["--role", "market-analyst",
             "--ask", "use key " + FAKE_KEY,
             "--desk-root", str(self.desk), "--checkout", str(CHECKOUT)],
        )
        self.assertEqual(code, 3)
        self.assertIn("refused", err)

    # --- allow cases -----------------------------------------------------

    def test_read_only_role_allowed_and_records_gate_state(self) -> None:
        code, _out, err = call(
            role_pass.main,
            ["--role", "market-analyst", "--ask", "Brief us on BTC.",
             "--desk-root", str(self.desk), "--checkout", str(CHECKOUT)],
        )
        self.assertEqual(code, 0, err)
        path = self.pass_file("market-analyst")
        self.assertIsNotNone(path)
        text = path.read_text(encoding="utf-8")
        self.assertIn("- preflight: unverified", text)
        self.assertIn("read-only pass", text)

    def test_verified_gate_unlocks_execution_trader(self) -> None:
        code, _out = self.record_gate(confirmed=True)
        self.assertEqual(code, 0)
        check_code, check_out, _err = call(
            gate_check.main,
            ["--desk-root", str(self.desk), "--checkout", str(CHECKOUT)],
        )
        self.assertEqual(check_code, 0, check_out)
        code, _out, err = call(
            role_pass.main,
            ["--role", "execution-trader", "--ask", "Execute HG-20261210-01.",
             "--desk-root", str(self.desk), "--checkout", str(CHECKOUT)],
        )
        self.assertEqual(code, 0, err)
        text = self.pass_file("execution-trader").read_text(encoding="utf-8")
        self.assertIn("- preflight: verified", text)
        self.assertIn("gate required", text)

    def test_verified_gate_exec_trader_pass_is_still_prompt_only(self) -> None:
        """A verified gate lets the pass run; it still cannot send anything."""
        code, _out = self.record_gate(confirmed=True)
        self.assertEqual(code, 0)
        code, _out, err = call(
            role_pass.main,
            ["--role", "execution-trader", "--ask", "Execute HG-20261210-01.",
             "--desk-root", str(self.desk), "--checkout", str(CHECKOUT)],
        )
        self.assertEqual(code, 0, err)
        text = self.pass_file("execution-trader").read_text(encoding="utf-8")
        self.assertIn("No ticket here means no send", text)
        self.assertIn("- runner: none", text)
        self.assertIn("prompt-only pass", text)
        # No key may appear and the desk must still hold no key material.
        _gate_code, report = gate_check.check(self.desk, CHECKOUT)
        self.assertEqual(report["key_material"]["files"], [])
        self.assertEqual(report["key_material"]["env_vars"], [])

    def test_gate_report_never_authorises_by_default(self) -> None:
        code, report = gate_check.check(self.desk, CHECKOUT)
        self.assertEqual(code, 1)
        self.assertFalse(report["may_provision_key"])
        self.assertFalse(report["gate"]["present"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
