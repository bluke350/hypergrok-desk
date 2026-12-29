#!/usr/bin/env python3
"""Run one HyperGrok role as a labelled pass, verified against the pinned release.

This is the local stand-in for Grok Bot seats. It does not create a Bot, does not
touch any native store, and claims no persistent memory. It proves three things:

  1. the checkout at --checkout is the pinned release (HEAD == tag commit);
  2. agents/<role>.md is byte-identical to the file at the pinned tag;
  3. the pass was assembled from exactly those bytes, with the desk root named.

With --runner none (default) it writes the assembled pass and prints its path: a
prompt-only pass you can paste into any chat model. With --runner claude it pipes
the same prompt to the local `claude -p` CLI and records the answer beside it.
With --runner ollama it sends the same prompt to the local Ollama model pinned
below (qwen2.5:7b, GPU via Vulkan on the RX 580) and records the answer beside it.

Read-only by design: it never reads a key, never calls /exchange, never sends an
order. It refuses an --ask that looks like it contains key material.

Exit codes: 0 ok, 2 release/agent verification failed, 3 secret in --ask, 4 runner failed.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gate_check  # noqa: E402  (sibling module in tools/)

# Pinned local model, shared with 7desk: qwen2.5:7b fits fully on the RX 580
# (8GB, Vulkan) at ~20 tok/s. Override with OLLAMA_MODEL / --model.
OLLAMA_BASE = os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
PINNED_MODEL = os.environ.get("OLLAMA_MODEL", "qwen2.5:7b")

TAG = "v1.10.2"
PINNED_COMMIT = "e9f32dd8ea58749780257cb688b5765762ff61e7"

ROLES = {
    "desk-lead": "Desk Lead",
    "market-analyst": "Market Analyst",
    "research-analyst": "Research Analyst",
    "strategist": "Strategist",
    "risk-manager": "Risk Manager",
    "execution-trader": "Execution Trader",
    "trade-reviewer": "Trade Reviewer",
}

SECRET_RE = re.compile(r"\b0x[0-9a-fA-F]{64}\b|seed\s+phrase|private\s*key", re.IGNORECASE)
PROFILE_RE = {
    label: re.compile(rf"- \*\*{label}:\*\* (.+)")
    for label in ("Name", "Job", "Description")
}


def git(checkout: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=str(checkout), capture_output=True, text=True
    )


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def verify_release(checkout: Path) -> tuple[bool, dict, list[str]]:
    """Return (ok, facts, problems) for the pinned release and agents/ cleanliness."""
    problems: list[str] = []
    facts: dict = {"tag": TAG, "expected_commit": PINNED_COMMIT}

    if not (checkout / ".git").exists():
        return False, facts, [f"{checkout} is not a git checkout"]

    head = git(checkout, "rev-parse", "HEAD")
    facts["head"] = head.stdout.strip() if head.returncode == 0 else None
    if head.returncode != 0 or facts["head"] != PINNED_COMMIT:
        problems.append(f"HEAD {facts['head']} != pinned {PINNED_COMMIT}")

    tag = git(checkout, "rev-parse", f"refs/tags/{TAG}^{{commit}}")
    facts["tag_commit"] = tag.stdout.strip() if tag.returncode == 0 else None
    if tag.returncode != 0:
        problems.append(f"tag {TAG} unavailable; cannot verify agent bytes")
    elif facts["tag_commit"] != facts["head"]:
        problems.append(f"HEAD != {TAG} commit {facts['tag_commit']}")

    diff = git(checkout, "diff", "--quiet", f"refs/tags/{TAG}", "--", "agents/")
    if diff.returncode != 0:
        problems.append("agents/ differs from the pinned tag (git diff is not quiet)")

    status = git(checkout, "status", "--porcelain", "--", "agents/")
    facts["agents_untracked"] = [
        line for line in status.stdout.splitlines() if line.strip()
    ]
    if facts["agents_untracked"]:
        problems.append("agents/ has untracked or modified files")

    facts["ok"] = not problems
    return facts["ok"], facts, problems


def pinned_agent_record(checkout: Path, role: str) -> dict:
    """Load agents/<role>.md from the tag, split profile and System prompt."""
    shown = git(checkout, "show", f"refs/tags/{TAG}:agents/{role}.md")
    if shown.returncode != 0:
        raise SystemExit(f"cannot read agents/{role}.md from {TAG}: {shown.stderr.strip()}")
    raw = shown.stdout
    if not raw.startswith("---"):
        raise SystemExit(f"agents/{role}.md has no frontmatter at {TAG}")
    parts = raw.split("---", 2)
    if len(parts) != 3:
        raise SystemExit(f"agents/{role}.md frontmatter is malformed at {TAG}")
    _fm, rest = parts[1], parts[2]
    if "## Bot profile" not in rest or "## System prompt" not in rest:
        raise SystemExit(f"agents/{role}.md lacks a Bot profile or System prompt")
    profile_text, system_prompt = rest.split("## System prompt", 1)
    profile_text = profile_text.split("## Bot profile", 1)[1]

    profile = {}
    for label, rx in PROFILE_RE.items():
        match = rx.search(profile_text)
        if not match:
            raise SystemExit(f"agents/{role}.md has no **{label}:** field")
        profile[label.lower()] = match.group(1).strip()

    system_prompt = system_prompt.lstrip("\n")
    if system_prompt.endswith("\n"):
        system_prompt = system_prompt[:-1]

    local = checkout / "agents" / f"{role}.md"
    local_sha = sha256(local.read_bytes()) if local.is_file() else None
    return {
        "role": role,
        "title": ROLES[role],
        "profile": profile,
        "system_prompt": system_prompt,
        "tag_sha256": sha256(raw.encode("utf-8")),
        "local_sha256": local_sha,
        "local_matches_tag": local_sha == sha256(raw.encode("utf-8")),
    }


def preflight(
    role: str, desk_root: Path, checkout: Path, require_gate: bool
) -> tuple[int, dict, str]:
    """Block a pass that could send while the exchange approval gate is unverified.

    Only the Execution Trader reaches the write path, so only that pass is blocked by
    default: a read-only pass cannot send and stays available for research. Key material
    anywhere blocks every role. --require-gate applies the block to all seven roles.
    """
    code, report = gate_check.check(desk_root, checkout)
    gate = report["gate"]
    key_hits = report["key_material"]["files"] + report["key_material"]["env_vars"]
    writes = role == "execution-trader"
    info = {
        "verdict": report["verdict"],
        "gate_status": gate["status"],
        "gate_recorded": gate["present"],
        "writes_to_exchange": writes,
        "gate_required": writes or require_gate,
        "reasons": report["reasons"],
    }
    if key_hits:
        return 2, info, f"key material present ({', '.join(key_hits)}); remove it and treat this as an incident"
    if code == 0:
        return 0, info, "gate verified"
    if writes or require_gate:
        return 5, info, f"gate {report['verdict']}: " + "; ".join(report["reasons"])
    return 0, info, f"gate {report['verdict']} - read-only role allowed, nothing can be sent"


def journal_pass(
    desk_root: Path, role: str, ask: str, pass_path: Path, result: dict, gate_info: dict
) -> Path:
    """Append the Trade Reviewer's record of one labelled pass to the day's journal."""
    stamp = dt.datetime.now(dt.timezone.utc)
    day = stamp.strftime("%Y-%m-%d")
    journal_dir = desk_root / "journal"
    journal_dir.mkdir(parents=True, exist_ok=True)
    path = journal_dir / f"{day}.md"

    runner = result["runner"]
    if "runner_exit" in result:
        runner = f"{runner} (exit {result['runner_exit']})"
    request = " ".join(ask.split())
    if len(request) > 120:
        request = request[:117] + "..."
    entry = (
        f"- {stamp.strftime('%H:%M')} UTC — labelled pass · {ROLES[role]} · runner {runner} · "
        f'request "{request}" · {pass_path.name} · '
        f"agent sha256 {result['agent_sha256'][:16]} · prompt sha256 {result['prompt_sha256'][:16]} · "
        f"preflight {gate_info['verdict']}"
    )

    if path.is_file():
        text = path.read_text(encoding="utf-8")
        prefix = "" if text.endswith("\n") else "\n"
        heading = "" if "## Labelled passes" in text else "\n## Labelled passes\n\n"
        path.write_text(text + prefix + heading + entry + "\n", encoding="utf-8")
    else:
        path.write_text(
            f"# Desk journal — {day}\n\n## Labelled passes\n\n{entry}\n", encoding="utf-8"
        )
    return path


def run_ollama(prompt: str, model: str, timeout: int) -> str:
    """Send the assembled pass to the pinned local Ollama model; return its reply."""
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "keep_alive": "30m",
        "options": {"temperature": 0.2, "num_predict": 2048},
    }
    req = urllib.request.Request(
        f"{OLLAMA_BASE}/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    return str((body.get("message") or {}).get("content") or "").strip()


def build_prompt(record: dict, ask: str, desk_root: Path, checkout: Path) -> str:
    rules = checkout / "skills" / "desk-operating-model" / "SKILL.md"
    writable = record["role"] == "execution-trader"
    boundary = (
        "You are the only role permitted to reach the exchange write path, and only on a "
        "ticket with a Risk PASS and the user's approval by id. No ticket here means no send."
        if writable
        else "Read-only: do not call /exchange, do not create, modify or cancel an order, "
        "do not change leverage or move funds."
    )
    return "\n".join(
        [
            f"# Labelled role pass — {record['title']}",
            "",
            f"- release: {TAG} @ {PINNED_COMMIT}",
            f"- agent file: agents/{record['role']}.md",
            f"- agent sha256 (from tag bytes): {record['tag_sha256']}",
            f"- desk root: {desk_root}",
            f"- desk rules: {rules}",
            f"- boundary: {boundary}",
            "- evidence standard: facts carry a source and a UTC timestamp; unknown stays unknown.",
            "",
            "This pass runs without Grok Bot. It is a labelled local pass, not a native Bot,",
            "and it has no persistent memory between runs.",
            "",
            "## Standing instructions",
            "",
            record["system_prompt"],
            "",
            "## User request",
            "",
            ask.strip(),
            "",
        ]
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--role", required=True, choices=sorted(ROLES))
    parser.add_argument("--ask", required=True, help="the request this pass answers")
    parser.add_argument(
        "--checkout",
        default=str(Path(__file__).resolve().parents[2] / "hypergrok"),
        help="path to the pinned hypergrok checkout",
    )
    parser.add_argument(
        "--desk-root",
        default=str(Path(__file__).resolve().parents[1]),
        help="path to the trading-desk folder",
    )
    parser.add_argument("--runner", choices=("none", "claude", "ollama"), default="none")
    parser.add_argument(
        "--model",
        default=PINNED_MODEL,
        help=f"local Ollama model for --runner ollama (default: {PINNED_MODEL}, "
        "the shared pinned model; override via OLLAMA_MODEL=... too)",
    )
    parser.add_argument(
        "--answer-file",
        default=None,
        help="record an answer produced outside the runner (a labelled pass run by hand)",
    )
    parser.add_argument(
        "--require-gate",
        action="store_true",
        help="block every role, not just the Execution Trader, until the approval gate is verified",
    )
    parser.add_argument(
        "--no-journal",
        action="store_true",
        help="do not append the Trade Reviewer's journal entry for this pass",
    )
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    checkout = Path(args.checkout).resolve()
    desk_root = Path(args.desk_root).resolve()

    if SECRET_RE.search(args.ask):
        print(
            "refused: --ask looks like it contains key material. The desk never takes a "
            "seed phrase or private key through a prompt.",
            file=sys.stderr,
        )
        return 3

    ok, facts, problems = verify_release(checkout)
    if not ok:
        for problem in problems:
            print(f"FAIL release: {problem}", file=sys.stderr)
        return 2

    blocked, gate_info, gate_message = preflight(
        args.role, desk_root, checkout, args.require_gate
    )
    if blocked:
        print(f"BLOCKED preflight (exit {blocked}): {gate_message}", file=sys.stderr)
        if blocked == 2:
            print(
                "No pass was written. Key material on disk or in the environment blocks every "
                "role; remove it and treat this as an incident.",
                file=sys.stderr,
            )
        else:
            print(
                "No pass was written. Record the gate with tools/gate_check.py after reading "
                "the runtime's own approval control; a read-only role pass is unaffected "
                "unless --require-gate is given.",
                file=sys.stderr,
            )
        return blocked

    record = pinned_agent_record(checkout, args.role)
    if not record["local_matches_tag"]:
        print(
            f"FAIL agent: agents/{args.role}.md does not match the tag bytes "
            f"(local {record['local_sha256']}, tag {record['tag_sha256']})",
            file=sys.stderr,
        )
        return 2

    prompt = build_prompt(record, args.ask, desk_root, checkout)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = desk_root / "passes"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{stamp}-{args.role}.md"

    result: dict = {
        "role": args.role,
        "title": ROLES[args.role],
        "runner": args.runner,
        "release": f"{TAG} @ {PINNED_COMMIT}",
        "agent_sha256": record["tag_sha256"],
        "prompt_chars": len(prompt),
        "prompt_sha256": sha256(prompt.encode("utf-8")),
        "pass_file": str(out_path),
        "ask": args.ask,
        "preflight": gate_info,
    }

    output = None
    if args.answer_file:
        if args.runner != "none":
            print("refused: --answer-file and --runner are mutually exclusive", file=sys.stderr)
            return 2
        answer_path = Path(args.answer_file).resolve()
        if not answer_path.is_file():
            print(f"FAIL: answer file not found: {answer_path}", file=sys.stderr)
            return 2
        output = answer_path.read_text(encoding="utf-8").strip()
        result["answer_file"] = str(answer_path)
        result["answer_sha256"] = sha256(output.encode("utf-8"))

    if args.runner == "ollama":
        result["model"] = args.model
        result["ollama_base"] = OLLAMA_BASE
        try:
            output = run_ollama(prompt, args.model, args.timeout)
        except Exception as exc:
            print(f"FAIL runner: ollama ({args.model} @ {OLLAMA_BASE}): {exc}", file=sys.stderr)
            return 4
        if not output:
            result["runner_stderr"] = "ollama returned an empty response"
            result["runner_exit"] = 1

    if args.runner == "claude":
        try:
            completed = subprocess.run(
                ["claude", "-p"],
                input=prompt,
                capture_output=True,
                text=True,
                timeout=args.timeout,
                cwd=str(desk_root),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"FAIL runner: {exc}", file=sys.stderr)
            return 4
        result["runner_exit"] = completed.returncode
        output = (completed.stdout or "").strip()
        if completed.returncode != 0:
            result["runner_stderr"] = (completed.stderr or "").strip()[:2000]

    if output:
        output_text = output
    elif args.runner != "none":
        output_text = "_runner produced no output; see the runner stderr section._"
    else:
        output_text = "_prompt-only pass: no runner and no answer file were supplied._"

    runner_lines = []
    if "runner_exit" in result:
        runner_lines.append(f"- runner exit: {result['runner_exit']}")
    stderr_block: list[str] = []
    if result.get("runner_stderr"):
        stderr_block = ["## Runner stderr", "", "```text", result["runner_stderr"], "```", ""]

    body = [
        f"# Role pass — {ROLES[args.role]}",
        "",
        f"- run: {stamp}",
        f"- runner: {args.runner}",
        *runner_lines,
        f"- release: {TAG} @ {PINNED_COMMIT}",
        f"- agent: agents/{args.role}.md · sha256 {record['tag_sha256']}",
        f"- prompt: {len(prompt)} chars · sha256 {result['prompt_sha256']}",
        f"- desk root: {desk_root}",
        f"- preflight: {gate_info['verdict']} (gate {gate_info['gate_status']}, "
        f"{'gate required' if gate_info['gate_required'] else 'read-only pass'}) - {gate_message}",
        "",
        "## Request",
        "",
        args.ask.strip(),
        "",
        "## Pass output",
        "",
        output_text,
        "",
        *stderr_block,
        "## Provenance",
        "",
        "Assembled from the pinned tag bytes above; the checkout HEAD matched the tag at run time.",
        "This is a labelled local pass. It is not a native Bot and carries no persistent memory,",
        "so it proves the instructions delivered to this run, not what any product stored.",
        "",
        "## Prompt sent",
        "",
        "```text",
        prompt.rstrip("\n"),
        "```",
        "",
    ]
    out_path.write_text("\n".join(body), encoding="utf-8")

    if not args.no_journal:
        result["journal"] = str(
            journal_pass(desk_root, args.role, args.ask, out_path, result, gate_info)
        )

    if output:
        print(output)
        print()
    print(f"pass saved: {out_path}")

    if args.json:
        print(json.dumps(result, indent=2))
    return 0 if result.get("runner_exit", 0) == 0 else 4


if __name__ == "__main__":
    raise SystemExit(main())
