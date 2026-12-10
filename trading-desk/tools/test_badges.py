#!/usr/bin/env python3
"""Tests for the README badge URL checker.

The badge checker is a required status check now, so its failure has to mean a badge is
actually broken: a missing URL, a non-SVG response, a non-200 status or a network error.
These tests parse real README Markdown and stub the HTTP layer, so nothing touches the
network.

  python3 tools/test_badges.py -v

Standard library only. No network, no key, no order.
"""

from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_badges  # noqa: E402

DESK_BADGE = (
    "https://github.com/bluke350/hypergrok-desk/actions/workflows/"
    "desk-checks.yml/badge.svg?branch=main"
)
REVIEW_BADGE = (
    "https://github.com/bluke350/hypergrok-desk/actions/workflows/"
    "weekly-review.yml/badge.svg?branch=main"
)
README = f"""\
# Desk

[![desk checks]({DESK_BADGE})](https://github.com/bluke350/hypergrok-desk/actions/workflows/desk-checks.yml)
[![weekly review]({REVIEW_BADGE})](https://github.com/bluke350/hypergrok-desk/actions/workflows/weekly-review.yml)

No other badges here.
"""
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><title>desk checks</title></svg>'


class FakeResponse:
    def __init__(self, status: int = 200, content_type: str = "image/svg+xml", body: bytes = SVG):
        self.status = status
        self.headers = {"Content-Type": content_type}
        self.body = body
        self.read_size: int | None = None

    def read(self, size: int) -> bytes:
        self.read_size = size
        return self.body[:size]

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *_exc) -> bool:
        return False


def run_main(readme: Path) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = check_badges.main([str(readme)])
    return code, out.getvalue()


class BadgeUrlTests(unittest.TestCase):
    def test_finds_both_badges_and_ignores_workflow_links(self) -> None:
        urls = check_badges.BADGE_URL.findall(README)
        self.assertEqual(urls, [DESK_BADGE, REVIEW_BADGE])

    def test_stops_before_the_closing_parenthesis(self) -> None:
        text = f"[![x]({DESK_BADGE})](https://example.test)"
        self.assertEqual(check_badges.BADGE_URL.findall(text), [DESK_BADGE])

    def test_matches_a_badge_without_a_query(self) -> None:
        url = "https://github.com/o/r/actions/workflows/ci.yml/badge.svg"
        self.assertEqual(check_badges.BADGE_URL.findall(url), [url])

    def test_ignores_a_lookalike_on_another_host(self) -> None:
        text = "https://example.com/o/r/badge.svg"
        self.assertEqual(check_badges.BADGE_URL.findall(text), [])


class FetchTests(unittest.TestCase):
    def test_requests_svg_and_returns_status_type_and_body(self) -> None:
        response = FakeResponse(content_type="image/svg+xml; charset=utf-8")
        with mock.patch.object(
            check_badges.urllib.request, "urlopen", return_value=response
        ) as urlopen:
            status, content_type, body = check_badges.fetch(DESK_BADGE)
        request = urlopen.call_args.args[0]
        self.assertEqual((status, content_type, body), (
            200, "image/svg+xml; charset=utf-8", SVG
        ))
        self.assertEqual(request.get_header("Accept"), "image/svg+xml")
        self.assertEqual(request.get_header("User-agent"), "hypergrok-desk-badge-check")
        self.assertEqual(urlopen.call_args.kwargs["timeout"], check_badges.TIMEOUT)
        self.assertEqual(response.read_size, check_badges.MAX_BYTES)


class MainTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.readme = self.root / "README.md"
        self.readme.write_text(README, encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_no_badge_urls_fails(self) -> None:
        self.readme.write_text("# Desk\n\nNo badges.\n", encoding="utf-8")
        code, out = run_main(self.readme)
        self.assertEqual(code, 1)
        self.assertIn("no badge URLs found", out)

    def test_all_valid_svgs_pass(self) -> None:
        with mock.patch.object(check_badges, "fetch", return_value=(200, "image/svg+xml", SVG)):
            code, out = run_main(self.readme)
        self.assertEqual(code, 0, out)
        self.assertIn("2 badge URL(s): 2 passed, 0 failed", out)
        self.assertEqual(out.count("PASS "), 2)

    def test_duplicate_urls_are_checked_once(self) -> None:
        self.readme.write_text(f"![a]({DESK_BADGE}) ![b]({DESK_BADGE})\n", encoding="utf-8")
        with mock.patch.object(check_badges, "fetch", return_value=(200, "image/svg+xml", SVG)):
            code, out = run_main(self.readme)
        self.assertEqual(code, 0, out)
        self.assertIn("1 badge URL(s): 1 passed, 0 failed", out)

    def test_non_svg_content_type_fails(self) -> None:
        with mock.patch.object(
            check_badges, "fetch", return_value=(200, "text/html", b"<svg></svg>")
        ):
            code, out = run_main(self.readme)
        self.assertEqual(code, 1)
        self.assertIn("2 badge URL(s): 0 passed, 2 failed", out)

    def test_body_without_an_svg_element_fails(self) -> None:
        with mock.patch.object(
            check_badges, "fetch", return_value=(200, "image/svg+xml", b"<html>nope</html>")
        ):
            code, out = run_main(self.readme)
        self.assertEqual(code, 1)
        self.assertIn("FAIL ", out)

    def test_non_200_status_fails_even_with_a_valid_svg(self) -> None:
        with mock.patch.object(
            check_badges, "fetch", return_value=(500, "image/svg+xml", SVG)
        ):
            code, out = run_main(self.readme)
        self.assertEqual(code, 1)
        self.assertIn("status=500", out)

    def test_a_network_error_fails_only_that_url(self) -> None:
        with mock.patch.object(
            check_badges,
            "fetch",
            side_effect=[urllib.error.URLError("offline"), (200, "image/svg+xml", SVG)],
        ):
            code, out = run_main(self.readme)
        self.assertEqual(code, 1)
        self.assertIn("FAIL", out)
        self.assertIn("offline", out)
        self.assertIn("2 badge URL(s): 1 passed, 1 failed", out)

    def test_os_error_is_reported_per_url(self) -> None:
        with mock.patch.object(check_badges, "fetch", side_effect=OSError("timed out")):
            code, out = run_main(self.readme)
        self.assertEqual(code, 1)
        self.assertIn("timed out", out)
        self.assertIn("0 passed, 2 failed", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
