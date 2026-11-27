"""Energy / focus / hunger / mood check-ins: CRUD, validation, daily metrics, meal nudge."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from garmin_insights.insights import checkins, meals, overnight


@pytest.fixture(autouse=True)
def _utc_zone(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    overnight._system_zone.cache_clear()
    yield
    overnight._system_zone.cache_clear()


# ---------------------------------------------------------------------------
# CRUD & validation
# ---------------------------------------------------------------------------
def test_save_get_update_delete(tmp_path):
    db = str(tmp_path / "c.db")
    cid = checkins.save_checkin(
        db,
        {
            "checked_at": "2026-11-03T14:30:45",
            "energy": 4,
            "focus": 5,
            "hunger": 2,
            "mood": 4,
            "note": "  feeling sharp  ",
        },
    )
    got = checkins.get_checkin(db, cid)
    assert got is not None
    assert got["checked_at"] == "2026-11-03T14:30"
    assert got["date"] == "2026-11-03"
    assert got["energy"] == 4
    assert got["focus"] == 5
    assert got["hunger"] == 2
    assert got["mood"] == 4
    assert got["note"] == "feeling sharp"

    checkins.save_checkin(
        db, {"checked_at": "2026-11-03T15:00", "energy": 2}, cid
    )
    updated = checkins.get_checkin(db, cid)
    assert updated["checked_at"] == "2026-11-03T15:00"
    assert updated["energy"] == 2
    assert "focus" not in updated
    assert "note" not in updated

    assert checkins.delete_checkin(db, cid) is True
    assert checkins.delete_checkin(db, cid) is False
    assert checkins.get_checkin(db, cid) is None


def test_get_checkins_range_and_ordering(tmp_path):
    db = str(tmp_path / "c.db")
    checkins.save_checkin(db, {"checked_at": "2026-11-04T09:00", "energy": 5})
    checkins.save_checkin(db, {"checked_at": "2026-11-02T16:00", "energy": 2})
    checkins.save_checkin(db, {"checked_at": "2026-11-02T10:00", "energy": 4})
    checkins.save_checkin(db, {"checked_at": "2026-11-01T10:00", "energy": 3})

    rows = checkins.get_checkins(db, "2026-11-02", "2026-11-03")
    assert [r["checked_at"] for r in rows] == ["2026-11-02T10:00", "2026-11-02T16:00"]
    assert [r["energy"] for r in rows] == [4, 2]


def test_normalise_checked_at_and_note_trim(tmp_path):
    db = str(tmp_path / "c.db")
    assert checkins.normalise_checked_at("2026-11-03T08:15:59") == "2026-11-03T08:15"
    assert checkins.normalise_checked_at("2026-11-03T08:15:00+00:00") == "2026-11-03T08:15"

    long_note = "x" * 700
    cid = checkins.save_checkin(
        db, {"checked_at": "2026-11-03T08:15", "energy": "3", "note": long_note}
    )
    got = checkins.get_checkin(db, cid)
    assert got["energy"] == 3
    assert len(got["note"]) == 500


def test_validation_rejects_invalid_inputs(tmp_path):
    db = str(tmp_path / "c.db")
    with pytest.raises(ValueError):
        checkins.save_checkin(db, {"checked_at": "not-a-date", "energy": 3})
    with pytest.raises(ValueError):
        checkins.save_checkin(db, {"checked_at": "2026-11-03T12:00"})
    for bad in (0, 6, -1, 3.5, True, False, "high"):
        with pytest.raises(ValueError):
            checkins.save_checkin(db, {"checked_at": "2026-11-03T12:00", "energy": bad})
    for field in ("focus", "hunger", "mood"):
        with pytest.raises(ValueError):
            checkins.save_checkin(
                db, {"checked_at": "2026-11-03T12:00", "energy": 3, field: 6}
            )
    with pytest.raises(KeyError):
        checkins.save_checkin(
            db, {"checked_at": "2026-11-03T12:00", "energy": 3}, checkin_id=999
        )


# ---------------------------------------------------------------------------
# Daily metrics
# ---------------------------------------------------------------------------
def test_daily_checkin_metrics_and_afternoon_window(tmp_path):
    db = str(tmp_path / "c.db")
    # Day 1: morning (09:00 -> 5), afternoon (12:00 -> 2, 17:59 -> 4), evening (18:00 -> 3)
    checkins.save_checkin(db, {"checked_at": "2026-11-03T09:00", "energy": 5})
    checkins.save_checkin(db, {"checked_at": "2026-11-03T12:00", "energy": 2})
    checkins.save_checkin(db, {"checked_at": "2026-11-03T17:59", "energy": 4})
    checkins.save_checkin(db, {"checked_at": "2026-11-03T18:00", "energy": 3})
    # Day 2: only morning (11:59) and evening (19:00) -> no afternoon_energy
    checkins.save_checkin(db, {"checked_at": "2026-11-04T11:59", "energy": 4})
    checkins.save_checkin(db, {"checked_at": "2026-11-04T19:00", "energy": 2})

    metrics = checkins.daily_checkin_metrics(db, "2026-11-03", "2026-11-04")
    assert metrics["2026-11-03"] == {
        "checkin_energy_mean": 3.5,
        "afternoon_energy": 3.0,
        "checkins_logged": 4,
    }
    assert metrics["2026-11-04"] == {
        "checkin_energy_mean": 3.0,
        "checkins_logged": 2,
    }
    assert "afternoon_energy" not in metrics["2026-11-04"]
    assert checkins.SUMMARY_KEYS == ("checkin_energy_mean", "afternoon_energy")


# ---------------------------------------------------------------------------
# Pending meal nudge
# ---------------------------------------------------------------------------
def test_pending_meal_nudge_handles_missing_meals_table(tmp_path):
    db = str(tmp_path / "empty.db")
    assert checkins.pending_meal_nudge(db, now=datetime(2026, 11, 3, 15, 0)) is None


def test_pending_meal_nudge_window_and_suppression(tmp_path):
    db = str(tmp_path / "nudge.db")
    mid = meals.save_meal(db, {"eaten_at": "2026-11-03T12:00", "description": "Ramen"})

    # Too early (119 min)
    assert checkins.pending_meal_nudge(db, now=datetime(2026, 11, 3, 13, 59)) is None

    # Exact lower bound (120 min)
    nudge = checkins.pending_meal_nudge(db, now=datetime(2026, 11, 3, 14, 0))
    assert nudge == {
        "meal_id": mid,
        "description": "Ramen",
        "eaten_at": "2026-11-03T12:00",
        "minutes_ago": 120,
    }

    # Mid-window (150 min) with tz-aware now
    nudge_mid = checkins.pending_meal_nudge(
        db, now=datetime(2026, 11, 3, 14, 30, tzinfo=timezone.utc)
    )
    assert nudge_mid is not None and nudge_mid["minutes_ago"] == 150

    # Exact upper bound (210 min)
    nudge_hi = checkins.pending_meal_nudge(db, now=datetime(2026, 11, 3, 15, 30))
    assert nudge_hi is not None and nudge_hi["minutes_ago"] == 210

    # Too late (211 min)
    assert checkins.pending_meal_nudge(db, now=datetime(2026, 11, 3, 15, 31)) is None

    # Check-in BEFORE the meal does NOT suppress the nudge
    checkins.save_checkin(db, {"checked_at": "2026-11-03T11:30", "energy": 4})
    assert checkins.pending_meal_nudge(db, now=datetime(2026, 11, 3, 14, 30)) is not None

    # Check-in AFTER the meal suppresses the nudge
    checkins.save_checkin(db, {"checked_at": "2026-11-03T14:15", "energy": 3})
    assert checkins.pending_meal_nudge(db, now=datetime(2026, 11, 3, 14, 30)) is None
