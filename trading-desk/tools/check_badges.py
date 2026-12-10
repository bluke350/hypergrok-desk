#!/usr/bin/env python3
"""Check that badge URLs in a Markdown file return valid SVG images."""

from __future__ import annotations

import argparse
import re
import urllib.error
import urllib.request
from pathlib import Path

BADGE_URL = re.compile(r"https://github\.com/[^\s)]+/badge\.svg(?:\?[^\s)]*)?")
TIMEOUT = 20
MAX_BYTES = 64 * 1024


def fetch(url: str) -> tuple[int, str, bytes]:
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "image/svg+xml",
            "User-Agent": "hypergrok-desk-badge-check",
        },
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return (
            response.status,
            response.headers.get("Content-Type", ""),
            response.read(MAX_BYTES),
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("readme", nargs="?", default="trading-desk/README.md")
    args = parser.parse_args(argv)
    text = Path(args.readme).read_text(encoding="utf-8")
    urls = sorted(set(BADGE_URL.findall(text)))
    if not urls:
        print(f"FAIL: no badge URLs found in {args.readme}")
        return 1

    failed = 0
    for url in urls:
        try:
            status, content_type, body = fetch(url)
        except (OSError, urllib.error.URLError) as exc:
            print(f"FAIL {url}: {exc}")
            failed += 1
            continue
        is_svg = content_type.lower().startswith("image/svg") and b"<svg" in body.lower()
        ok = status == 200 and is_svg
        print(
            f"{'PASS' if ok else 'FAIL'} {url} "
            f"status={status} type={content_type!r} bytes={len(body)}"
        )
        if not ok:
            failed += 1
    print(f"{len(urls)} badge URL(s): {len(urls) - failed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
