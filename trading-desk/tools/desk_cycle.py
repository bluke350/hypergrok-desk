#!/usr/bin/env python3
"""Run a local HyperGrok desk cycle as labelled role passes.

This is a local stand-in for the Trading Floor handoff order. It runs the
roles in sequence and stores one pass file per role under passes/. It never
calls /exchange, never reads keys, and never places orders.

Usage:
    python3 tools/desk_cycle.py --ask "Brief us on BTC" --runner ollama
    python3 tools/desk_cycle.py --coin BTC --runner none
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROLES = [
    "market-analyst",
    "research-analyst",
    "strategist",
    "risk-manager",
    "desk-lead",
]

ROLE_ASK = {
    "market-analyst": "Give a market brief for {topic}. Facts only, with source and UTC time.",
    "research-analyst": "Give research context and counter-evidence for {topic}. Use the market brief at {prev}.",
    "strategist": "Propose a paper-only plan for {topic} if evidence supports one. Use {prev}. No live order.",
    "risk-manager": "Check the plan for {topic} against desk risk limits. State PASS/FAIL and why. Use {prev}.",
    "desk-lead": "Summarize the desk decision for {topic}. Name the next owner. Use {prev}. Do not approve any live order.",
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ask", help="Topic/request for the cycle")
    parser.add_argument("--coin", help="Coin symbol; builds a default ask")
    parser.add_argument("--runner", choices=["none", "claude", "ollama"], default="none")
    parser.add_argument("--model", default=None)
    parser.add_argument("--checkout", default=None)
    parser.add_argument("--desk-root", default=None)
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    topic = (args.ask or "").strip()
    if not topic and args.coin:
        topic = f"{args.coin.strip().upper()} paper desk cycle"
    if not topic:
        parser.error("provide --ask or --coin")

    here = Path(__file__).resolve()
    desk_root = Path(args.desk_root).resolve() if args.desk_root else here.parents[1]
    checkout = Path(args.checkout).resolve() if args.checkout else desk_root.parent / "hypergrok"
    role_pass = here.with_name("role_pass.py")

    results = []
    prev_path = "(none)"
    for role in ROLES:
        ask = ROLE_ASK[role].format(topic=topic, prev=prev_path)
        cmd = [
            sys.executable,
            str(role_pass),
            "--role",
            role,
            "--ask",
            ask,
            "--checkout",
            str(checkout),
            "--desk-root",
            str(desk_root),
            "--runner",
            args.runner,
            "--timeout",
            str(args.timeout),
        ]
        if args.model:
            cmd.extend(["--model", args.model])
        proc = subprocess.run(cmd, capture_output=True, text=True)
        # role_pass prints path on success; keep a compact record
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        # try to pick the last line that looks like a path
        path = ""
        for line in reversed(out.splitlines()):
            line = line.strip()
            if line.endswith(".md") and "/" in line:
                # role_pass may print "pass saved: /path/file.md"
                if ": " in line:
                    candidate = line.rsplit(": ", 1)[-1].strip()
                    if candidate.endswith(".md") and "/" in candidate:
                        line = candidate
                path = line
                break
        record = {
            "role": role,
            "exit_code": proc.returncode,
            "pass_file": path or None,
            "stdout_tail": out.splitlines()[-1] if out else "",
            "stderr_tail": err.splitlines()[-1] if err else "",
        }
        results.append(record)
        if path:
            prev_path = path
        if proc.returncode != 0:
            break

    payload = {"topic": topic, "runner": args.runner, "results": results}
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        for r in results:
            status = "ok" if r["exit_code"] == 0 else f"exit {r['exit_code']}"
            print(f"{r['role']}: {status} {r['pass_file'] or ''}".rstrip())
        if results and results[-1]["exit_code"] != 0:
            print("cycle stopped on error", file=sys.stderr)
    return 0 if results and all(r["exit_code"] == 0 for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
