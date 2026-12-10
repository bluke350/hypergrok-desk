#!/usr/bin/env python3
"""Write GitHub Actions job summaries for the desk checks.

The workflow passes the outcome of the check step so a failed step is still reported
as failed even when the JSON capture re-runs and happens to pass.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
from pathlib import Path
from typing import Iterable

DETAIL_LINES = 40
DETAIL_CHARS = 12000
CELL_CHARS = 300


def clip(text: str, lines: int = DETAIL_LINES, chars: int = DETAIL_CHARS) -> str:
    rows = text.strip().splitlines()
    clipped = "\n".join(rows[-lines:])
    if len(clipped) > chars:
        clipped = clipped[-chars:]
    return clipped


def cell(value: object) -> str:
    text = " ".join(str(value or "").split())
    if len(text) > CELL_CHARS:
        text = text[: CELL_CHARS - 1] + "…"
    return text.replace("|", "\\|")


def details(title: str, body: str) -> list[str]:
    body = clip(body)
    if not body:
        return []
    return [
        "<details>",
        f"<summary>{html.escape(title)}</summary>",
        "",
        "<pre>",
        html.escape(body),
        "</pre>",
        "</details>",
        "",
    ]


def write_summary(lines: Iterable[str], path: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def desk(path: Path, outcome: str) -> list[str]:
    lines = ["## desk checks", ""]
    outcome = outcome or "unknown"
    if not path.is_file():
        lines += [
            f"Result: **FAIL** (`{outcome}`)",
            "",
            "No `desk-checks.json` was produced. See the earlier job step for the failure.",
        ]
        return lines
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        lines += [
            f"Result: **FAIL** (`{outcome}`)",
            "",
            f"Cannot read `desk-checks.json`: `{exc}`",
        ]
        return lines

    results = payload.get("results") or []
    fatal = [row for row in results if row.get("status") == "FAIL" or row.get("fatal")]
    passed = outcome == "success" and bool(payload.get("ok")) and not fatal
    lines += [f"Result: **{'PASS' if passed else 'FAIL'}** (`{outcome}`)", ""]
    if outcome != "success" and payload.get("ok"):
        lines += [
            "The check step failed even though the captured JSON shows all checks passing; "
            "the failed step log is authoritative.",
            "",
        ]
    lines += [
        "| Check | Status | Detail |",
        "| --- | --- | --- |",
    ]
    for row in results:
        lines.append(
            f"| {cell(row.get('name'))} | {cell(row.get('status'))} | {cell(row.get('detail'))} |"
        )
    lines.append("")

    failures = [row for row in results if row.get("status") == "FAIL" or row.get("fatal")]
    if failures:
        lines += ["### Failures", ""]
        for row in failures:
            body = row.get("output") or row.get("detail") or ""
            lines += details(f"{row.get('name') or 'check'} output", body)
            reasons = row.get("reasons") or []
            if reasons:
                lines += [f"Blocking: {'; '.join(map(str, reasons))}", ""]

    gate = next((row for row in results if row.get("name") == "exchange gate"), None)
    if gate and gate.get("status") == "INFO":
        lines += [
            "The exchange gate is unverified; that is the expected research state, not a failure.",
            "",
        ]
    return lines


def preflight(path: Path, outcome: str) -> list[str]:
    lines = ["## gate, block and journal preflight", ""]
    outcome = outcome or "unknown"
    if not path.is_file():
        lines += [
            f"Result: **FAIL** (`{outcome}`)",
            "",
            "No test log was produced. See the earlier job step for the failure.",
        ]
        return lines
    text = path.read_text(encoding="utf-8", errors="replace")
    passed = outcome == "success"
    lines += [f"Result: **{'PASS' if passed else 'FAIL'}** (`{outcome}`)", ""]
    ran = re.findall(r"^Ran \d+ tests?.*$", text, flags=re.MULTILINE)
    verdicts = re.findall(r"^(?:OK|FAILED).*$", text, flags=re.MULTILINE)
    for line in ran + verdicts:
        lines.append(f"- {line}")
    if ran or verdicts:
        lines.append("")
    lines += details("test output", text)
    return lines


def weekly(
    week: str = "",
    entries: str = "",
    review: str = "",
    has_entries: str = "",
    pr_number: str = "",
    pr_url: str = "",
    outcome: str = "",
    job_status: str = "",
    approval_outcome: str = "",
) -> list[str]:
    lines = ["## weekly review", ""]
    lines += [f"Week: **{cell(week.strip() or 'unknown')}**", ""]
    outcome = outcome or "unknown"
    approval_outcome = approval_outcome.strip()
    approval_failed = approval_outcome in {"failure", "cancelled"}
    if (
        outcome != "success"
        or (job_status and job_status != "success")
        or approval_failed
    ):
        if outcome != "success":
            reason = outcome
        elif job_status and job_status != "success":
            reason = job_status
        else:
            reason = f"review PR approval {approval_outcome}"
        lines += [
            f"Result: **FAIL** (`{reason}`)",
            "",
            "Review generation or a follow-up step failed; see the earlier step log.",
        ]
        return lines
    if has_entries != "true":
        lines += [
            "Result: **SKIPPED** (no journal entries)",
            "",
            f"Journal entries: {cell(entries or '0')}",
        ]
        return lines
    lines += [
        f"Result: **PASS** (`{outcome}`)",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Journal entries | {cell(entries or '0')} |",
    ]
    if review:
        lines.append(f"| Review file | {cell(review)} |")
    if pr_number:
        target = f"[#{cell(pr_number)}]({pr_url})" if pr_url else f"#{cell(pr_number)}"
        lines.append(f"| Review PR | {target} |")
    lines.append(f"| Review PR approval | {cell(approval_outcome or 'not reported')} |")
    lines.append("")
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    modes = parser.add_subparsers(dest="mode", required=True)
    desk_parser = modes.add_parser("desk")
    desk_parser.add_argument("--json", default="desk-checks.json")
    desk_parser.add_argument("--outcome", default="")
    preflight_parser = modes.add_parser("preflight")
    preflight_parser.add_argument("--log", default="preflight.log")
    preflight_parser.add_argument("--outcome", default="")
    weekly_parser = modes.add_parser("weekly")
    weekly_parser.add_argument("--week", default="")
    weekly_parser.add_argument("--entries", default="")
    weekly_parser.add_argument("--review", default="")
    weekly_parser.add_argument("--has-entries", default="")
    weekly_parser.add_argument("--pr-number", default="")
    weekly_parser.add_argument("--pr-url", default="")
    weekly_parser.add_argument("--outcome", default="")
    weekly_parser.add_argument("--job-status", default="")
    weekly_parser.add_argument("--approval-outcome", default="")
    for sub in (desk_parser, preflight_parser, weekly_parser):
        sub.add_argument("--summary-file", default=os.environ.get("GITHUB_STEP_SUMMARY"))
    args = parser.parse_args(argv)
    if not args.summary_file:
        parser.error("GITHUB_STEP_SUMMARY is not set; pass --summary-file")
    if args.mode == "desk":
        lines = desk(Path(args.json), args.outcome)
    elif args.mode == "preflight":
        lines = preflight(Path(args.log), args.outcome)
    else:
        lines = weekly(
            week=args.week,
            entries=args.entries,
            review=args.review,
            has_entries=args.has_entries,
            pr_number=args.pr_number,
            pr_url=args.pr_url,
            outcome=args.outcome,
            job_status=args.job_status,
            approval_outcome=args.approval_outcome,
        )
    write_summary(lines, args.summary_file)
    print(f"wrote {args.mode} summary to {args.summary_file}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
