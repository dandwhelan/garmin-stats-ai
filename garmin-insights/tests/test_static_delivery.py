"""Page delivery: gzip, content-hashed asset URLs, long cache on versioned files."""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta, timezone

from garmin_insights.insights import glucose

_REF = re.compile(r'/static/[\w./-]+\?v=[^"\']*')


def test_index_assets_are_content_hashed_and_long_cached(api_client):
    r = api_client.get("/", headers={"Accept-Encoding": "gzip"})
    assert r.status_code == 200
    assert r.headers.get("content-encoding") == "gzip"
    assert r.headers.get("cache-control") == "no-cache"
    refs = _REF.findall(r.text)
    assert {u.split("?")[0] for u in refs} >= {"/static/app.js", "/static/style.css"}
    for url in refs:
        assert re.search(r"\?v=[0-9a-f]{12}$", url), url
        s = api_client.get(url, headers={"Accept-Encoding": "gzip"})
        assert s.status_code == 200
        assert s.headers.get("cache-control") == "public, max-age=31536000, immutable"
        assert s.headers.get("content-encoding") == "gzip"


def test_unversioned_static_is_not_long_cached(api_client):
    r = api_client.get("/static/app.js")
    assert r.status_code == 200
    assert "immutable" not in (r.headers.get("cache-control") or "")


def _insert(db_path, when, mg_dl):
    con = sqlite3.connect(db_path)
    con.execute(
        "CREATE TABLE IF NOT EXISTS glucose_readings (time TEXT, source TEXT, mg_dl REAL, "
        "trend TEXT, device TEXT, sensor_id TEXT, record_type TEXT, PRIMARY KEY (time, source))"
    )
    con.execute(
        "INSERT OR REPLACE INTO glucose_readings (time, source, mg_dl, sensor_id, record_type) "
        "VALUES (?, 'nightscout', ?, 'S1', 'cgm')",
        (when.strftime("%Y-%m-%dT%H:%M:%SZ"), mg_dl),
    )
    con.commit()
    con.close()


def test_flagged_cache_sees_new_and_corrected_readings(tmp_path):
    db = str(tmp_path / "g.db")
    # Anchored to 08:00 local three days ago: the five hours of readings (and
    # the one added at +301 min) must all fall on one local day. Starting from
    # "now" made this fail whenever the suite ran in the evening.
    base = (datetime.now().astimezone().replace(hour=8, minute=0, second=0, microsecond=0)
            - timedelta(days=3)).astimezone(timezone.utc)
    for i in range(60):
        _insert(db, base + timedelta(minutes=5 * i), 100)
    day = (base + timedelta(hours=2)).astimezone().strftime("%Y-%m-%d")
    first = glucose.load_flagged(db, day, day)
    assert len(first) > 0

    first["mg_dl"] = -1  # a caller mutating its frame must not poison the cache
    assert (glucose.load_flagged(db, day, day)["mg_dl"] == 100).all()

    _insert(db, base + timedelta(minutes=5), 150)  # corrected value, same row count
    assert 150 in set(glucose.load_flagged(db, day, day)["mg_dl"])

    _insert(db, base + timedelta(minutes=301), 120)  # new reading
    assert len(glucose.load_flagged(db, day, day)) == len(first) + 1
