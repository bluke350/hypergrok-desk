#!/usr/bin/env python3
"""Compare classic branch-protection required checks with the gating workflow job names.

Every job in the desk-check and badge workflows is expected to be required on the
protected branch, and nothing else. The default GITHUB_TOKEN cannot read branch
protection; run this with GH_TOKEN set to a fine-grained PAT that has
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
API = "https://api.github.com"
TIMEOUT = 20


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"))
    parser.add_argument("--branch", default="main")
    parser.add_argument(
        "--workflow",
        action="append",
        help=(
            "workflow file to read job names from; repeat for each. Defaults to "
            f"{DEFAULT_WORKFLOW} and {DEFAULT_BADGE_WORKFLOW}"
        ),
    )
    args = parser.parse_args(argv)
    if not args.repo:
        parser.error("--repo or GITHUB_REPOSITORY is required")

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        print(
            "FAIL: GH_TOKEN is not set. The default GITHUB_TOKEN cannot read branch protection.",
            file=sys.stderr,
        )
        return 2

    workflows = args.workflow or [str(DEFAULT_WORKFLOW), str(DEFAULT_BADGE_WORKFLOW)]
    jobs: list[str] = []
    for value in workflows:
        workflow = Path(value)
        try:
            names = parse_job_names(workflow.read_text(encoding="utf-8"))
        except OSError as exc:
            print(f"FAIL: cannot read {workflow}: {exc}", file=sys.stderr)
            return 2
        if not names:
            print(f"FAIL: no job names found in {workflow}", file=sys.stderr)
            return 2
        jobs.extend(names)
    duplicates = sorted({name for name in jobs if jobs.count(name) > 1})
    if duplicates:
        print(f"FAIL: duplicate job names across workflows: {duplicates}", file=sys.stderr)
        return 2

    url = f"{API}/repos/{args.repo}/branches/{args.branch}/protection/required_status_checks"
    try:
        payload = api_get(url, token)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        print(f"FAIL: GitHub returned HTTP {exc.code} for {url}", file=sys.stderr)
        if exc.code == 403:
            print("The token needs Administration: read for this repository.", file=sys.stderr)
        elif exc.code == 404:
            print(
                "The branch is not protected, or the token lacks Administration: read.",
                file=sys.stderr,
            )
        print(detail, file=sys.stderr)
        return 1
    except (OSError, urllib.error.URLError) as exc:
        print(f"FAIL: cannot read branch protection: {exc}", file=sys.stderr)
        return 1

    required = required_contexts(payload)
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

    if missing or extra:
        print("FAIL: required checks and workflow job names differ", file=sys.stderr)
        if missing:
            print(f"  required but not a workflow job: {', '.join(missing)}", file=sys.stderr)
        if extra:
            print(f"  workflow job but not required: {', '.join(extra)}", file=sys.stderr)
        print("::error::branch protection does not match desk-checks job names", file=sys.stderr)
        return 1

    print(f"PASS: {len(required)} required check(s) match the workflow job names")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
