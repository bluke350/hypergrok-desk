#!/usr/bin/env python3
"""Tests for the live branch-protection required-check assertion.

The assertion is the only thing that notices when a workflow job is renamed but branch
protection still requires the old context (or vice versa). These tests drive `main`
against fake API payloads so every exit code is pinned without a token or a network call.

  python3 tools/test_required_checks.py -v

Standard library only. No network, no key, no order.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import assert_required_checks  # noqa: E402

WORKFLOW = """\
name: desk checks
\"on\":
  push:
    branches: [main]
permissions:
  contents: read
jobs:
  desk:
    name: pinned release + desk checks
    runs-on: ubuntu-latest
    steps:
      - run: "true"
  preflight:
    name: "gate, block and journal preflight"
    runs-on: ubuntu-latest
"""

CONTEXTS = ["pinned release + desk checks", "gate, block and journal preflight"]


def protection(
    contexts: list[str] | None = None,
    strict: bool = True,
    enforce_admins: bool = True,
    checks: list[dict] | None = None,
) -> dict:
    return {
        "required_status_checks": {
            "strict": strict,
            "contexts": CONTEXTS if contexts is None else contexts,
            "checks": checks or [],
        },
        "enforce_admins": {"enabled": enforce_admins},
    }


MATCHING = protection()


class ParseJobNamesTests(unittest.TestCase):
    def test_reads_name_overrides(self) -> None:
        self.assertEqual(
            assert_required_checks.parse_job_names(WORKFLOW),
            ["pinned release + desk checks", "gate, block and journal preflight"],
        )

    def test_falls_back_to_the_job_id(self) -> None:
        text = "jobs:\n  desk:\n    runs-on: ubuntu-latest\n"
        self.assertEqual(assert_required_checks.parse_job_names(text), ["desk"])

    def test_keeps_unquoted_embedded_colons(self) -> None:
        text = "jobs:\n  desk:\n    name: gate, block and journal: preflight\n"
        self.assertEqual(
            assert_required_checks.parse_job_names(text),
            ["gate, block and journal: preflight"],
        )

    def test_strips_single_quotes(self) -> None:
        text = "jobs:\n  desk:\n    name: 'desk checks'\n"
        self.assertEqual(assert_required_checks.parse_job_names(text), ["desk checks"])

    def test_stops_at_the_end_of_the_jobs_block(self) -> None:
        text = (
            "jobs:\n  desk:\n    name: desk checks\n"
            "permissions:\n  contents: read\n"
            "  preflight:\n    name: not a job\n"
        )
        self.assertEqual(assert_required_checks.parse_job_names(text), ["desk checks"])

    def test_ignores_job_like_keys_before_jobs(self) -> None:
        text = "concurrency:\n  group: desk\njobs:\n  desk:\n    name: desk checks\n"
        self.assertEqual(assert_required_checks.parse_job_names(text), ["desk checks"])

    def test_ignores_name_keys_for_steps(self) -> None:
        text = (
            "jobs:\n  desk:\n    steps:\n      - name: step one\n"
            "      - name: step two\n"
        )
        self.assertEqual(assert_required_checks.parse_job_names(text), ["desk"])

    def test_empty_when_there_is_no_jobs_block(self) -> None:
        self.assertEqual(assert_required_checks.parse_job_names("name: x\n"), [])


class RequiredContextsTests(unittest.TestCase):
    def test_empty_payload(self) -> None:
        self.assertEqual(assert_required_checks.required_contexts({}), set())

    def test_combines_legacy_contexts_and_checks(self) -> None:
        payload = {
            "contexts": ["desk checks"],
            "checks": [{"context": "preflight", "app_id": 15368}],
        }
        self.assertEqual(
            assert_required_checks.required_contexts(payload), {"desk checks", "preflight"}
        )

    def test_skips_checks_without_a_context(self) -> None:
        self.assertEqual(
            assert_required_checks.required_contexts({"checks": [{"app_id": 1}]}), set()
        )


class ProtectionStateTests(unittest.TestCase):
    def test_reads_nested_contexts_and_boolean_flags(self) -> None:
        contexts, strict, admins = assert_required_checks.protection_state(MATCHING)
        self.assertEqual(contexts, set(CONTEXTS))
        self.assertIs(strict, True)
        self.assertIs(admins, True)

    def test_missing_payload_fields_are_unknown(self) -> None:
        contexts, strict, admins = assert_required_checks.protection_state({})
        self.assertEqual(contexts, set())
        self.assertIsNone(strict)
        self.assertIsNone(admins)

    def test_non_boolean_flags_are_unknown(self) -> None:
        payload = {
            "required_status_checks": {"strict": "true"},
            "enforce_admins": {"enabled": 1},
        }
        _contexts, strict, admins = assert_required_checks.protection_state(payload)
        self.assertIsNone(strict)
        self.assertIsNone(admins)

    def test_legacy_top_level_contexts_are_not_trusted(self) -> None:
        contexts, strict, admins = assert_required_checks.protection_state(
            {"contexts": ["desk checks"], "checks": []}
        )
        self.assertEqual(contexts, set())
        self.assertIsNone(strict)
        self.assertIsNone(admins)


class SummaryTests(unittest.TestCase):
    def test_pass_summary_records_the_contract(self) -> None:
        text = assert_required_checks.contract_summary(
            passed=True,
            required=set(CONTEXTS),
            strict=True,
            enforce_admins=True,
            missing=[],
            extra=[],
        )
        self.assertIn("## branch protection contract", text)
        self.assertIn("Result: **PASS**", text)
        self.assertIn("| Required checks | 2 |", text)
        self.assertIn("| strict | true |", text)
        self.assertIn("| enforce_admins | true |", text)

    def test_fail_summary_reports_unknown_flags_and_mismatches(self) -> None:
        text = assert_required_checks.contract_summary(
            passed=False,
            required={"old name"},
            strict=False,
            enforce_admins=None,
            missing=["old name"],
            extra=["desk checks"],
        )
        self.assertIn("Result: **FAIL**", text)
        self.assertIn("| strict | false |", text)
        self.assertIn("| enforce_admins | unknown |", text)
        self.assertIn("Required but not a workflow job | old name", text)
        self.assertIn("Workflow job but not required | desk checks", text)

    def test_write_summary_appends_when_a_path_is_given(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summary.md"
            path.write_text("first\n", encoding="utf-8")
            assert_required_checks.write_summary("second", str(path))
            assert_required_checks.write_summary("third", str(path))
            self.assertEqual(
                path.read_text(encoding="utf-8"), "first\nsecond\nthird\n"
            )

    def test_write_summary_defaults_to_the_github_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summary.md"
            with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(path)}):
                assert_required_checks.write_summary("from env")
            self.assertIn("from env", path.read_text(encoding="utf-8"))

    def test_write_summary_does_nothing_without_a_path(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            assert_required_checks.write_summary("ignored")


class ApiGetTests(unittest.TestCase):
    def test_sends_bearer_token_and_api_version(self) -> None:
        response = io.BytesIO(b'{"contexts": ["desk checks"]}')
        with mock.patch.object(
            assert_required_checks.urllib.request, "urlopen", return_value=response
        ) as urlopen:
            payload = assert_required_checks.api_get("https://api.github.test/x", "tok")
        request = urlopen.call_args.args[0]
        self.assertEqual(payload, {"contexts": ["desk checks"]})
        self.assertEqual(request.get_header("Authorization"), "Bearer tok")
        self.assertEqual(request.get_header("Accept"), "application/vnd.github+json")
        self.assertEqual(request.get_header("X-github-api-version"), "2022-11-28")
        self.assertEqual(urlopen.call_args.kwargs["timeout"], assert_required_checks.TIMEOUT)


def http_error(code: int, body: str = '{"message": "nope"}') -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        "https://api.github.test/x", code, "error", {}, io.BytesIO(body.encode())
    )


class MainTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workflow = Path(self._tmp.name) / "desk-checks.yml"
        self.workflow.write_text(WORKFLOW, encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_main(
        self,
        payload: object = MATCHING,
        workflows: list[Path] | None = None,
        extra: list[str] | None = None,
        api_error: Exception | None = None,
    ) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        argv = ["--repo", "bluke350/hypergrok-desk", "--branch", "main"]
        for workflow in workflows or [self.workflow]:
            argv += ["--workflow", str(workflow)]
        argv += extra or []
        env = {"GH_TOKEN": "test-token", "GITHUB_STEP_SUMMARY": ""}
        patcher = (
            mock.patch.object(assert_required_checks, "api_get", side_effect=api_error)
            if api_error
            else mock.patch.object(
                assert_required_checks, "api_get", return_value=payload
            )
        )
        with mock.patch.dict(os.environ, env, clear=False), patcher:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = assert_required_checks.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_matching_contexts_pass(self) -> None:
        code, out, err = self.run_main()
        self.assertEqual(code, 0, err)
        self.assertIn("PASS: 2 required check(s) match", out)
        self.assertIn("pinned release + desk checks", out)
        self.assertIn("gate, block and journal preflight", out)

    def test_non_strict_branch_fails(self) -> None:
        code, out, err = self.run_main(protection(strict=False))
        self.assertEqual(code, 1)
        self.assertIn("required status checks are not strict", err)
        self.assertIn("strict: False", out)

    def test_enforce_admins_off_fails(self) -> None:
        code, out, err = self.run_main(protection(enforce_admins=False))
        self.assertEqual(code, 1)
        self.assertIn("enforce_admins is off", err)
        self.assertIn("enforce_admins: False", out)

    def test_missing_enforce_admins_fails(self) -> None:
        payload = protection()
        payload.pop("enforce_admins")
        code, _out, err = self.run_main(payload)
        self.assertEqual(code, 1)
        self.assertIn("enforce_admins is off", err)

    def test_missing_required_check_fails(self) -> None:
        payload = protection(["pinned release + desk checks", "old name"])
        code, out, err = self.run_main(payload)
        self.assertEqual(code, 1)
        self.assertIn("required but not a workflow job: old name", err)
        self.assertIn("::error::", err)
        self.assertIn("branch-protection required checks", out)

    def test_extra_workflow_job_fails(self) -> None:
        payload = protection(["pinned release + desk checks"])
        code, _out, err = self.run_main(payload)
        self.assertEqual(code, 1)
        self.assertIn(
            "workflow job but not required: gate, block and journal preflight", err
        )

    def test_check_entries_are_compared_too(self) -> None:
        payload = protection([], checks=[{"context": "desk checks"}])
        code, _out, err = self.run_main(payload)
        self.assertEqual(code, 1)
        self.assertIn("required but not a workflow job: desk checks", err)

    def test_no_protection_at_all_fails(self) -> None:
        code, out, _err = self.run_main({})
        self.assertEqual(code, 1)
        self.assertIn("(none)", out)

    def test_missing_token_returns_two_without_calling_the_api(self) -> None:
        with mock.patch.dict(
            os.environ, {"PATH": os.environ.get("PATH", "")}, clear=True
        ):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = assert_required_checks.main(
                    ["--repo", "bluke350/hypergrok-desk", "--workflow", str(self.workflow)]
                )
        self.assertEqual(code, 2)
        self.assertIn("GH_TOKEN is not set", err.getvalue())

    def test_missing_workflow_returns_two(self) -> None:
        with mock.patch.dict(os.environ, {"GH_TOKEN": "test-token"}, clear=False):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = assert_required_checks.main(
                    [
                        "--repo",
                        "bluke350/hypergrok-desk",
                        "--workflow",
                        str(self.workflow.parent / "absent.yml"),
                    ]
                )
        self.assertEqual(code, 2)
        self.assertIn("cannot read", err.getvalue())

    def test_workflow_without_jobs_returns_two(self) -> None:
        empty = self.workflow.parent / "empty.yml"
        empty.write_text("name: x\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"GH_TOKEN": "test-token"}, clear=False):
            with contextlib.redirect_stderr(io.StringIO()):
                code = assert_required_checks.main(
                    ["--repo", "bluke350/hypergrok-desk", "--workflow", str(empty)]
                )
        self.assertEqual(code, 2)

    def test_duplicate_job_names_return_two(self) -> None:
        duplicate = self.workflow.parent / "duplicate.yml"
        duplicate.write_text(
            "jobs:\n  desk:\n    name: desk checks\n  preflight:\n    name: desk checks\n",
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"GH_TOKEN": "test-token"}, clear=False):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = assert_required_checks.main(
                    ["--repo", "bluke350/hypergrok-desk", "--workflow", str(duplicate)]
                )
        self.assertEqual(code, 2)
        self.assertIn("duplicate job names", err.getvalue())

    def test_forbidden_explains_the_administration_permission(self) -> None:
        with mock.patch.dict(os.environ, {"GH_TOKEN": "test-token"}, clear=False):
            err = io.StringIO()
            with mock.patch.object(
                assert_required_checks, "api_get", side_effect=http_error(403)
            ), contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                code = assert_required_checks.main(
                    ["--repo", "bluke350/hypergrok-desk", "--workflow", str(self.workflow)]
                )
        self.assertEqual(code, 1)
        self.assertIn("HTTP 403", err.getvalue())
        self.assertIn("Administration: read", err.getvalue())

    def test_not_found_mentions_protection_or_permission(self) -> None:
        with mock.patch.dict(os.environ, {"GH_TOKEN": "test-token"}, clear=False):
            err = io.StringIO()
            with mock.patch.object(
                assert_required_checks, "api_get", side_effect=http_error(404)
            ), contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                code = assert_required_checks.main(
                    ["--repo", "bluke350/hypergrok-desk", "--workflow", str(self.workflow)]
                )
        self.assertEqual(code, 1)
        self.assertIn("not protected", err.getvalue())

    def test_network_error_returns_one(self) -> None:
        with mock.patch.dict(os.environ, {"GH_TOKEN": "test-token"}, clear=False):
            err = io.StringIO()
            with mock.patch.object(
                assert_required_checks,
                "api_get",
                side_effect=urllib.error.URLError("offline"),
            ), contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                code = assert_required_checks.main(
                    ["--repo", "bluke350/hypergrok-desk", "--workflow", str(self.workflow)]
                )
        self.assertEqual(code, 1)
        self.assertIn("cannot read branch protection", err.getvalue())

    def test_missing_repo_is_a_usage_error(self) -> None:
        with mock.patch.dict(
            os.environ, {"PATH": os.environ.get("PATH", "")}, clear=True
        ):
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    assert_required_checks.main(["--workflow", str(self.workflow)])
        self.assertEqual(raised.exception.code, 2)

    def test_github_repository_env_supplies_the_repo(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        payload = MATCHING
        with mock.patch.dict(
            os.environ, {"GH_TOKEN": "test-token", "GITHUB_REPOSITORY": "bluke350/x"}, clear=False
        ), mock.patch.object(
            assert_required_checks, "api_get", return_value=payload
        ) as api_get, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = assert_required_checks.main(["--workflow", str(self.workflow)])
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("/repos/bluke350/x/branches/main/protection", api_get.call_args.args[0])

    def test_default_workflows_cover_the_desk_and_badge_jobs(self) -> None:
        self.assertEqual(
            assert_required_checks.DEFAULT_WORKFLOW,
            Path(".github/workflows/desk-checks.yml"),
        )
        self.assertEqual(
            assert_required_checks.DEFAULT_BADGE_WORKFLOW,
            Path(".github/workflows/badge-check.yml"),
        )

    def test_multiple_workflows_are_compared_as_one_set(self) -> None:
        badge = self.workflow.parent / "badge-check.yml"
        badge.write_text(
            "jobs:\n  badge-urls:\n    name: README badge URLs\n", encoding="utf-8"
        )
        payload = protection(CONTEXTS + ["README badge URLs"])
        code, out, err = self.run_main(payload, workflows=[self.workflow, badge])
        self.assertEqual(code, 0, err)
        self.assertIn("PASS: 3 required check(s) match", out)

    def test_a_second_workflow_without_jobs_returns_two(self) -> None:
        empty = self.workflow.parent / "empty.yml"
        empty.write_text("name: x\n", encoding="utf-8")
        code, _out, err = self.run_main(workflows=[self.workflow, empty])
        self.assertEqual(code, 2)
        self.assertIn(f"no job names found in {empty}", err)

    def test_duplicate_names_across_workflows_return_two(self) -> None:
        badge = self.workflow.parent / "badge-check.yml"
        badge.write_text(
            "jobs:\n  badge-urls:\n    name: pinned release + desk checks\n",
            encoding="utf-8",
        )
        code, _out, err = self.run_main(workflows=[self.workflow, badge])
        self.assertEqual(code, 2)
        self.assertIn("duplicate job names", err)


REPO_ROOT = Path(__file__).resolve().parents[2]


class RequiredWorkflowTriggerTests(unittest.TestCase):
    """Every workflow whose jobs are required checks must run on every pull request.

    A `pull_request` filter leaves unrelated PRs waiting forever for a required context
    GitHub never reports, because the check is not triggered.
    """

    def test_the_default_workflow_list_is_the_required_set(self) -> None:
        self.assertEqual(
            assert_required_checks.DEFAULT_WORKFLOWS,
            (
                Path(".github/workflows/desk-checks.yml"),
                Path(".github/workflows/badge-check.yml"),
            ),
        )

    def test_every_required_workflow_runs_on_every_pull_request(self) -> None:
        for relative in assert_required_checks.DEFAULT_WORKFLOWS:
            workflow = REPO_ROOT / relative
            with self.subTest(workflow=str(relative)):
                keys = pull_request_keys(workflow.read_text(encoding="utf-8"))
                self.assertIsNotNone(
                    keys, f"{relative} must run on every pull request"
                )
                self.assertEqual(
                    keys,
                    [],
                    f"{relative} filters pull_request runs with {keys}; a required "
                    "check must report on every PR",
                )


def pull_request_keys(text: str) -> list[str] | None:
    """Return the keys under on.pull_request, or None when PR runs are not configured."""
    in_on = False
    in_pr = False
    keys: list[str] = []
    for raw in text.splitlines():
        line = raw.rstrip()
        if re.match(r"^[\"']?on[\"']?:\s*$", line):
            in_on = True
            continue
        if not in_on:
            continue
        if re.match(r"^\S", line):
            break
        if re.match(r"^  pull_request:\s*$", line):
            in_pr = True
            continue
        if in_pr:
            match = re.match(r"^    ([A-Za-z0-9_-]+):", line)
            if match:
                keys.append(match.group(1))
            elif re.match(r"^  \S", line):
                break
    return keys if in_pr else None


class PullRequestTriggerParserTests(unittest.TestCase):
    def test_parser_flags_a_pull_request_path_filter(self) -> None:
        text = (
            "on:\n  push:\n    paths: [README.md]\n"
            "  pull_request:\n    paths:\n      - README.md\n"
        )
        self.assertEqual(pull_request_keys(text), ["paths"])

    def test_parser_returns_none_without_pull_request(self) -> None:
        self.assertIsNone(pull_request_keys("on:\n  push:\n    branches: [main]\n"))

    def test_parser_reads_other_pull_request_keys(self) -> None:
        text = "on:\n  pull_request:\n    types: [opened]\n  schedule:\n"
        self.assertEqual(pull_request_keys(text), ["types"])

    def test_parser_handles_a_quoted_on_key(self) -> None:
        self.assertEqual(pull_request_keys('"on":\n  pull_request:\n'), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
