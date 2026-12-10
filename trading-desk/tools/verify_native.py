#!/usr/bin/env python3
"""Verify a future native Bot/skill install against the pinned HyperGrok release.

Grok Bot stores shared skills and Bot instructions natively, and a name, a path or a
staged save argument does not prove what was stored. Point this script at a native
export and it compares that content with the bytes at the pinned tag.

Expected content comes from `git show refs/tags/v1.10.2:<path>` in the checkout, so
the tag itself is the reference, not the working tree.

Inputs
  --native-json FILE     one export: {"bots": [...], "skills": [...]}
  --bots-dir DIR         one file per Bot: <role>.json or <role>.md
  --skills-dir DIR       <name>/SKILL.md or <name>.md per skill

Bot entry fields:  role|name, job, description, system_prompt, id (optional)
Skill entry fields: name, description, body, id (optional)

Statuses
  bots:   exact | delivery-and-pointer | mismatch | missing
  skills: match | pointer | mismatch | missing

`match` means the stored body equals the release body after removing frontmatter,
leading empty lines and the final newline only; it corresponds to `template` or
`installed` depending on whether the skill pre-existed. Line endings are normalised
to LF, and internal spaces and line breaks are otherwise preserved.

Exit codes: 0 all compared entries verified, 1 any mismatch/missing/incomplete set,
2 the release pin or inputs could not be verified.

Run --selftest to exercise the comparison logic against fixtures built from the tag.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

TAG = "v1.10.2"
PINNED_COMMIT = "e9f32dd8ea58749780257cb688b5765762ff61e7"

ROLES = [
    "desk-lead",
    "market-analyst",
    "research-analyst",
    "strategist",
    "risk-manager",
    "execution-trader",
    "trade-reviewer",
]

PROFILE_RE = {
    label: re.compile(rf"- \*\*{label}:\*\* (.+)") for label in ("Name", "Job", "Description")
}
POINTER_SKILL_RE = re.compile(
    r"When this skill is used, read `?(?P<path>[^`\s]*skills/(?P<name>[^/`\s]+)/SKILL\.md)`? and follow it\.",
    re.IGNORECASE,
)


def sha16(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def git(checkout: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(checkout), capture_output=True, text=True)


def split_frontmatter(text: str) -> tuple[str, str]:
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) == 3:
            return parts[1], parts[2]
    return "", text


def normalize_body(body: str) -> str:
    """Remove leading empty lines and the final newline only; keep everything else."""
    body = body.replace("\r\n", "\n").replace("\r", "\n")
    body = body.lstrip("\n")
    if body.endswith("\n"):
        body = body[:-1]
    return body


def frontmatter_field(frontmatter: str, key: str) -> str:
    match = re.search(rf"^{key}:\s*(.+)$", frontmatter, re.MULTILINE)
    return match.group(1).strip() if match else ""


def expected_skill(checkout: Path, name: str) -> dict:
    shown = git(checkout, "show", f"refs/tags/{TAG}:skills/{name}/SKILL.md")
    if shown.returncode != 0:
        raise KeyError(f"no skills/{name}/SKILL.md at {TAG}")
    raw = shown.stdout
    frontmatter, body = split_frontmatter(raw)
    return {
        "name": frontmatter_field(frontmatter, "name") or name,
        "description": frontmatter_field(frontmatter, "description"),
        "body": normalize_body(body),
        "file_sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
    }


def expected_bot(checkout: Path, role: str) -> dict:
    shown = git(checkout, "show", f"refs/tags/{TAG}:agents/{role}.md")
    if shown.returncode != 0:
        raise KeyError(f"no agents/{role}.md at {TAG}")
    raw = shown.stdout
    _frontmatter, rest = split_frontmatter(raw)
    if "## Bot profile" not in rest or "## System prompt" not in rest:
        raise KeyError(f"agents/{role}.md lacks a profile or System prompt")
    profile_text, system_prompt = rest.split("## System prompt", 1)
    profile_text = profile_text.split("## Bot profile", 1)[1]
    profile = {}
    for label, rx in PROFILE_RE.items():
        match = rx.search(profile_text)
        profile[label.lower()] = match.group(1).strip() if match else ""
    return {
        "role": role,
        "name": profile["name"],
        "job": profile["job"],
        "description": profile["description"],
        "system_prompt": normalize_body(system_prompt),
        "file_sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
    }


def compare_skill(expected: dict, observed: dict, checkout: Path) -> dict:
    name = expected["name"]
    body = normalize_body(str(observed.get("body", "")))
    result = {
        "kind": "skill",
        "name": name,
        "observed_len": len(body),
        "observed_sha256": sha16(body),
        "expected_len": len(expected["body"]),
        "expected_sha256": sha16(expected["body"]),
        "name_match": str(observed.get("name", "")).strip() == name,
        "description_match": str(observed.get("description", "")).strip()
        == expected["description"],
    }

    pointer = POINTER_SKILL_RE.search(body)
    if body == expected["body"]:
        if result["name_match"] and result["description_match"]:
            result["status"] = "match"
        else:
            result["status"] = "mismatch"
            result["reason"] = (
                "stored name differs from the release name"
                if not result["name_match"]
                else "stored description differs from the release description"
            )
        return result

    if pointer and pointer.group("name") == name and result["description_match"]:
        target = checkout / "skills" / name / "SKILL.md"
        target_sha = (
            hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else None
        )
        result["pointer_target"] = str(target)
        result["pointer_target_matches"] = target_sha == expected["file_sha256"]
        result["status"] = "pointer" if result["pointer_target_matches"] else "mismatch"
        if result["status"] == "mismatch":
            result["reason"] = "pointer target file does not match the tagged bytes"
        return result

    result["status"] = "mismatch"
    if not result["name_match"]:
        result["reason"] = "stored name differs from the release name"
    elif not result["description_match"]:
        result["reason"] = "stored description differs from the release description"
    else:
        result["reason"] = "stored body differs from the release body"
    return result


def compare_bot(expected: dict, observed: dict, checkout: Path) -> dict:
    stored = normalize_body(str(observed.get("system_prompt", "")))
    result = {
        "kind": "bot",
        "role": expected["role"],
        "observed_len": len(stored),
        "observed_sha256": sha16(stored),
        "expected_len": len(expected["system_prompt"]),
        "expected_sha256": sha16(expected["system_prompt"]),
        "name_match": str(observed.get("name", "")).strip() == expected["name"],
        "job_match": str(observed.get("job", "")).strip() == expected["job"],
        "description_match": str(observed.get("description", "")).strip()
        == expected["description"],
    }

    profile_ok = result["name_match"] and result["job_match"] and result["description_match"]

    def profile_reason() -> str:
        if not result["name_match"]:
            return "stored name differs from the profile card"
        if not result["job_match"]:
            return "stored job differs from the profile card"
        return "stored description differs from the profile card"

    if stored == expected["system_prompt"]:
        if profile_ok:
            result["status"] = "exact"
        else:
            result["status"] = "mismatch"
            result["reason"] = profile_reason()
        return result

    pointer_ok = (
        f"agents/{expected['role']}.md" in stored
        and "standing instructions" in stored.lower()
        and "these are your standing instructions" in stored.lower()
        and profile_ok
    )
    if pointer_ok:
        target = checkout / "agents" / f"{expected['role']}.md"
        target_sha = (
            hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else None
        )
        result["pointer_target"] = str(target)
        result["pointer_target_matches"] = target_sha == expected["file_sha256"]
        result["status"] = (
            "delivery-and-pointer" if result["pointer_target_matches"] else "mismatch"
        )
        if result["status"] == "mismatch":
            result["reason"] = "pointer target file does not match the tagged bytes"
        return result

    result["status"] = "mismatch"
    result["reason"] = (
        profile_reason()
        if not profile_ok
        else "stored System prompt differs from the release prompt"
    )
    return result


def load_native(args) -> tuple[list[dict], list[dict]]:
    bots: list[dict] = []
    skills: list[dict] = []

    if args.native_json:
        payload = json.loads(Path(args.native_json).read_text(encoding="utf-8"))
        bots.extend(payload.get("bots", []) or [])
        skills.extend(payload.get("skills", []) or [])

    if args.bots_dir:
        for path in sorted(Path(args.bots_dir).glob("*")):
            if path.suffix == ".json":
                bots.append(json.loads(path.read_text(encoding="utf-8")))
            elif path.suffix == ".md":
                text = path.read_text(encoding="utf-8")
                frontmatter, body = split_frontmatter(text)
                bots.append(
                    {
                        "role": path.stem,
                        "name": frontmatter_field(frontmatter, "name"),
                        "job": frontmatter_field(frontmatter, "job"),
                        "description": frontmatter_field(frontmatter, "description"),
                        "system_prompt": body,
                    }
                )

    if args.skills_dir:
        root = Path(args.skills_dir)
        for path in sorted(root.glob("*/SKILL.md")):
            text = path.read_text(encoding="utf-8")
            frontmatter, body = split_frontmatter(text)
            skills.append(
                {
                    "name": frontmatter_field(frontmatter, "name") or path.parent.name,
                    "description": frontmatter_field(frontmatter, "description"),
                    "body": body,
                }
            )
        for path in sorted(root.glob("*.md")):
            text = path.read_text(encoding="utf-8")
            frontmatter, body = split_frontmatter(text)
            skills.append(
                {
                    "name": frontmatter_field(frontmatter, "name") or path.stem,
                    "description": frontmatter_field(frontmatter, "description"),
                    "body": body,
                }
            )

    return bots, skills


def verify(checkout: Path, bots: list[dict], skills: list[dict]) -> dict:
    head = git(checkout, "rev-parse", "HEAD")
    tag = git(checkout, "rev-parse", f"refs/tags/{TAG}^{{commit}}")
    pin = {
        "head": head.stdout.strip() if head.returncode == 0 else None,
        "tag_commit": tag.stdout.strip() if tag.returncode == 0 else None,
    }
    pin["ok"] = pin["head"] == PINNED_COMMIT and pin["tag_commit"] == pin["head"]

    seen_skills = {}
    for entry in skills:
        name = str(entry.get("name", "")).strip()
        seen_skills[name] = entry
    seen_bots = {}
    for entry in bots:
        role = str(entry.get("role") or entry.get("name", "")).strip()
        role = role.lower().replace(" ", "-")
        seen_bots[role] = entry

    skill_results = []
    for name in sorted({p.parent.name for p in (checkout / "skills").glob("*/SKILL.md")}):
        observed = seen_skills.get(name)
        if observed is None:
            skill_results.append({"kind": "skill", "name": name, "status": "missing"})
            continue
        skill_results.append(compare_skill(expected_skill(checkout, name), observed, checkout))

    bot_results = []
    for role in ROLES:
        observed = seen_bots.get(role)
        if observed is None:
            bot_results.append({"kind": "bot", "role": role, "status": "missing"})
            continue
        bot_results.append(compare_bot(expected_bot(checkout, role), observed, checkout))

    return {"pin": pin, "bots": bot_results, "skills": skill_results}


def summarise(report: dict, allow_partial: bool) -> tuple[bool, str]:
    failing = ("mismatch",) if allow_partial else ("mismatch", "missing")
    bad_skills = [r for r in report["skills"] if r["status"] in failing]
    bad_bots = [r for r in report["bots"] if r["status"] in failing]
    counts = {
        "skills": {
            s: sum(1 for r in report["skills"] if r["status"] == s)
            for s in ("match", "pointer", "mismatch", "missing")
        },
        "bots": {
            s: sum(1 for r in report["bots"] if r["status"] == s)
            for s in ("exact", "delivery-and-pointer", "mismatch", "missing")
        },
    }
    complete = (
        counts["skills"]["missing"] == 0
        and counts["bots"]["missing"] == 0
        and len(report["skills"]) == 17
        and len(report["bots"]) == 7
    )
    ok = report["pin"]["ok"] and not bad_skills and not bad_bots
    if not allow_partial:
        ok = ok and complete
    return ok, json.dumps(counts)


def print_report(report: dict) -> None:
    pin = report["pin"]
    print(f"release pin: HEAD {pin['head']} · tag {pin['tag_commit']} · {'OK' if pin['ok'] else 'FAIL'}")
    print()
    print("BOTS")
    for row in report["bots"]:
        detail = row.get("reason", "")
        if row["status"] in ("exact", "delivery-and-pointer"):
            detail = f"stored {row['observed_len']} chars sha {row['observed_sha256']}"
        print(f"  {row['role']:<20} {row['status']:<22} {detail}")
    print()
    print("SKILLS")
    for row in report["skills"]:
        detail = row.get("reason", "")
        if row["status"] in ("match", "pointer"):
            detail = (
                f"len {row['observed_len']} sha {row['observed_sha256']} "
                f"vs expected len {row['expected_len']} sha {row['expected_sha256']}"
            )
        print(f"  {row['name']:<28} {row['status']:<10} {detail}")


def selftest(checkout: Path) -> int:
    """Build perfect fixtures from the tag, then break two entries on purpose."""
    skills = []
    for path in sorted((checkout / "skills").glob("*/SKILL.md")):
        name = path.parent.name
        expected = expected_skill(checkout, name)
        skills.append(
            {
                "name": expected["name"],
                "description": expected["description"],
                "body": "\n" + expected["body"] + "\n",
            }
        )
    bots = []
    for role in ROLES:
        expected = expected_bot(checkout, role)
        bots.append(
            {
                "role": role,
                "name": expected["name"],
                "job": expected["job"],
                "description": expected["description"],
                "system_prompt": expected["system_prompt"],
            }
        )

    failures = 0
    report = verify(checkout, json.loads(json.dumps(bots)), json.loads(json.dumps(skills)))
    ok, counts = summarise(report, allow_partial=False)
    print(f"selftest perfect export: {'PASS' if ok else 'FAIL'} {counts}")
    failures += 0 if ok else 1

    drifted_skills = json.loads(json.dumps(skills))
    drifted_skills[0]["body"] = drifted_skills[0]["body"].replace("the", "teh", 1)
    drifted_bots = json.loads(json.dumps(bots))
    drifted_bots[0]["system_prompt"] += " extra"
    report = verify(checkout, drifted_bots, drifted_skills)
    ok, counts = summarise(report, allow_partial=False)
    found = [
        r["name"]
        for r in report["skills"]
        if r["status"] == "mismatch"
    ] + [
        r["role"] for r in report["bots"] if r["status"] == "mismatch"
    ]
    expect = {skills[0]["name"], bots[0]["role"]}
    good = (not ok) and set(found) == expect
    print(f"selftest drifted export: {'PASS' if good else 'FAIL'} mismatches={sorted(found)}")
    failures += 0 if good else 1

    drifted_profile = json.loads(json.dumps(bots))
    drifted_profile[1]["job"] = drifted_profile[1]["job"] + " (altered)"
    drifted_skills_meta = json.loads(json.dumps(skills))
    drifted_skills_meta[1]["description"] = drifted_skills_meta[1]["description"] + " altered"
    report = verify(checkout, drifted_profile, drifted_skills_meta)
    found = [r["name"] for r in report["skills"] if r["status"] == "mismatch"] + [
        r["role"] for r in report["bots"] if r["status"] == "mismatch"
    ]
    expect = {skills[1]["name"], bots[1]["role"]}
    good = set(found) == expect and len(found) == 2
    print(
        f"selftest drifted profile fields: {'PASS' if good else 'FAIL'} mismatches={sorted(found)}"
    )
    failures += 0 if good else 1

    pointer_skill = json.loads(json.dumps(skills[0]))
    pointer_skill["body"] = (
        f"When this skill is used, read `{checkout}/skills/{pointer_skill['name']}/SKILL.md` and follow it."
    )
    report = verify(checkout, [], [pointer_skill])
    row = next(r for r in report["skills"] if r["name"] == pointer_skill["name"])
    good = row["status"] in ("pointer", "match")
    print(f"selftest pointer skill: {'PASS' if good else 'FAIL'} status={row['status']}")
    failures += 0 if good else 1

    print(f"selftest: {'PASS' if failures == 0 else f'{failures} FAILED'}")
    return 0 if failures == 0 else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--checkout",
        default=str(Path(__file__).resolve().parents[2] / "hypergrok"),
        help="path to the pinned hypergrok checkout",
    )
    parser.add_argument("--native-json", help="single native export file")
    parser.add_argument("--bots-dir", help="directory of per-Bot files")
    parser.add_argument("--skills-dir", help="directory of per-skill files")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--allow-partial", action="store_true")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args(argv)

    checkout = Path(args.checkout).resolve()
    if not (checkout / ".git").exists():
        print(f"FAIL: {checkout} is not a git checkout", file=sys.stderr)
        return 2
    if not (git(checkout, "rev-parse", f"refs/tags/{TAG}^{{commit}}").returncode == 0):
        print(f"FAIL: tag {TAG} is unavailable in {checkout}", file=sys.stderr)
        return 2

    if args.selftest:
        return selftest(checkout)

    if not (args.native_json or args.bots_dir or args.skills_dir):
        parser.error("give --native-json, --bots-dir and/or --skills-dir (or --selftest)")

    try:
        bots, skills = load_native(args)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"FAIL: cannot read native input: {exc}", file=sys.stderr)
        return 2

    report = verify(checkout, bots, skills)
    ok, counts = summarise(report, allow_partial=args.allow_partial)
    print_report(report)
    print()
    print(f"counts: {counts}")
    print(f"result: {'PASS' if ok else 'FAIL'}")
    if args.json:
        print(json.dumps(report, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
