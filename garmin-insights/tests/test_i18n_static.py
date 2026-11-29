"""zh-CN interface wiring: i18n.js must load before app.js (app.js reads
<html lang> and the Chart.js label plugin must be registered before any chart
is built), and the language is chosen in the head before first paint."""

from __future__ import annotations

import re
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "src" / "garmin_insights" / "web" / "static"


def test_i18n_loads_before_app_js():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    i18n = html.index('src="/static/i18n.js')
    app = html.index('src="/static/app.js')
    assert i18n < app
    assert html.index("chart.umd.min.js") < i18n


def test_language_chosen_in_head_and_toggle_present():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    head = html[: html.index("</head>")]
    assert "garmin-lang" in head and "documentElement.lang" in head
    assert 'id="lang-btn"' in html


def test_catalogue_has_no_duplicate_keys():
    src = (STATIC / "i18n.js").read_text(encoding="utf-8")
    block = src[src.index("const ZH = {"): src.index("};", src.index("const ZH = {"))]
    keys = re.findall(r"""(?:^|[\s,{])(['"])((?:\\.|(?!\1).)+)\1\s*:""", block)
    names = [k for _, k in keys]
    dupes = {k for k in names if names.count(k) > 1}
    assert not dupes, f"duplicate catalogue keys: {sorted(dupes)}"


def test_i18n_served(api_client):
    r = api_client.get("/static/i18n.js")
    assert r.status_code == 200 and "zh-CN" in r.text
