"""Third-party scripts are pinned by Subresource Integrity, so a tampered CDN
copy is refused by the browser instead of running against health data."""

from __future__ import annotations

import re
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "src" / "garmin_insights" / "web" / "static"


def _external_tags(html: str) -> list[str]:
    scripts = re.findall(r'<script\b[^>]*\bsrc="https?://[^"]+"[^>]*>', html)
    # Code-bearing stylesheets only; the Google Fonts CSS varies by browser,
    # so it cannot carry a fixed hash.
    sheets = [t for t in re.findall(r'<link\b[^>]*rel="stylesheet"[^>]*>', html)
              if re.search(r'href="https?://', t) and "fonts.googleapis.com" not in t]
    return scripts + sheets


def test_every_cdn_asset_carries_an_integrity_hash():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    tags = _external_tags(html)
    assert len(tags) >= 5  # leaflet css + js, chart.js, marked, dompurify
    for tag in tags:
        assert re.search(r'\bintegrity="sha(256|384|512)-[A-Za-z0-9+/=]{40,}"', tag), tag
        assert "crossorigin=" in tag, tag


def test_cdn_urls_are_version_pinned():
    # An unpinned URL (no @x.y.z) would change under the hash and break the page.
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for tag in _external_tags(html):
        url = re.search(r'(?:src|href)="(https?://[^"]+)"', tag).group(1)
        assert re.search(r"@\d+\.\d+\.\d+/", url), url
