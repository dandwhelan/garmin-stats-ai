"""Supplement log: storage, daily summary / lifestyle merge, the
journal-active gate split, and the API."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from garmin_insights.insights import supplements


def test_save_normalises_names_and_collapses_duplicates(tmp_path):
    db = str(tmp_path / "s.db")
    ids = supplements.save_supplements(db, ["creatine", "vitamin D", "Creatine", " magnesium  "], "2026-11-29T07:40")
    assert len(ids) == 3
    rows = supplements.get_supplements(db, "2026-11-29", "2026-11-29")
    assert [r["name"] for r in rows] == ["Creatine", "Vitamin D", "Magnesium"]
    assert {r["taken_at"] for r in rows} == {"2026-11-29T07:40"}


def test_save_validates(tmp_path):
    db = str(tmp_path / "s.db")
    with pytest.raises(ValueError):
        supplements.save_supplements(db, [], "2026-11-29T07:40")
    with pytest.raises(ValueError):
        supplements.save_supplements(db, ["  "], "2026-11-29T07:40")
    with pytest.raises(ValueError):
        supplements.save_supplements(db, ["Creatine"], "this morning")


def test_delete(tmp_path):
    db = str(tmp_path / "s.db")
    (sid,) = supplements.save_supplements(db, ["Magnesium"], "2026-11-29T22:00")
    assert supplements.delete_supplement(db, sid) is True
    assert supplements.get_supplement(db, sid) is None
    assert supplements.delete_supplement(db, sid) is False


def test_daily_supplements_shape(tmp_path):
    db = str(tmp_path / "s.db")
    supplements.save_supplements(db, ["Creatine", "Vitamin D"], "2026-11-29T07:40")
    supplements.save_supplements(db, ["Creatine"], "2026-11-29T15:00")  # second dose
    supplements.save_supplements(db, ["Magnesium"], "2026-11-29T22:00")
    day = supplements.daily_supplements(db, "2026-11-29", "2026-11-29")["2026-11-29"]
    assert day["names"] == ["Creatine", "Magnesium", "Vitamin D"]
    assert day["lifestyle"]["Supplement: Creatine"] == {"status": 1, "value": 2.0}
    assert day["lifestyle"]["Supplement: Magnesium"] == {"status": 1, "value": 1.0}


def test_supplements_merge_into_daily_summary(sample_db, sample_settings):
    from garmin_insights.db.cache import CacheBuilder
    from garmin_insights.db.memory import MemoryStore
    from garmin_insights.db.sqlite_repo import SqliteRepo

    day = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d")
    supplements.save_supplements(sample_db, ["Magnesium"], f"{day}T22:00")
    repo = SqliteRepo(sample_settings)
    memory = MemoryStore(sample_settings)
    CacheBuilder(repo, memory).build_range(day, day, force=True)
    s = memory.get_daily_summary(day)
    assert s["supplements"] == "Magnesium"
    assert s["lifestyle"]["Supplement: Magnesium"]["status"] == 1


def test_supplement_days_do_not_mark_garmin_journal_active():
    """A supplement-only day must not turn an unlogged Garmin behaviour into a
    "no" (and Garmin logging must not do the same to supplements)."""
    import types

    from garmin_insights.tools.analysis_tools import AnalysisEngine

    days = [(datetime.now() - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(40, 0, -1)]
    summaries = []
    for i, d in enumerate(days):
        lifestyle = {}
        if i < 12 and i % 2 == 0:  # Garmin journal used only in the first 12 days
            lifestyle["Alcohol"] = {"status": 1, "value": 1.0}
        if i >= 20:  # supplements logged only in the last 20 days
            lifestyle["Supplement: Magnesium"] = {"status": 1, "value": 1.0}
        summaries.append({"date": d, "sleepScore": 70 + (i % 7), "is_complete": True, "lifestyle": lifestyle})
    memory = types.SimpleNamespace(get_daily_summaries_range=lambda s, e: summaries)
    engine = AnalysisEngine(memory)
    res = engine.compare_metric_with_behavior("Alcohol", "sleepScore", days=60)
    # Without the split, the 20 supplement-only days (all far from any Alcohol
    # log) would pile into the "no alcohol" arm.
    assert res is not None and res.n_with + res.n_without <= 16


def test_supplements_api_roundtrip(api_client):
    today = datetime.now().strftime("%Y-%m-%d")
    r = api_client.post("/api/supplements", json={
        "user": "default", "names": ["Creatine", "Vitamin D"], "taken_at": f"{today}T07:40"})
    assert r.status_code == 200, r.text
    ids = r.json()["ids"]
    listing = api_client.get(f"/api/supplements?user=default&start={today}&end={today}").json()
    assert [x["name"] for x in listing["supplements"]] == ["Creatine", "Vitamin D"]
    default_window = api_client.get("/api/supplements?user=default").json()
    assert default_window["start"] == default_window["end"] == today
    dash = api_client.get(f"/api/dashboard?user=default&start={today}&end={today}").json()
    s = next(x for x in dash["summaries"] if x["date"] == today)
    assert s["supplements"] == "Creatine, Vitamin D"
    assert api_client.delete(f"/api/supplements/{ids[0]}?user=default").json()["deleted"] is True
    assert api_client.delete(f"/api/supplements/{ids[0]}?user=default").status_code == 404
    assert api_client.post("/api/supplements", json={
        "user": "default", "names": [], "taken_at": f"{today}T07:40"}).status_code == 400
