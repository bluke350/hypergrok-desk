#!/usr/bin/env python3
"""Assert the protected branch's required checks, strict merge policy and admin enforcement.

Every job in the desk-check and badge workflows is expected to be required on the
protected branch, and nothing else; the branch must also be strict (up to date before
merging) and enforce the rules for administrators. The default GITHUB_TOKEN cannot read
branch protection; run this with GH_TOKEN set to a fine-grained PAT that has
Administration: read for the repository.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_WORKFLOW = Path(".github/workflows/desk-checks.yml")
DEFAULT_BADGE_WORKFLOW = Path(".github/workflows/badge-check.yml")
DEFAULT_WORKFLOWS = (DEFAULT_WORKFLOW, DEFAULT_BADGE_WORKFLOW)
API = "https://api.github.com"
TIMEOUT = 20
SUMMARY_TITLE = "## branch protection contract"


def parse_job_names(text: str) -> list[str]:
    jobs: dict[str, str] = {}
    in_jobs = False
    current: str | None = None
    for raw in text.splitlines():
        line = raw.rstrip()
        if re.match(r"^jobs:\s*$", line):
            in_jobs = True
            continue
        if not in_jobs:
            continue
        if re.match(r"^\S", line):
            break
        match = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
        if match:
            current = match.group(1)
            jobs[current] = current
            continue
        match = re.match(r"^    name:\s*(.+?)\s*$", line)
        if match and current:
            value = match.group(1).strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            jobs[current] = value
    return list(jobs.values())


def api_get(url: str, token: str) -> dict:
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "hypergrok-desk-protection-check",
        },
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return json.load(response)


def required_contexts(payload: dict) -> set[str]:
    contexts = {str(value) for value in payload.get("contexts") or []}
    for check in payload.get("checks") or []:
        context = check.get("context")
        if context:
            contexts.add(str(context))
    return contexts


def protection_state(payload: dict) -> tuple[set[str], bool | None, bool | None]:
    """Return (required contexts, strict, enforce_admins) from a protection payload."""
    status = payload.get("required_status_checks")
    if not isinstance(status, dict):
        status = {}
    strict = status.get("strict")
    enforce_admins = payload.get("enforce_admins")
    if isinstance(enforce_admins, dict):
        enforce_admins = enforce_admins.get("enabled")
    return (
        required_contexts(status),
        strict if isinstance(strict, bool) else None,
        enforce_admins if isinstance(enforce_admins, bool) else None,
    )


def flag(value: bool | None) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    return "unknown"


def md_cell(value: object) -> str:
    return " ".join(str(value).split()).replace("|", "\\|")


def contract_summary(
    *,
    passed: bool,
    required: set[str],
    strict: bool | None,
    enforce_admins: bool | None,
    missing: list[str],
    extra: list[str],
) -> str:
    """Render the contract verdict as the markdown written to the job summary."""
    lines = [
        SUMMARY_TITLE,
        "",
        f"Result: **{'PASS' if passed else 'FAIL'}**",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Required checks | {len(required)} |",
        f"| strict | {flag(strict)} |",
        f"| enforce_admins | {flag(enforce_admins)} |",
    ]
    if missing:
        lines.append(
            f"| Required but not a workflow job | {md_cell(', '.join(missing))} |"
        )
    if extra:
        lines.append(
            f"| Workflow job but not required | {md_cell(', '.join(extra))} |"
        )
    lines.append("")
    return "\n".join(lines)


def failure_summary(reason: str) -> str:
    return f"{SUMMARY_TITLE}\n\nResult: **FAIL**\n\n{reason}\n"


def write_summary(markdown: str, path: str | None = None) -> None:
    """Append the verdict to the job summary; do nothing when there is no summary file."""
    destination = path or os.environ.get("GITHUB_STEP_SUMMARY")
    if not destination:
        return
    try:
        with open(destination, "a", encoding="utf-8") as handle:
            handle.write(markdown.rstrip() + "\n")
    except OSError as exc:
        print(f"warning: cannot write the job summary: {exc}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"))
    parser.add_argument("--branch", default="main")
    parser.add_argument(
        "--workflow",
        action="append",
        help=(
            "workflow file to read job names from; repeat for each. Defaults to "
            + " and ".join(str(path) for path in DEFAULT_WORKFLOWS)
        ),
    )
    parser.add_argument(
        "--summary",
        default=os.environ.get("GITHUB_STEP_SUMMARY"),
        help="append the contract verdict to this file (default: GITHUB_STEP_SUMMARY)",
    )
    args = parser.parse_args(argv)
    if not args.repo:
        parser.error("--repo or GITHUB_REPOSITORY is required")

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        reason = "GH_TOKEN is not set; the default GITHUB_TOKEN cannot read branch protection."
        print(f"FAIL: {reason}", file=sys.stderr)
        write_summary(failure_summary(reason), args.summary)
        return 2

    workflows = args.workflow or [str(path) for path in DEFAULT_WORKFLOWS]
    jobs: list[str] = []
    for value in workflows:
        workflow = Path(value)
        try:
            names = parse_job_names(workflow.read_text(encoding="utf-8"))
        except OSError as exc:
            reason = f"cannot read {workflow}: {exc}"
            print(f"FAIL: {reason}", file=sys.stderr)
            write_summary(failure_summary(reason), args.summary)
            return 2
        if not names:
            reason = f"no job names found in {workflow}"
            print(f"FAIL: {reason}", file=sys.stderr)
            write_summary(failure_summary(reason), args.summary)
            return 2
        jobs.extend(names)
    duplicates = sorted({name for name in jobs if jobs.count(name) > 1})
    if duplicates:
        reason = f"duplicate job names across workflows: {duplicates}"
        print(f"FAIL: {reason}", file=sys.stderr)
        write_summary(failure_summary(reason), args.summary)
        return 2

    url = f"{API}/repos/{args.repo}/branches/{args.branch}/protection"
    try:
        payload = api_get(url, token)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        print(f"FAIL: GitHub returned HTTP {exc.code} for {url}", file=sys.stderr)
        reason = f"GitHub returned HTTP {exc.code} for `{url}`."
        if exc.code == 403:
            hint = "The token needs Administration: read for this repository."
            print(hint, file=sys.stderr)
            reason += f" {hint}"
        elif exc.code == 404:
            hint = "The branch is not protected, or the token lacks Administration: read."
            print(hint, file=sys.stderr)
            reason += f" {hint}"
        print(detail, file=sys.stderr)
        write_summary(failure_summary(reason), args.summary)
        return 1
    except (OSError, urllib.error.URLError) as exc:
        reason = f"cannot read branch protection: {exc}"
        print(f"FAIL: {reason}", file=sys.stderr)
        write_summary(failure_summary(reason), args.summary)
        return 1

    required, strict, enforce_admins = protection_state(payload)
    actual = set(jobs)
    missing = sorted(required - actual)
    extra = sorted(actual - required)

    print("workflow job names:")
    for name in sorted(actual):
        print(f"  {name}")
    print("branch-protection required checks:")
    if required:
        for name in sorted(required):
            print(f"  {name}")
    else:
        print("  (none)")
    print(f"strict: {strict}")
    print(f"enforce_admins: {enforce_admins}")

    failed = False
    if missing or extra:
        failed = True
        print("FAIL: required checks and workflow job names differ", file=sys.stderr)
        if missing:
            print(f"  required but not a workflow job: {', '.join(missing)}", file=sys.stderr)
        if extra:
            print(f"  workflow job but not required: {', '.join(extra)}", file=sys.stderr)
    if strict is not True:
        failed = True
        print(
            "FAIL: required status checks are not strict; a stale branch can merge",
            file=sys.stderr,
        )
    if enforce_admins is not True:
        failed = True
        print(
            "FAIL: enforce_admins is off; administrators can bypass the required checks",
            file=sys.stderr,
        )
    write_summary(
        contract_summary(
            passed=not failed,
            required=required,
            strict=strict,
            enforce_admins=enforce_admins,
            missing=missing,
            extra=extra,
        ),
        args.summary,
    )
    if failed:
        print("::error::branch protection does not match the required contract", file=sys.stderr)
        return 1

    print(
        f"PASS: {len(required)} required check(s) match the workflow job names; "
        "strict and enforce_admins are on"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
