#!/usr/bin/env python3
"""Query the desk journal: passes, limits changes, incidents, weekly trade reviews.

The journal is append-only markdown. This reads it without modifying anything.

  python3 tools/journal_query.py                     # all entries
  python3 tools/journal_query.py --type pass
  python3 tools/journal_query.py --type limits --since 2026-12-01
  python3 tools/journal_query.py --weekly            # ISO week review
  python3 tools/journal_query.py --week 2026-W50
  python3 tools/journal_query.py --trade HG-20261210-01
  python3 tools/journal_query.py --markdown > reviews/$(date -u +%G-W%V).md
  python3 tools/journal_query.py --json

A weekly review groups entries by ISO week and, per trade id (`HG-YYYYMMDD-NN`), shows
which lifecycle stages the journal evidences plus any `process:` and `outcome:` fields
the Trade Reviewer recorded. Missing stages and missing grades are reported as missing,
never inferred. Read-only: it never writes a journal entry or touches the exchange.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path

ENTRY_RE = re.compile(r"^- (?:(?P<time>\d{2}:\d{2}) UTC — )?(?P<text>.*)$")
DATE_FILE_RE = re.compile(r"^(?P<date>\d{4}-\d{2}-\d{2})\.md$")
TRADE_RE = re.compile(r"\bHG-\d{8}-\d{2}\b")
KINDS = ("pass", "limits", "incident", "setup")
STAGES = ("idea", "evidence", "risk", "approval", "execution", "reconciliation", "review")
STAGE_PATTERNS = {
    "idea": r"\b(proposal|idea|opened)\b",
    "evidence": r"\b(brief|evidence|research)\b",
    "risk": r"\brisk pass\b|\brisk reject\b|risk \||\bsign-off\b|\bsizing\b",
    "approval": r"\bapprov",
    "execution": r"\b(sent|filled|executed)\b|\bexecution\b",
    "reconciliation": r"\breconcil",
    "review": r"\breview\b|post-trade|\bgraded\b",
}
# A stage is not evidenced when the only mention is a denial: "nothing sent",
# "NOT SENDABLE", "never filled", "no order was executed".
NEGATIONS = ("not ", "nothing ", "never ", "no ", "absent ", "without ", "n't ")


def classify(text: str) -> str:
    lowered = text.lower()
    if "labelled pass" in lowered:
        return "pass"
    if "incident" in lowered:
        return "incident"
    # Only count a limits change when the entry leads with it; a proposal that merely
    # cites risk-limits.md is trade evidence, not a change to the limits.
    if re.match(r"^.{0,40}(risk[- ]limits|limits v\d)", lowered):
        return "limits"
    return "setup"


def field_value(text: str, name: str) -> str | None:
    match = re.search(rf"\b{name}\s*:\s*([^·|;]+)", text, re.IGNORECASE)
    return match.group(1).strip() if match else None


def stage_evidenced(text: str, stage: str) -> bool:
    """True only when a non-negated mention of the stage appears in the entry."""
    for match in re.finditer(STAGE_PATTERNS[stage], text, re.IGNORECASE):
        prefix = text[max(0, match.start() - 24) : match.start()].lower()
        if not any(negation in prefix for negation in NEGATIONS):
            return True
    return False


def iso_week(date_str: str) -> str:
    try:
        year, week, _ = dt.date.fromisoformat(date_str).isocalendar()
    except ValueError:
        return "unknown"
    return f"{year}-W{week:02d}"


def read_day(path: Path, since: str | None, until: str | None) -> list[dict]:
    match = DATE_FILE_RE.match(path.name)
    if not match:
        return []
    date = match.group("date")
    if since and date < since:
        return []
    if until and date > until:
        return []

    entries = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:
        hit = ENTRY_RE.match(line.strip())
        if not hit:
            continue
        text = hit.group("text").strip()
        if not text or text.startswith("#"):
            continue
        entries.append(
            {
                "date": date,
                "time": hit.group("time"),
                "kind": classify(text),
                "text": text,
                "source": path.name,
                "trades": TRADE_RE.findall(text),
                "process": field_value(text, "process"),
                "outcome": field_value(text, "outcome"),
            }
        )
    return entries


def read_incidents(desk_root: Path, since: str | None, until: str | None) -> list[dict]:
    folder = desk_root / "journal" / "incidents"
    if not folder.is_dir():
        return []
    entries = []
    for path in sorted(folder.glob("*.md")):
        date = path.stem[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", path.stem) else None
        if date:
            if since and date < since:
                continue
            if until and date > until:
                continue
        entries.append(
            {
                "date": date or "unknown",
                "time": None,
                "kind": "incident",
                "text": f"incident file {path.name}",
                "source": f"incidents/{path.name}",
                "trades": TRADE_RE.findall(path.stem),
                "process": None,
                "outcome": None,
            }
        )
    return entries


def collect(desk_root: Path, since: str | None, until: str | None) -> list[dict]:
    journal = desk_root / "journal"
    entries: list[dict] = []
    if journal.is_dir():
        for path in sorted(journal.glob("*.md")):
            entries.extend(read_day(path, since, until))
    entries.extend(read_incidents(desk_root, since, until))
    entries.sort(key=lambda row: (row["date"], row["time"] or "00:00", row["text"]))
    return entries


def trade_summaries(entries: list[dict]) -> dict[str, dict]:
    trades: dict[str, dict] = {}
    for row in entries:
        for trade in row["trades"]:
            summary = trades.setdefault(
                trade,
                {
                    "id": trade,
                    "first": row["date"],
                    "last": row["date"],
                    "entries": 0,
                    "stages": [],
                    "process": None,
                    "outcome": None,
                    "dates": [],
                },
            )
            summary["entries"] += 1
            summary["first"] = min(summary["first"], row["date"])
            summary["last"] = max(summary["last"], row["date"])
            if row["date"] not in summary["dates"]:
                summary["dates"].append(row["date"])
            for stage in STAGES:
                if stage_evidenced(row["text"], stage):
                    if stage not in summary["stages"]:
                        summary["stages"].append(stage)
            if row["process"]:
                summary["process"] = row["process"]
            if row["outcome"]:
                summary["outcome"] = row["outcome"]
    for summary in trades.values():
        summary["stages"].sort(key=STAGES.index)
        summary["missing_stages"] = [s for s in STAGES if s not in summary["stages"]]
        summary["graded"] = bool(summary["process"] or summary["outcome"])
    return trades


def week_span(week: str) -> str:
    try:
        year, number = week.split("-W")
        monday = dt.date.fromisocalendar(int(year), int(number), 1)
        sunday = monday + dt.timedelta(days=6)
        return f"{monday.isoformat()}..{sunday.isoformat()}"
    except (ValueError, AttributeError):
        return "unknown"


def print_markdown(weeks: dict[str, list[dict]]) -> None:
    """Weekly review as markdown, ready for the Trade Reviewer's folder."""
    stamped = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    print("# Desk weekly review")
    print()
    print(
        f"Source: `journal/` (append-only). Generated {stamped} by "
        "`tools/journal_query.py --markdown`."
    )
    print(
        "Read-only: no journal entry, key request or order is created. Missing evidence is "
        "reported as missing, never inferred."
    )
    print()
    if not weeks:
        print("_No journal entries for this filter._")
        return
    for week, rows in sorted(weeks.items()):
        week_counts = {kind: sum(1 for row in rows if row["kind"] == kind) for kind in KINDS}
        summaries = trade_summaries(rows)
        graded = sum(1 for summary in summaries.values() if summary["graded"])
        print(f"## {week} ({week_span(week)})")
        print()
        print(f"- entries: {len(rows)}")
        print(
            f"- passes: {week_counts['pass']} · limits: {week_counts['limits']} · "
            f"incidents: {week_counts['incident']} · setup: {week_counts['setup']}"
        )
        print(f"- trades: {len(summaries)} · graded: {graded} · ungraded: {len(summaries) - graded}")
        print()
        if not summaries:
            print("_No trade ids in this week's entries; nothing to grade._")
            print()
            continue
        for summary in summaries.values():
            print(f"### {summary['id']}")
            print()
            print(
                f"- window: {summary['first']}..{summary['last']} · "
                f"journal entries: {summary['entries']}"
            )
            print(f"- stages evidenced: {', '.join(summary['stages']) or 'none'}")
            print(f"- stages missing: {', '.join(summary['missing_stages']) or 'none'}")
            print(f"- process: {summary['process'] or 'not recorded'}")
            print(f"- outcome: {summary['outcome'] or 'not recorded'}")
            print()


def print_trade(summary: dict, indent: str = "  ") -> None:
    stages = ", ".join(summary["stages"]) or "none recorded"
    print(f"{indent}{summary['id']}  {summary['first']}..{summary['last']}  entries {summary['entries']}")
    print(f"{indent}  stages: {stages}")
    if summary["missing_stages"]:
        print(f"{indent}  missing: {', '.join(summary['missing_stages'])}")
    print(f"{indent}  process: {summary['process'] or 'not recorded'}")
    print(f"{indent}  outcome: {summary['outcome'] or 'not recorded'}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--desk-root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--type", choices=KINDS + ("all",), default="all")
    parser.add_argument("--since", default=None, help="YYYY-MM-DD inclusive")
    parser.add_argument("--until", default=None, help="YYYY-MM-DD inclusive")
    parser.add_argument("--week", default=None, help="ISO week, e.g. 2026-W50")
    parser.add_argument("--weekly", action="store_true", help="week-by-week review")
    parser.add_argument(
        "--markdown", action="store_true", help="weekly review as markdown (implies --weekly)"
    )
    parser.add_argument("--trade", default=None, help="one trade id, e.g. HG-20261210-01")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--counts", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    desk_root = Path(args.desk_root).resolve()
    if not (desk_root / "journal").is_dir():
        print(f"FAIL: no journal folder under {desk_root}", file=sys.stderr)
        return 2

    entries = collect(desk_root, args.since, args.until)
    if args.week:
        entries = [row for row in entries if iso_week(row["date"]) == args.week]
    counts = {kind: sum(1 for row in entries if row["kind"] == kind) for kind in KINDS}
    trades = trade_summaries(entries)

    if args.trade:
        summary = trades.get(args.trade.upper())
        if not summary:
            print(f"no journal entries reference {args.trade.upper()}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(summary, indent=2))
        else:
            print("HYPERGROK TRADE REVIEW")
            print("READ ONLY · journal evidence only")
            print()
            print_trade(summary, indent="")
        return 0

    if args.type != "all":
        entries = [row for row in entries if row["kind"] == args.type]

    if args.weekly or args.week or args.markdown:
        weeks: dict[str, list[dict]] = {}
        for row in entries:
            weeks.setdefault(iso_week(row["date"]), []).append(row)
        if args.markdown:
            print_markdown(weeks)
            return 0
        if args.json:
            payload = {
                "weeks": [
                    {
                        "week": week,
                        "span": week_span(week),
                        "entries": len(rows),
                        "counts": {
                            kind: sum(1 for row in rows if row["kind"] == kind)
                            for kind in KINDS
                        },
                        "trades": [
                            summary
                            for trade, summary in trade_summaries(rows).items()
                        ],
                    }
                    for week, rows in sorted(weeks.items())
                ]
            }
            print(json.dumps(payload, indent=2))
            return 0
        print("HYPERGROK WEEKLY REVIEW")
        print("READ ONLY · journal evidence only · missing stays missing")
        print()
        if not weeks:
            print("no entries for this filter")
            return 0
        for week, rows in sorted(weeks.items()):
            week_counts = {kind: sum(1 for row in rows if row["kind"] == kind) for kind in KINDS}
            print(f"WEEK {week}  ({week_span(week)})")
            print(
                f"  entries {len(rows)} · passes {week_counts['pass']} · limits {week_counts['limits']}"
                f" · incidents {week_counts['incident']} · setup {week_counts['setup']}"
            )
            summaries = trade_summaries(rows)
            if summaries:
                for summary in summaries.values():
                    print_trade(summary)
            else:
                print("  no trade ids in this week's entries")
            print()
        return 0

    if args.json:
        print(json.dumps({"counts": counts, "entries": entries, "trades": trades}, indent=2))
        return 0

    print("HYPERGROK JOURNAL SUMMARY")
    print("READ ONLY · append-only source · no writes")
    print()
    print(
        f"passes {counts['pass']} · limits {counts['limits']} · "
        f"incidents {counts['incident']} · setup {counts['setup']}"
    )
    print()
    if args.counts:
        for kind in KINDS:
            print(f"  {kind:<9} {counts[kind]}")
        return 0
    if not entries:
        print("no entries for this filter")
        return 0

    if args.limit:
        entries = entries[-args.limit :]
    current_date = None
    for row in entries:
        if row["date"] != current_date:
            current_date = row["date"]
            print(f"{current_date}")
        clock = row["time"] or "--:--"
        text = row["text"]
        if len(text) > 150:
            text = text[:147] + "..."
        print(f"  {clock}  {row['kind']:<9} {text}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
