#!/usr/bin/env python3
"""Regression tests for journal stage detection.

The weekly review credits a lifecycle stage only when the journal evidences it. A denial
("nothing sent", "NOT SENT", "no order was executed", "absent any approval") must never
count. These tests pin that rule so a negation regression fails CI.

  python3 tools/test_journal_stages.py -v

Standard library only. No network, no key, no order, no journal writes.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import journal_query  # noqa: E402

TRADE = "HG-20261210-01"
POSITIVE = (
    f"{TRADE}: proposal opened · evidence brief filed · risk pass approved · "
    "approval granted · order sent and filled · position reconciled · "
    "post-trade review graded"
)
DENIAL = (
    f"{TRADE}: proposal recorded, but nothing sent · NOT SENT · "
    "no order was executed · absent any approval"
)


def entry(text: str) -> dict:
    return {
        "date": "2026-12-10",
        "time": "12:00",
        "kind": "pass",
        "text": text,
        "source": "test.md",
        "trades": journal_query.TRADE_RE.findall(text),
        "process": None,
        "outcome": None,
    }


class StageDetectionTests(unittest.TestCase):
    def test_positive_stages_all_detected(self) -> None:
        for stage in journal_query.STAGES:
            self.assertTrue(journal_query.stage_evidenced(POSITIVE, stage), stage)

    def test_denials_never_credit_a_stage(self) -> None:
        cases = {
            "execution": (
                "nothing sent",
                "never filled",
                "not filled",
                "NOT SENT",
                "NOT FILLED",
                "no order was executed",
            ),
            "approval": ("no approval", "absent any approval", "NOT APPROVED"),
            "reconciliation": ("nothing to reconcile", "not reconciled"),
            "review": ("without review", "not graded", "never a review"),
            "risk": ("without risk sign-off", "no risk pass"),
            "evidence": ("no evidence",),
            "idea": ("no proposal",),
        }
        for stage, phrases in cases.items():
            for phrase in phrases:
                with self.subTest(stage=stage, phrase=phrase):
                    self.assertFalse(journal_query.stage_evidenced(phrase, stage))

    def test_denial_after_positive_mention_still_credits(self) -> None:
        # "proposal received, order not sent" keeps idea and drops execution.
        text = f"{TRADE}: proposal received, order not sent."
        self.assertTrue(journal_query.stage_evidenced(text, "idea"))
        self.assertFalse(journal_query.stage_evidenced(text, "execution"))

    def test_negation_does_not_leak_to_a_later_stage(self) -> None:
        text = "no order was executed, but the review graded the plan"
        self.assertFalse(journal_query.stage_evidenced(text, "execution"))
        self.assertTrue(journal_query.stage_evidenced(text, "review"))

    def test_denial_only_entry_keeps_missing_stages_missing(self) -> None:
        summary = journal_query.trade_summaries([entry(DENIAL)])[TRADE]
        self.assertEqual(summary["stages"], ["idea"])
        self.assertEqual(
            summary["missing_stages"],
            ["evidence", "risk", "approval", "execution", "reconciliation", "review"],
        )
        self.assertFalse(summary["graded"])

    def test_positive_entry_evidences_every_stage(self) -> None:
        summary = journal_query.trade_summaries([entry(POSITIVE)])[TRADE]
        self.assertEqual(summary["stages"], list(journal_query.STAGES))
        self.assertEqual(summary["missing_stages"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
