#!/usr/bin/env python3
"""Tests for the GitHub Actions job-summary writer.

The summary is only a convenience layer, so the rule it must not break is that it
never reports PASS unless the authoritative step outcome succeeded *and* the captured
JSON is clean. These tests pin that, plus the small formatting helpers that keep the
Markdown table and <details> blocks well formed.

  python3 tools/test_ci_summary.py -v

Standard library only. No network, no key, no order, no journal writes.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ci_summary  # noqa: E402


def call_main(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = ci_summary.main(argv)
    return code, out.getvalue(), err.getvalue()


class ClipTests(unittest.TestCase):
    def test_keeps_the_last_lines(self) -> None:
        text = "\n".join(f"line {number}" for number in range(10))
        self.assertEqual(ci_summary.clip(text, lines=3), "line 7\nline 8\nline 9")

    def test_keeps_the_last_characters(self) -> None:
        clipped = ci_summary.clip("x" * 500, chars=100)
        self.assertEqual(len(clipped), 100)
        self.assertEqual(clipped, "x" * 100)

    def test_clips_characters_after_line_selection(self) -> None:
        clipped = ci_summary.clip("a" * 300 + "\n" + "b" * 300, lines=5, chars=50)
        self.assertEqual(len(clipped), 50)
        self.assertTrue(clipped.endswith("b" * 50))

    def test_strips_surrounding_blank_lines(self) -> None:
        self.assertEqual(ci_summary.clip("\n\n  ok  \n\n"), "ok")


class CellTests(unittest.TestCase):
    def test_escapes_pipes(self) -> None:
        self.assertEqual(ci_summary.cell("a | b"), "a \\| b")

    def test_collapses_whitespace(self) -> None:
        self.assertEqual(ci_summary.cell("a\n\tb   c"), "a b c")

    def test_renders_none_and_empty_as_blank(self) -> None:
        self.assertEqual(ci_summary.cell(None), "")
        self.assertEqual(ci_summary.cell(""), "")

    def test_truncates_long_values_with_an_ellipsis(self) -> None:
        rendered = ci_summary.cell("x" * (ci_summary.CELL_CHARS + 50))
        self.assertEqual(len(rendered), ci_summary.CELL_CHARS)
        self.assertTrue(rendered.endswith("…"))


class DetailsTests(unittest.TestCase):
    def test_empty_body_is_omitted(self) -> None:
        self.assertEqual(ci_summary.details("output", ""), [])
        self.assertEqual(ci_summary.details("output", "   "), [])

    def test_escapes_html_in_the_body(self) -> None:
        lines = ci_summary.details("output", "if a < b && c > d")
        self.assertIn("<details>", lines)
        self.assertIn("<summary>output</summary>", lines)
        self.assertIn("if a &lt; b &amp;&amp; c &gt; d", lines)
        self.assertIn("</details>", lines)

    def test_escapes_html_in_the_title(self) -> None:
        lines = ci_summary.details("a <b>", "body")
        self.assertIn("<summary>a &lt;b&gt;</summary>", lines)


class WriteSummaryTests(unittest.TestCase):
    def test_creates_parent_directory_and_trailing_newline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "nested" / "summary.md"
            ci_summary.write_summary(["## desk checks", "", "Result: **PASS**"], str(target))
            self.assertEqual(
                target.read_text(encoding="utf-8"),
                "## desk checks\n\nResult: **PASS**\n",
            )


class DeskSummaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write_json(self, payload: object) -> Path:
        path = self.tmp / "desk-checks.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_missing_json_fails_and_explains(self) -> None:
        lines = ci_summary.desk(self.tmp / "absent.json", "failure")
        text = "\n".join(lines)
        self.assertIn("Result: **FAIL** (`failure`)", text)
        self.assertIn("No `desk-checks.json` was produced", text)

    def test_invalid_json_fails_with_the_parse_error(self) -> None:
        path = self.tmp / "desk-checks.json"
        path.write_text("{not json", encoding="utf-8")
        text = "\n".join(ci_summary.desk(path, "success"))
        self.assertIn("Result: **FAIL** (`success`)", text)
        self.assertIn("Cannot read `desk-checks.json`", text)

    def test_clean_payload_and_successful_step_passes(self) -> None:
        path = self.write_json(
            {
                "ok": True,
                "results": [
                    {"name": "release pin", "status": "PASS", "detail": "v1.10.2 @ e9f32dd8"},
                ],
            }
        )
        lines = ci_summary.desk(path, "success")
        text = "\n".join(lines)
        self.assertIn("Result: **PASS** (`success`)", text)
        self.assertIn("| Check | Status | Detail |", text)
        self.assertIn("| release pin | PASS | v1.10.2 @ e9f32dd8 |", text)

    def test_failed_step_overrides_a_passing_payload(self) -> None:
        path = self.write_json({"ok": True, "results": []})
        text = "\n".join(ci_summary.desk(path, "failure"))
        self.assertIn("Result: **FAIL** (`failure`)", text)
        self.assertIn("the failed step log is authoritative", text)

    def test_payload_ok_false_fails_even_when_the_step_succeeded(self) -> None:
        path = self.write_json({"ok": False, "results": []})
        text = "\n".join(ci_summary.desk(path, "success"))
        self.assertIn("Result: **FAIL** (`success`)", text)

    def test_fatal_row_fails_even_with_ok_true(self) -> None:
        path = self.write_json(
            {"ok": True, "results": [{"name": "gate", "status": "INFO", "fatal": True}]}
        )
        self.assertIn("Result: **FAIL**", "\n".join(ci_summary.desk(path, "success")))

    def test_failures_are_listed_with_output_and_reasons(self) -> None:
        path = self.write_json(
            {
                "ok": False,
                "results": [
                    {
                        "name": "desk doctor",
                        "status": "FAIL",
                        "detail": "exit 1",
                        "output": "boom <here>",
                        "reasons": ["missing desk.md", "bad release"],
                    }
                ],
            }
        )
        text = "\n".join(ci_summary.desk(path, "failure"))
        self.assertIn("### Failures", text)
        self.assertIn("<summary>desk doctor output</summary>", text)
        self.assertIn("boom &lt;here&gt;", text)
        self.assertIn("Blocking: missing desk.md; bad release", text)

    def test_failure_falls_back_to_detail_when_output_is_absent(self) -> None:
        path = self.write_json(
            {"ok": False, "results": [{"name": "gate", "status": "FAIL", "detail": "no key"}]}
        )
        text = "\n".join(ci_summary.desk(path, "failure"))
        self.assertIn("no key", text)

    def test_table_cells_are_pipe_escaped(self) -> None:
        path = self.write_json(
            {"ok": True, "results": [{"name": "a|b", "status": "PASS", "detail": "c|d"}]}
        )
        self.assertIn("| a\\|b | PASS | c\\|d |", "\n".join(ci_summary.desk(path, "success")))

    def test_unverified_gate_note_is_informational(self) -> None:
        path = self.write_json(
            {"ok": True, "results": [{"name": "exchange gate", "status": "INFO"}]}
        )
        text = "\n".join(ci_summary.desk(path, "success"))
        self.assertIn("Result: **PASS** (`success`)", text)
        self.assertIn("expected research state, not a failure", text)

    def test_unknown_outcome_is_reported_verbatim(self) -> None:
        self.assertIn("(`unknown`)", "\n".join(ci_summary.desk(self.tmp / "x.json", "")))


class PreflightSummaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write_log(self, text: str) -> Path:
        path = self.tmp / "preflight.log"
        path.write_text(text, encoding="utf-8")
        return path

    def test_missing_log_fails_and_explains(self) -> None:
        text = "\n".join(ci_summary.preflight(self.tmp / "absent.log", "failure"))
        self.assertIn("Result: **FAIL** (`failure`)", text)
        self.assertIn("No test log was produced", text)

    def test_passing_run_shows_counts_and_verdict(self) -> None:
        log = self.write_log(
            "............\n"
            "----------------------------------------------------------------------\n"
            "Ran 12 tests in 0.123s\n\nOK\n"
        )
        text = "\n".join(ci_summary.preflight(log, "success"))
        self.assertIn("Result: **PASS** (`success`)", text)
        self.assertIn("- Ran 12 tests in 0.123s", text)
        self.assertIn("- OK", text)
        self.assertIn("<summary>test output</summary>", text)

    def test_failed_step_overrides_ok_verdict_in_the_log(self) -> None:
        log = self.write_log("Ran 3 tests in 0.010s\n\nOK\n")
        text = "\n".join(ci_summary.preflight(log, "failure"))
        self.assertIn("Result: **FAIL** (`failure`)", text)

    def test_failure_verdict_is_shown(self) -> None:
        log = self.write_log("Ran 3 tests in 0.010s\n\nFAILED (failures=1)\n")
        text = "\n".join(ci_summary.preflight(log, "failure"))
        self.assertIn("- FAILED (failures=1)", text)

    def test_log_without_a_summary_line_still_produces_details(self) -> None:
        log = self.write_log("traceback only\n")
        text = "\n".join(ci_summary.preflight(log, "failure"))
        self.assertIn("<summary>test output</summary>", text)
        self.assertNotIn("- Ran", text)


class WeeklySummaryTests(unittest.TestCase):
    def test_success_lists_week_entries_review_and_pull_request(self) -> None:
        text = "\n".join(
            ci_summary.weekly(
                week="2026-W50",
                entries="7",
                review="trading-desk/reviews/2026-W50.md",
                has_entries="true",
                pr_number="12",
                pr_url="https://github.com/bluke350/hypergrok-desk/pull/12",
                outcome="success",
                approval_outcome="success",
            )
        )
        self.assertIn("## weekly review", text)
        self.assertIn("Week: **2026-W50**", text)
        self.assertIn("Result: **PASS** (`success`)", text)
        self.assertIn("| Journal entries | 7 |", text)
        self.assertIn("| Review file | trading-desk/reviews/2026-W50.md |", text)
        self.assertIn("[#12](https://github.com/bluke350/hypergrok-desk/pull/12)", text)
        self.assertIn("| Review PR approval | success |", text)

    def test_approval_outcome_is_reported_verbatim(self) -> None:
        text = "\n".join(
            ci_summary.weekly(
                week="2026-W50",
                entries="2",
                has_entries="true",
                outcome="success",
                approval_outcome="skipped",
            )
        )
        self.assertIn("| Review PR approval | skipped |", text)
        self.assertIn("Result: **PASS**", text)

    def test_missing_approval_outcome_is_not_reported(self) -> None:
        text = "\n".join(
            ci_summary.weekly(
                week="2026-W50", entries="2", has_entries="true", outcome="success"
            )
        )
        self.assertIn("| Review PR approval | not reported |", text)

    def test_failed_approval_fails_without_a_job_status(self) -> None:
        text = "\n".join(
            ci_summary.weekly(
                week="2026-W50",
                entries="2",
                has_entries="true",
                outcome="success",
                approval_outcome="failure",
            )
        )
        self.assertIn("Result: **FAIL** (`review PR approval failure`)", text)
        self.assertNotIn("Result: **PASS**", text)

    def test_no_entries_is_skipped_not_failed(self) -> None:
        text = "\n".join(
            ci_summary.weekly(
                week="2026-W50", entries="0", has_entries="false", outcome="success"
            )
        )
        self.assertIn("Result: **SKIPPED** (no journal entries)", text)
        self.assertNotIn("FAIL", text)

    def test_step_failure_fails_even_with_entries(self) -> None:
        text = "\n".join(
            ci_summary.weekly(
                week="2026-W50", entries="3", has_entries="true", outcome="failure"
            )
        )
        self.assertIn("Result: **FAIL** (`failure`)", text)

    def test_failed_follow_up_step_fails(self) -> None:
        text = "\n".join(
            ci_summary.weekly(
                week="2026-W50", has_entries="true", outcome="success", job_status="failure"
            )
        )
        self.assertIn("Result: **FAIL** (`failure`)", text)

    def test_missing_outputs_still_render(self) -> None:
        text = "\n".join(ci_summary.weekly())
        self.assertIn("Week: **unknown**", text)
        self.assertIn("Result: **FAIL** (`unknown`)", text)

    def test_week_is_pipe_escaped(self) -> None:
        text = "\n".join(ci_summary.weekly(week="2026|W50"))
        self.assertIn("Week: **2026\\|W50**", text)


class MainTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_writes_desk_summary_from_the_cli(self) -> None:
        payload = self.tmp / "desk-checks.json"
        payload.write_text(json.dumps({"ok": True, "results": []}), encoding="utf-8")
        summary = self.tmp / "summary.md"
        code, out, _err = call_main(
            [
                "desk",
                "--json",
                str(payload),
                "--outcome",
                "success",
                "--summary-file",
                str(summary),
            ]
        )
        self.assertEqual(code, 0)
        self.assertIn("wrote desk summary", out)
        self.assertIn("## desk checks", summary.read_text(encoding="utf-8"))

    def test_writes_preflight_summary_from_the_cli(self) -> None:
        log = self.tmp / "preflight.log"
        log.write_text("Ran 1 test in 0.001s\n\nOK\n", encoding="utf-8")
        summary = self.tmp / "summary.md"
        code, out, _err = call_main(
            [
                "preflight",
                "--log",
                str(log),
                "--outcome",
                "success",
                "--summary-file",
                str(summary),
            ]
        )
        self.assertEqual(code, 0)
        self.assertIn("wrote preflight summary", out)
        self.assertIn(
            "## gate, block and journal preflight", summary.read_text(encoding="utf-8")
        )

    def test_writes_weekly_summary_from_the_cli(self) -> None:
        summary = self.tmp / "summary.md"
        code, out, _err = call_main(
            [
                "weekly",
                "--week",
                "2026-W50",
                "--entries",
                "2",
                "--review",
                "trading-desk/reviews/2026-W50.md",
                "--has-entries",
                "true",
                "--approval-outcome",
                "success",
                "--outcome",
                "success",
                "--summary-file",
                str(summary),
            ]
        )
        self.assertEqual(code, 0)
        self.assertIn("wrote weekly summary", out)
        text = summary.read_text(encoding="utf-8")
        self.assertIn("## weekly review", text)
        self.assertIn("| Review PR approval | success |", text)

    def test_requires_a_summary_file(self) -> None:
        payload = self.tmp / "desk-checks.json"
        payload.write_text(json.dumps({"ok": True}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": ""}):
            with self.assertRaises(SystemExit) as raised:
                call_main(["desk", "--json", str(payload)])
        self.assertEqual(raised.exception.code, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
