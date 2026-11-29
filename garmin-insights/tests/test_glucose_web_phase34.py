"""Web API tests for Phase 3 & Phase 4 glucose/meal/check-in/peak-time endpoints."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from garmin_insights.config import Settings
from garmin_insights.insights import glucose


def _iso(days_ago: int) -> str:
    return (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d")


def _seed_glucose_day(db_path: str, days_ago: int = 3, mg_dl: float = 108.0) -> str:
    """Insert a full day of 15-min CGM readings (plus 2 prior days so readings
    aren't flagged as early_sensor) and return the target YYYY-MM-DD."""
    base_day = (datetime.now() - timedelta(days=days_ago)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    rows = []
    # Start 2 days earlier so the target day is past the 24h early-sensor window.
    start_local = base_day - timedelta(days=2)
    for step in range(3 * 24 * 4):  # 3 days at 15-min intervals
        t_local = start_local + timedelta(minutes=15 * step)
        t_utc = t_local.astimezone(timezone.utc)
        # Mild meal bump around 13:00 on the target day so meal responses are non-zero.
        val = mg_dl
        if t_local.date() == base_day.date() and 12 <= t_local.hour <= 14:
            if t_local.hour == 13 and t_local.minute <= 30:
                val = mg_dl + 45.0
            elif t_local.hour == 13:
                val = mg_dl + 25.0
        rows.append({
            "time": t_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": "nightscout",
            "mg_dl": val,
        })
    glucose.upsert_readings(db_path, rows)
    return base_day.strftime("%Y-%m-%d")


# ==================================================================
# Check-ins API (P3-1)
# ==================================================================

def test_checkins_crud_roundtrip(api_client):
    day = _iso(2)
    ts = f"{day}T14:30"

    r_create = api_client.post("/api/checkins", json={
        "user": "default",
        "checked_at": ts,
        "energy": 4,
        "focus": 4,
        "hunger": 2,
        "mood": 5,
        "note": "steady after lunch",
    })
    assert r_create.status_code == 200
    created = r_create.json()
    cid = created["id"]
    assert created["checkin"]["id"] == cid
    assert created["checkin"]["energy"] == 4
    assert created["checkin"]["note"] == "steady after lunch"

    r_list = api_client.get("/api/checkins", params={"user": "default", "start": day, "end": day})
    assert r_list.status_code == 200
    body = r_list.json()
    assert body["start"] == day
    assert body["end"] == day
    assert len(body["checkins"]) == 1
    assert body["checkins"][0]["id"] == cid

    # Update existing check-in
    r_update = api_client.post("/api/checkins", json={
        "user": "default",
        "id": cid,
        "checked_at": ts,
        "energy": 2,
        "focus": 2,
        "note": "afternoon dip",
    })
    assert r_update.status_code == 200
    assert r_update.json()["checkin"]["energy"] == 2
    assert r_update.json()["checkin"]["note"] == "afternoon dip"

    # Delete check-in
    r_del = api_client.delete(f"/api/checkins/{cid}", params={"user": "default"})
    assert r_del.status_code == 200
    assert r_del.json() == {"deleted": True, "id": cid}

    # Gone from list and second delete is 404
    r_after = api_client.get("/api/checkins", params={"user": "default", "start": day, "end": day})
    assert r_after.json()["checkins"] == []
    assert api_client.delete(f"/api/checkins/{cid}", params={"user": "default"}).status_code == 404


def test_checkins_validation_and_missing_id(api_client):
    day = _iso(2)
    r_bad_energy = api_client.post("/api/checkins", json={
        "user": "default",
        "checked_at": f"{day}T12:00",
        "energy": 6,
    })
    assert r_bad_energy.status_code == 400

    r_bad_ts = api_client.post("/api/checkins", json={
        "user": "default",
        "checked_at": "not-a-timestamp",
        "energy": 3,
    })
    assert r_bad_ts.status_code == 400

    r_missing = api_client.post("/api/checkins", json={
        "user": "default",
        "id": 999999,
        "checked_at": f"{day}T12:00",
        "energy": 3,
    })
    assert r_missing.status_code == 404


def test_checkins_nudge_appears_and_clears_after_checkin(api_client):
    now = datetime.now()
    meal_time = (now - timedelta(minutes=150)).strftime("%Y-%m-%dT%H:%M")

    r_meal = api_client.post("/api/meals", json={
        "user": "default",
        "eaten_at": meal_time,
        "description": "Chicken & rice bowl",
        "carbs_g": 55,
    })
    assert r_meal.status_code == 200
    meal_id = r_meal.json()["id"]

    r_nudge = api_client.get("/api/checkins", params={"user": "default"})
    assert r_nudge.status_code == 200
    nudge = r_nudge.json()["nudge"]
    assert nudge is not None
    assert nudge["meal_id"] == meal_id
    assert nudge["description"] == "Chicken & rice bowl"
    assert 120 <= nudge["minutes_ago"] <= 210

    # Logging a check-in after the meal clears the nudge.
    r_ci = api_client.post("/api/checkins", json={
        "user": "default",
        "checked_at": now.strftime("%Y-%m-%dT%H:%M"),
        "energy": 4,
    })
    assert r_ci.status_code == 200
    r_cleared = api_client.get("/api/checkins", params={"user": "default"})
    assert r_cleared.status_code == 200
    assert r_cleared.json()["nudge"] is None


def test_checkins_multi_user_isolation(two_user_client):
    client, _marks = two_user_client
    day = _iso(2)

    r_post = client.post("/api/checkins", json={
        "user": "alice",
        "checked_at": f"{day}T15:00",
        "energy": 5,
        "note": "alice only",
    })
    assert r_post.status_code == 200
    cid = r_post.json()["id"]

    alice = client.get("/api/checkins", params={"user": "alice", "start": day, "end": day}).json()
    bob = client.get("/api/checkins", params={"user": "bob", "start": day, "end": day}).json()
    assert len(alice["checkins"]) == 1
    assert alice["checkins"][0]["note"] == "alice only"
    assert bob["checkins"] == []

    # Bob cannot delete Alice's check-in.
    assert client.delete(f"/api/checkins/{cid}", params={"user": "bob"}).status_code == 404


# ==================================================================
# Peak Time of Day API (P3-3)
# ==================================================================

def test_peak_time_returns_valid_profile(api_client):
    r = api_client.get("/api/peak-time", params={
        "user": "default",
        "start": _iso(14),
        "end": _iso(1),
    })
    assert r.status_code == 200
    body = r.json()
    assert body["available"] is True
    assert body["days_covered"] >= 1
    assert isinstance(body["signals_used"], list) and len(body["signals_used"]) >= 1
    assert len(body["hours"]) == 18
    assert body["peak_window"] is not None
    assert body["slump_window"] is not None


def test_peak_time_unknown_user_404(api_client):
    r = api_client.get("/api/peak-time", params={"user": "unknown-user"})
    assert r.status_code == 404


# ==================================================================
# Consolidated Glucose & Meal Insights API (P3-5, P4-1..P4-5)
# ==================================================================

def test_glucose_insights_returns_all_five_sections(api_client):
    r = api_client.get("/api/glucose/insights", params={
        "user": "default",
        "start": _iso(30),
        "end": _iso(0),
    })
    assert r.status_code == 200
    body = r.json()
    assert body["units"] == "mmol/L"
    for key in ("late_meals", "suggestions", "sensor_plan", "cycle", "model"):
        assert key in body
        assert isinstance(body[key], dict)
    assert "phases" in body["sensor_plan"]
    assert "suggestions" in body["suggestions"]
    assert "available" in body["model"]


def test_glucose_insights_cycle_is_strictly_sex_gated(two_user_client):
    """Both alice (Female) and bob (Male) have menstrual_cycle rows and CGM
    readings in their DBs; bob must ALWAYS receive cycle.available == False."""
    from garmin_insights.web import app as app_module

    client, _marks = two_user_client
    for uid in ("alice", "bob"):
        db_path = app_module._users.get(uid).agent._repo.db_path
        _seed_glucose_day(db_path, days_ago=3)

    params = {"start": _iso(14), "end": _iso(0)}
    bob = client.get("/api/glucose/insights", params={**params, "user": "bob"}).json()
    alice = client.get("/api/glucose/insights", params={**params, "user": "alice"}).json()

    assert bob["cycle"]["available"] is False
    assert bob["cycle"].get("reason") == "not_applicable"
    assert alice["cycle"]["available"] is True
    assert alice["cycle"]["phases"]


def test_glucose_insights_unknown_user_404(api_client):
    r = api_client.get("/api/glucose/insights", params={"user": "nobody"})
    assert r.status_code == 404


# ==================================================================
# One-tap Experiment Start API (P4-2)
# ==================================================================

def test_experiments_start_creates_meal_experiment_and_conflicts_on_duplicate(api_client):
    from garmin_insights.web import app as app_module

    payload = {
        "user": "default",
        "name": "early-dinner-sleep",
        "hypothesis": "Finishing dinner before 19:30 improves deep sleep.",
        "behavior": "last_meal_before:19:30",
        "metric": "deepSleepSeconds",
        "expected_direction": "increase",
        "lag_days": 1,
        "min_days_per_arm": 5,
        "source": "meals",
    }
    r1 = api_client.post("/api/experiments/start", json=payload)
    assert r1.status_code == 200
    body = r1.json()
    assert isinstance(body["id"], int)
    assert body["name"] == "early-dinner-sleep"
    assert body["status"] == "active"
    assert body["source"] == "meals"

    # Persisted with source="meals" in MemoryStore
    stored = app_module._users.get("default").agent._memory.get_experiment("early-dinner-sleep")
    assert stored is not None
    assert stored["source"] == "meals"
    assert stored["behavior"] == "last_meal_before:19:30"

    # Duplicate name -> 409 Conflict
    r2 = api_client.post("/api/experiments/start", json=payload)
    assert r2.status_code == 409


@pytest.mark.parametrize("overrides", [
    {"expected_direction": "sideways"},
    {"source": "wearable"},
    {"name": "   "},
    {"lag_days": -1},
])
def test_experiments_start_rejects_invalid_input(api_client, overrides):
    base = {
        "user": "default",
        "name": "valid-exp",
        "hypothesis": "Test hypothesis",
        "behavior": "tag:walked after",
        "metric": "glucose_cv_pct",
        "expected_direction": "decrease",
        "lag_days": 0,
        "min_days_per_arm": 5,
        "source": "meals",
    }
    base.update(overrides)
    r = api_client.post("/api/experiments/start", json=base)
    assert r.status_code == 400


# ==================================================================
# Glucose display units at API edge (P3-9)
# ==================================================================

def test_units_default_mmol_on_health_glucose_and_meals(api_client):
    health = api_client.get("/api/health", params={"user": "default"}).json()
    assert health["user"]["glucose_units"] == "mmol/L"

    g = api_client.get("/api/glucose", params={"user": "default"}).json()
    assert g["units"] == "mmol/L"

    m = api_client.get("/api/meals", params={"user": "default"}).json()
    assert m["units"] == "mmol/L"


def test_units_mgdl_converted_on_health_glucose_meals_and_insights(
    sample_db, monkeypatch
):
    """When a user has GLUCOSE_UNITS=mgdl, /api/health, /api/glucose, /api/meals,
    and /api/glucose/insights expose units == 'mg/dL' and converted values."""
    from fastapi.testclient import TestClient

    from garmin_insights.insights.overnight import OvernightService
    from garmin_insights.web import app as app_module
    from garmin_insights.web.lifestyle_viz import LifestyleService
    from garmin_insights.web.sessions import SessionManager
    from garmin_insights.web.user_context import UserBundle
    from garmin_insights.web.visualizations import VisualizationService
    from tests.conftest import _StubAgent, _noop_lifespan

    monkeypatch.setenv("GLUCOSE_UNITS", "mgdl")
    settings = Settings(
        sqlite_db_path=sample_db,
        display_name="US User",
        garminconnect_email="us@example.com",
        biological_sex="Male",
    )
    assert settings.normalised_glucose_units == "mgdl"

    day = _seed_glucose_day(sample_db, days_ago=3, mg_dl=108.0)

    bundle = UserBundle(
        user_id="default",
        agent=_StubAgent(settings),
        viz=VisualizationService(sample_db),
        lifestyle=LifestyleService(sample_db),
        overnight=OvernightService(sample_db),
    )

    class _Pool:
        user_ids = ["default"]
        def has_user(self, uid): return uid == "default"
        def get(self, uid): return bundle
        def list_users(self): return [{"id": "default", "db_path": sample_db}]
        def close(self): return None

    monkeypatch.setattr(app_module, "_users", _Pool(), raising=False)
    monkeypatch.setattr(app_module, "_sessions", SessionManager(ttl_seconds=60, max_sessions=8), raising=False)
    monkeypatch.setattr(app_module.app.router, "lifespan_context", _noop_lifespan)

    with TestClient(app_module.app) as client:
        # 1. /api/health exposes glucose_units
        h = client.get("/api/health", params={"user": "default"})
        assert h.status_code == 200
        assert h.json()["user"]["glucose_units"] == "mg/dL"

        # 2. /api/glucose converts summary to mg/dL
        g = client.get("/api/glucose", params={"user": "default", "start": day, "end": day})
        assert g.status_code == 200
        g_body = g.json()
        assert g_body["available"] is True
        assert g_body["units"] == "mg/dL"
        assert g_body["tight_range"] == [70.0, 140.0]
        assert g_body["window"]["mean_mgdl"] > 90
        assert g_body["series"][0]["v"] > 90

        # 3. /api/meals converts meal responses to mg/dL
        r_save = client.post("/api/meals", json={
            "user": "default",
            "eaten_at": f"{day}T12:30",
            "description": "Pasta lunch",
            "carbs_g": 65,
        })
        assert r_save.status_code == 200

        m = client.get("/api/meals", params={"user": "default", "start": day, "end": day})
        assert m.status_code == 200
        m_body = m.json()
        assert m_body["units"] == "mg/dL"
        assert len(m_body["meals"]) == 1
        resp = m_body["meals"][0]["response"]
        assert "rise_mgdl" in resp
        assert resp["peak_mgdl"] > 120

        # 4. /api/glucose/insights reports mg/dL and male sex gate
        ins = client.get("/api/glucose/insights", params={"user": "default", "start": day, "end": day})
        assert ins.status_code == 200
        ins_body = ins.json()
        assert ins_body["units"] == "mg/dL"
        assert ins_body["cycle"]["available"] is False
