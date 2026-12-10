#!/usr/bin/env python3
"""Check whether the desk may provision an API wallet key.

The rule this enforces: no key until the runtime's own approval control is shown to
cover exchange writes (SDK calls, scripts and direct HTTP to /exchange). A chat
approval, a Bot message or a command-matching hook is not that control.

This script cannot inspect Grok Bot's settings, so it never invents a verdict. It
reads a recorded gate (`approval-gate.md`), checks for key material on disk and in
the environment, reports the Claude Code backstop hook separately, and returns:

  0  verified   - a recorded gate covers SDK, script and HTTP, and no key is present
  1  unverified - stay research-only; do not provision a key
  2  incident   - key material found on disk or in the environment

Record a gate only after you have read the runtime's settings or run a non-sending
approval preview. `--confirm-verified` is your assertion; without it the record is
stored as `declared` and still keeps the desk research-only.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
from pathlib import Path

TAG = "v1.10.2"
PINNED_COMMIT = "e9f32dd8ea58749780257cb688b5765762ff61e7"
GATE_FILE = "approval-gate.md"
REQUIRED_COVERS = ("sdk", "script", "http")
KEY_RE = re.compile(r"\b0x[0-9a-fA-F]{64}\b")
KEY_ENV_VARS = (
    "HYPERLIQUID_PRIVATE_KEY",
    "HYPERLIQUID_API_KEY",
    "HYPERLIQUID_SECRET_KEY",
    "PRIVATE_KEY",
)
SKIP_DIRS = {"dist", "__pycache__", ".git"}


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def git(checkout: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(checkout), capture_output=True, text=True)


def parse_gate(path: Path) -> dict:
    if not path.is_file():
        return {"present": False}
    text = path.read_text(encoding="utf-8")
    gate: dict = {"present": True, "raw": text}
    for field in ("status", "runtime", "control", "covers", "evidence", "recorded"):
        match = re.search(rf"^- {field}:\s*(.+)$", text, re.MULTILINE)
        if match:
            gate[field] = match.group(1).strip().strip('"')
    gate["covers_set"] = {
        part.strip().lower()
        for part in str(gate.get("covers", "")).split(",")
        if part.strip() and part.strip().lower() not in ("none",)
    }
    return gate


def scan_for_keys(root: Path) -> list[str]:
    hits: list[str] = []
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in {".md", ".json", ".txt", ".env", ".py", ".yaml", ".yml"}:
            continue
        if any(part in SKIP_DIRS for part in path.parts) or path.name.startswith(".env"):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if KEY_RE.search(text):
            hits.append(str(path.relative_to(root)))
    return hits


def check(desk_root: Path, checkout: Path) -> tuple[int, dict]:
    gate = parse_gate(desk_root / GATE_FILE)
    covers = gate.get("covers_set", set())
    status = str(gate.get("status", "unverified")).lower()

    key_files = scan_for_keys(desk_root)
    key_env = [name for name in KEY_ENV_VARS if os.environ.get(name)]

    hook = checkout / "hooks" / "exchange-write-gate.json"
    hook_present = hook.is_file()
    head = git(checkout, "rev-parse", "HEAD").stdout.strip()
    pin_ok = head == PINNED_COMMIT

    reasons: list[str] = []
    if not gate.get("present"):
        reasons.append(f"no {GATE_FILE} recorded")
    if status != "verified":
        reasons.append(f"gate status is {status!r}, not 'verified'")
    missing = [c for c in REQUIRED_COVERS if c not in covers]
    if missing:
        reasons.append("coverage missing: " + ", ".join(missing))
    if str(gate.get("runtime", "none")).lower() in ("none", "", "unset"):
        reasons.append("no runtime named")
    if key_env:
        reasons.append("key material in environment: " + ", ".join(key_env))
    if key_files:
        reasons.append("key-like 32-byte hex in desk files: " + ", ".join(key_files))
    if not pin_ok:
        reasons.append(f"checkout HEAD {head} is not the pinned commit")

    if key_env or key_files:
        code = 2
    elif reasons:
        code = 1
    else:
        code = 0

    return code, {
        "verdict": {0: "verified", 1: "unverified", 2: "incident"}[code],
        "may_provision_key": code == 0,
        "reasons": reasons,
        "gate": {
            "present": gate.get("present", False),
            "status": status,
            "runtime": gate.get("runtime", "none"),
            "control": gate.get("control", "none"),
            "covers": sorted(covers),
            "recorded": gate.get("recorded"),
        },
        "key_material": {"files": key_files, "env_vars": key_env},
        "backstop": {
            "claude_code_hook_present": hook_present,
            "note": "a confirmation backstop, not native coverage; it does not bind a send to a ticket",
        },
        "release": {"head": head, "pinned": PINNED_COMMIT, "pin_ok": pin_ok},
    }


def record(desk_root: Path, args) -> int:
    covers = {part.strip().lower() for part in args.covers.split(",") if part.strip()}
    missing = [c for c in REQUIRED_COVERS if c not in covers]
    if missing:
        print(f"refused: coverage must include {', '.join(missing)}", file=sys.stderr)
        return 1
    if args.runtime in ("none", ""):
        print("refused: name the runtime whose control you read", file=sys.stderr)
        return 1
    if not args.evidence.strip():
        print("refused: give the evidence you actually looked at", file=sys.stderr)
        return 1

    status = "verified" if args.confirm_verified else "declared"
    stamp = utc_now()
    lines = [
        "# Exchange approval gate",
        "",
        f"- status: {status}",
        f"- runtime: {args.runtime}",
        f"- control: {args.control}",
        f"- covers: {', '.join(sorted(covers))}",
        f"- evidence: {args.evidence.strip()}",
        f"- recorded: {stamp}",
        f"- record kind: {'user-confirmed readback or non-sending preview' if args.confirm_verified else 'declaration only; not verified'}",
        "",
        "## What this file can and cannot prove",
        "",
        "- It records what the user checked and when. It is not a live read of the runtime.",
        "- `declared` keeps the desk research-only: no key may be provisioned from it.",
        "- `verified` requires the user to confirm a supported settings readback or a non-sending approval preview that covered SDK calls, scripts and direct HTTP `/exchange`.",
        "- A command-matching hook and a chat approval phrase cannot substitute for this gate.",
        "",
    ]
    path = desk_root / GATE_FILE
    path.write_text("\n".join(lines), encoding="utf-8")
    print(f"gate recorded: {path} (status {status})")
    return 0 if status == "verified" else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--desk-root",
        default=str(Path(__file__).resolve().parents[1]),
        help="path to the trading-desk folder",
    )
    parser.add_argument(
        "--checkout",
        default=str(Path(__file__).resolve().parents[2] / "hypergrok"),
        help="path to the pinned hypergrok checkout",
    )
    parser.add_argument("--record", action="store_true")
    parser.add_argument("--runtime", default="none")
    parser.add_argument("--control", default="none")
    parser.add_argument("--covers", default="none")
    parser.add_argument("--evidence", default="")
    parser.add_argument(
        "--confirm-verified",
        action="store_true",
        help="assert a settings readback or non-sending preview actually covered all three routes",
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    desk_root = Path(args.desk_root).resolve()
    checkout = Path(args.checkout).resolve()

    if args.record:
        return record(desk_root, args)

    code, report = check(desk_root, checkout)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print("HYPERGROK EXCHANGE APPROVAL GATE")
        print("READ ONLY · no key read · no order created")
        print()
        gate = report["gate"]
        print(f"gate record   {'present' if gate['present'] else 'absent'} · status {gate['status']}")
        print(f"runtime       {gate['runtime']}")
        print(f"control       {gate['control']}")
        print(f"covers        {', '.join(gate['covers']) or 'none'}")
        print(f"key on disk   {'FOUND: ' + ', '.join(report['key_material']['files']) if report['key_material']['files'] else 'none'}")
        print(f"key in env    {', '.join(report['key_material']['env_vars']) or 'none'}")
        backstop = report["backstop"]
        print(f"backstop      Claude Code hook {'present' if backstop['claude_code_hook_present'] else 'absent'} (not native coverage)")
        print(f"release pin   {'OK' if report['release']['pin_ok'] else 'FAIL'}")
        print()
        if report["reasons"]:
            print("blocking:")
            for reason in report["reasons"]:
                print(f"  - {reason}")
            print()
        print(f"verdict: {report['verdict']} · may provision key: {'yes' if report['may_provision_key'] else 'NO'}")
        if code != 0:
            print("Stay research-only. Record a gate only after reading the runtime's own control.")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
