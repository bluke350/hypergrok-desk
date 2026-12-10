#!/usr/bin/env python3
"""Run every desk self-check in one command, CI style.

Checks, in order:

  1. release pin    - checkout HEAD equals refs/tags/v1.10.2, agents/ unmodified
  2. preflight      - tools/test_preflight.py (10 gate and block cases)
  3. verifier       - tools/verify_native.py --selftest (perfect, drift, profile, pointer)
  4. desk doctor    - the release's own structural and connectivity check
  5. paper tests    - offline fills, PnL, stops, limits and persistence
  6. gate           - reported, not fatal: `unverified` is the expected research state,
                      while key material (`incident`) fails the run

Exit 0 only when every fatal check passes. `--json` prints machine-readable results.
The gate check never provisions anything and no check reads a key or sends an order.

  python3 tools/check_all.py
  python3 tools/check_all.py --json
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gate_check  # noqa: E402

TOOLS = Path(__file__).resolve().parent
DESK = TOOLS.parent
CHECKOUT = DESK.parent / "hypergrok"
TAG = "v1.10.2"
PINNED_COMMIT = "e9f32dd8ea58749780257cb688b5765762ff61e7"
TAIL_LINES = 12


def run(args: list[str], timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, cwd=str(DESK))


def tail(text: str, lines: int = TAIL_LINES) -> str:
    rows = [row for row in (text or "").strip().splitlines() if row.strip()]
    return "\n".join(rows[-lines:])


def check_release() -> dict:
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(CHECKOUT), capture_output=True, text=True
    )
    tag = subprocess.run(
        ["git", "rev-parse", f"refs/tags/{TAG}^{{commit}}"],
        cwd=str(CHECKOUT),
        capture_output=True,
        text=True,
    )
    diff = subprocess.run(
        ["git", "diff", "--quiet", f"refs/tags/{TAG}", "--", "agents/"],
        cwd=str(CHECKOUT),
        capture_output=True,
        text=True,
    )
    head_sha = head.stdout.strip()
    tag_sha = tag.stdout.strip()
    problems = []
    if head.returncode != 0:
        problems.append("not a git checkout")
    elif head_sha != PINNED_COMMIT:
        problems.append(f"HEAD {head_sha} != {PINNED_COMMIT}")
    if tag.returncode != 0:
        problems.append(f"tag {TAG} unavailable")
    elif tag_sha != head_sha:
        problems.append(f"HEAD != tag commit {tag_sha}")
    if diff.returncode != 0:
        problems.append("agents/ differs from the tag")
    return {
        "name": "release pin",
        "status": "PASS" if not problems else "FAIL",
        "detail": f"{TAG} @ {head_sha[:12]}" if not problems else "; ".join(problems),
    }


def check_subprocess(name: str, args: list[str], expect_zero: bool = True) -> dict:
    try:
        completed = run(args)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"name": name, "status": "FAIL", "detail": str(exc)}
    ok = (completed.returncode == 0) == expect_zero
    detail = tail(completed.stdout) if ok else tail(completed.stdout + "\n" + completed.stderr)
    last = detail.splitlines()[-1] if detail else f"exit {completed.returncode}"
    return {
        "name": name,
        "status": "PASS" if ok else "FAIL",
        "detail": last,
        "output": detail if not ok else None,
        "exit": completed.returncode,
    }


def check_gate() -> dict:
    code, report = gate_check.check(DESK, CHECKOUT)
    if code == 0:
        status = "PASS"
    elif code == 2:
        status = "FAIL"
    else:
        status = "INFO"
    return {
        "name": "exchange gate",
        "status": status,
        "detail": report["verdict"],
        "fatal": code == 2,
        "reasons": report["reasons"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if not (CHECKOUT / ".git").exists():
        print(f"FAIL: no checkout at {CHECKOUT}", file=sys.stderr)
        return 2

    results = [
        check_release(),
        check_subprocess(
            "preflight suite", [sys.executable, str(TOOLS / "test_preflight.py")]
        ),
        check_subprocess(
            "verify_native selftest",
            [sys.executable, str(TOOLS / "verify_native.py"), "--selftest"],
        ),
        check_subprocess(
            "desk doctor",
            [
                sys.executable,
                str(CHECKOUT / "scripts" / "desk_doctor.py"),
                "--desk-root",
                str(DESK),
            ],
        ),
        check_subprocess(
            "paper desk tests",
            [
                sys.executable,
                "-m",
                "unittest",
                "discover",
                "-s",
                str(TOOLS.parent / "tests"),
                "-p",
                "test_*.py",
            ],
        ),
    ]
    gate = check_gate()
    results.append(gate)

    fatal_failures = [
        row for row in results if row["status"] == "FAIL" or row.get("fatal")
    ]

    if args.json:
        print(json.dumps({"results": results, "ok": not fatal_failures}, indent=2))
    else:
        print("HYPERGROK DESK CHECKS")
        print("READ ONLY · no key access · no order created")
        print()
        for row in results:
            print(f"{row['status']:<5} {row['name']:<22} {row['detail']}")
            if row.get("output"):
                for line in row["output"].splitlines():
                    print(f"      {line}")
            if row["status"] == "INFO" and row.get("reasons"):
                print(f"      blocking: {'; '.join(row['reasons'])}")
        counts = {
            status: sum(1 for row in results if row["status"] == status)
            for status in ("PASS", "INFO", "FAIL")
        }
        print()
        print(
            f"{len(results)} checks: {counts['PASS']} passed, {counts['INFO']} informational, "
            f"{counts['FAIL']} failed"
        )
        if fatal_failures:
            print("result: FAIL")
            for row in fatal_failures:
                print(f"  fix: {row['name']} - {row['detail']}")
        else:
            print("result: PASS")
            if gate["status"] == "INFO":
                print(
                    "note: gate unverified keeps Execution Trader passes blocked and no key "
                    "provisioned; that is the expected research state, not a build failure."
                )

    return 1 if fatal_failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
