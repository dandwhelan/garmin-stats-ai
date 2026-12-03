"""Tests for Phase 4 core engine: suggestions, meal-based experiment resolver,
14-day sensor planner, per-user Ridge meal predictor, and cycle-phase glucose context."""

from __future__ import annotations

import functools
import json
import math
import sqlite3
import types
from datetime import datetime, timedelta, timezone

import pytest

from garmin_insights.db.memory import MemoryStore
from garmin_insights.insights import glucose, meals, overnight, suggestions
from garmin_insights.tools.analysis_tools import AnalysisEngine


@pytest.fixture(autouse=True)
def _utc_zone(monkeypatch):
    """Pin local time to UTC so local-day keys equal UTC dates."""
    monkeypatch.setenv("TZ", "UTC")
    overnight._system_zone.cache_clear()
    yield
    overnight._system_zone.cache_clear()


def _init_memory(db_path: str) -> MemoryStore:
    store = MemoryStore(types.SimpleNamespace(sqlite_db_path=db_path))
    store.initialise_schema()
    return store


def _seed_day_curve(
    db_path: str,
    start_dt: datetime,
    days: int,
    spikes: list[tuple[datetime, float, float]],
    base_mmol: float = 5.0,
    step_min: int = 5,
    sensor_id: str = "S1",
) -> None:
    """Seed CGM readings across ``days`` starting at ``start_dt`` (UTC).

    ``spikes`` is a list of ``(meal_dt_utc, rise_amp_mmol, dip_amp_mmol)``.
    """
    rows = []
    n = days * 24 * 60 // step_min
    for i in range(n):
        t = start_dt + timedelta(minutes=i * step_min)
        v = base_mmol
        for m0, amp, dip in spikes:
            x = (t - m0).total_seconds() / 60.0
            if 0 <= x <= 120 and amp:
                v += amp * math.exp(-((x - 45.0) ** 2) / (2 * 20.0 ** 2))
            if 120 < x <= 210 and dip:
                v -= dip * math.exp(-((x - 160.0) ** 2) / (2 * 20.0 ** 2))
        rows.append({
            "time": t.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": "nightscout",
            "mg_dl": round(max(2.5, v) * glucose.MGDL_PER_MMOL, 1),
            "sensor_id": sensor_id,
        })
    glucose.upsert_readings(db_path, rows)


def _log_meal(db_path: str, when: datetime, desc: str, **kw) -> int:
    return meals.save_meal(
        db_path,
        {"eaten_at": when.strftime("%Y-%m-%dT%H:%M"), "description": desc, **kw},
    )


# ---------------------------------------------------------------------------
# P4-1: generate_suggestions
# ---------------------------------------------------------------------------
def test_generate_suggestions_ranks_hypotheses_with_protocols(tmp_path):
    db = str(tmp_path / "sug.db")
    mem = _init_memory(db)

    # 10 days starting 2026-11-01 (day 1 = warmup, days 2..9 = clean data)
    start_dt = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
    spikes: list[tuple[datetime, float, float]] = []

    for d in range(1, 9):
        day = datetime(2026, 11, 1 + d, tzinfo=timezone.utc)
        day_str = day.strftime("%Y-%m-%d")
        next_day_str = (day + timedelta(days=1)).strftime("%Y-%m-%d")

        # Alternate high-carb lunch (big rise + dip) vs lower-carb lunch (flat)
        if d % 2 == 1:
            lunch_t = day.replace(hour=12, minute=0)
            _log_meal(db, lunch_t, "Pasta bowl", carbs_g=75, fibre_g=2, protein_g=14)
            spikes.append((lunch_t, 3.2, 0.9))
            # Late dinner (>=20:00) -> worse next-night deep sleep
            din_t = day.replace(hour=20, minute=30)
            _log_meal(db, din_t, "Late curry", carbs_g=60, fibre_g=3, protein_g=22)
            spikes.append((din_t, 2.6, 0.5))
            mem.upsert_daily_summary(
                next_day_str,
                {"deepSleepSeconds": 3200 + d * 30, "avgOvernightHrv": 48 + d, "is_complete": True},
                {},
            )
        else:
            lunch_t = day.replace(hour=12, minute=0)
            _log_meal(db, lunch_t, "Pasta bowl walked", carbs_g=72, fibre_g=10, protein_g=25, tags=["walked after"])
            spikes.append((lunch_t, 1.1, 0.0))
            # Early dinner (<19:30) -> much better next-night deep sleep
            din_t = day.replace(hour=18, minute=30)
            _log_meal(db, din_t, "Salmon salad", carbs_g=25, fibre_g=9, protein_g=35)
            spikes.append((din_t, 0.8, 0.0))
            mem.upsert_daily_summary(
                next_day_str,
                {"deepSleepSeconds": 6800 + d * 30, "avgOvernightHrv": 66 + d, "is_complete": True},
                {},
            )

        # Breakfast comparison: odd days carb-heavy, even days high-protein
        bfast_t = day.replace(hour=7, minute=30)
        if d % 2 == 1:
            _log_meal(db, bfast_t, "Croissant", carbs_g=55, protein_g=8, fibre_g=2)
            spikes.append((bfast_t, 2.9, 0.6))
        else:
            _log_meal(db, bfast_t, "Eggs & Greek yogurt", carbs_g=15, protein_g=30, fibre_g=4)
            spikes.append((bfast_t, 0.9, 0.0))

    _seed_day_curve(db, start_dt, days=10, spikes=spikes)

    # Check sensor urgency boost (today = Nov 9 -> day 9 of 14 -> 5 days left -> urgency > 1.0)
    out = suggestions.generate_suggestions(
        db, "2026-11-01", "2026-11-09", today="2026-11-09"
    )
    assert out["available"] is True
    assert out["sensor_days_left"] == 5
    sugs = out["suggestions"]
    assert len(sugs) >= 4

    ids = {s["id"] for s in sugs}
    assert "late_dinner_sleep" in ids
    assert "high_carb_meal_dip" in ids
    assert "post_meal_walk" in ids
    assert "high_dip_or_spike_food" in ids
    assert "breakfast_composition" in ids
    assert "higher_fibre_blunting" in ids

    # Sorted descending by score
    scores = [s["score"] for s in sugs]
    assert scores == sorted(scores, reverse=True)

    # Validate required schema on every suggestion
    for s in sugs:
        assert set(s.keys()) >= {"id", "title", "statement", "evidence", "score", "protocol"}
        assert set(s["evidence"].keys()) >= {"n_arm_a", "n_arm_b", "effect", "p_value", "summary"}
        proto = s["protocol"]
        assert set(proto.keys()) >= {
            "name", "hypothesis", "behavior", "source", "arms",
            "days", "metric", "expected_direction", "lag_days",
        }
        assert proto["source"] == "meals"

    by_id = {s["id"]: s for s in sugs}
    assert by_id["late_dinner_sleep"]["protocol"]["behavior"] == "last_meal_before:19:30"
    assert by_id["late_dinner_sleep"]["protocol"]["lag_days"] == 1
    assert by_id["post_meal_walk"]["protocol"]["behavior"] == "tag:walked after"
    assert by_id["post_meal_walk"]["protocol"]["lag_days"] == 0
    assert by_id["high_carb_meal_dip"]["protocol"]["behavior"] == "carbs_under:50"
    assert by_id["breakfast_composition"]["protocol"]["behavior"] == "breakfast_high_protein"
    assert by_id["higher_fibre_blunting"]["protocol"]["behavior"] == "fibre_at_least:8"
    assert by_id["high_dip_or_spike_food"]["protocol"]["behavior"].startswith("swap:")

    # Compare urgency multiplier against inactive sensor (far future today)
    out_no_sensor = suggestions.generate_suggestions(
        db, "2026-11-01", "2026-11-09", today="2026-12-15"
    )
    assert out_no_sensor["sensor_days_left"] is None
    assert out["suggestions"][0]["score"] > out_no_sensor["suggestions"][0]["score"]


def test_generate_suggestions_empty_db(tmp_path):
    db = str(tmp_path / "empty.db")
    out = suggestions.generate_suggestions(db, "2026-11-01", "2026-11-10", today="2026-11-10")
    assert out["available"] is False
    assert out["suggestions"] == []


def test_generate_suggestions_activity_walk_overnight_cache_and_checkins(tmp_path):
    db = str(tmp_path / "aux.db")
    start_dt = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
    spikes: list[tuple[datetime, float, float]] = []
    act_rows = []
    overnight_rows = []
    checkin_rows = []

    for d in range(1, 7):
        day = start_dt + timedelta(days=d)
        nxt = (day + timedelta(days=1)).strftime("%Y-%m-%d")
        lunch_t = day.replace(hour=12, minute=0)
        if d <= 3:
            _log_meal(db, lunch_t, "Bagel", carbs_g=60)
            spikes.append((lunch_t, 3.1, 0.8))
            checked_at = (lunch_t + timedelta(minutes=150)).strftime("%Y-%m-%dT%H:%M")
            checkin_rows.append((checked_at, day.strftime("%Y-%m-%d"), 2))
            _log_meal(db, day.replace(hour=21, minute=0), "Late snack", carbs_g=30)
            overnight_rows.append((nxt, 100, json.dumps({"hr_dip_pct": 6.0 + d * 0.2})))
        else:
            _log_meal(db, lunch_t, "Rice bowl", carbs_g=58)
            spikes.append((lunch_t, 1.0, 0.0))
            checked_at = (lunch_t + timedelta(minutes=150)).strftime("%Y-%m-%dT%H:%M")
            checkin_rows.append((checked_at, day.strftime("%Y-%m-%d"), 5))
            # Recorded walking activity 20 min after lunch (no tag needed)
            walk_t = (lunch_t + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
            act_rows.append((d, walk_t, "walking", 1200))
            _log_meal(db, day.replace(hour=18, minute=30), "Early soup", carbs_g=30)
            overnight_rows.append((nxt, 100, json.dumps({"hr_dip_pct": 14.0 + d * 0.2})))

    _seed_day_curve(db, start_dt, days=8, spikes=spikes, step_min=15)

    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE activity_summary (activity_id INTEGER PRIMARY KEY, time TEXT, activity_type TEXT, elapsed_duration REAL)"
    )
    conn.executemany("INSERT INTO activity_summary VALUES (?,?,?,?)", act_rows)
    conn.execute(
        "CREATE TABLE overnight_cache (night_of TEXT PRIMARY KEY, samples INTEGER, metrics_json TEXT)"
    )
    conn.executemany("INSERT INTO overnight_cache VALUES (?,?,?)", overnight_rows)
    conn.execute(
        "CREATE TABLE checkins (id INTEGER PRIMARY KEY AUTOINCREMENT, checked_at TEXT NOT NULL, date TEXT NOT NULL, energy INTEGER NOT NULL)"
    )
    conn.executemany("INSERT INTO checkins (checked_at, date, energy) VALUES (?,?,?)", checkin_rows)
    conn.commit()
    conn.close()

    out = suggestions.generate_suggestions(db, "2026-11-01", "2026-11-07", today="2026-11-07")
    by_id = {s["id"]: s for s in out["suggestions"]}
    assert "post_meal_walk" in by_id
    assert "late_dinner_sleep" in by_id
    assert by_id["late_dinner_sleep"]["protocol"]["metric"] == "hr_dip_pct"
    assert "high_dip_or_spike_food" in by_id
    assert "check-in energy" in by_id["high_dip_or_spike_food"]["statement"].lower()


# ---------------------------------------------------------------------------
# P4-2: resolve_meal_behavior_dates + AnalysisEngine.evaluate_experiment
# ---------------------------------------------------------------------------
def test_resolve_meal_behavior_dates_all_specs(tmp_path):
    db = str(tmp_path / "res.db")
    # Day 1: early dinner, high-protein breakfast, walked after, low carbs, high fibre, no pasta
    _log_meal(db, datetime(2026, 11, 1, 8, 0), "Eggs", carbs_g=10, protein_g=28, fibre_g=2)
    _log_meal(db, datetime(2026, 11, 1, 18, 45), "Lentil soup", carbs_g=35, protein_g=18, fibre_g=10, tags=["walked after"])
    # Day 2: late dinner, carb breakfast, high carbs, low fibre, pasta
    _log_meal(db, datetime(2026, 11, 2, 9, 0), "Toast", carbs_g=45, protein_g=8, fibre_g=2)
    _log_meal(db, datetime(2026, 11, 2, 20, 30), "Pasta carbonara", carbs_g=80, protein_g=20, fibre_g=3)
    # Day 3: NO meals logged (must not appear in eligible_dates!)
    # Day 4: early dinner, no carbs recorded
    _log_meal(db, datetime(2026, 11, 4, 19, 0), "Grilled chicken")

    on, elig = suggestions.resolve_meal_behavior_dates(db, "last_meal_before:19:30", "2026-11-01", "2026-11-04")
    assert elig == {"2026-11-01", "2026-11-02", "2026-11-04"}
    assert "2026-11-03" not in elig
    assert on == {"2026-11-01", "2026-11-04"}

    on, elig = suggestions.resolve_meal_behavior_dates(db, "tag:walked after", "2026-11-01", "2026-11-04")
    assert on == {"2026-11-01"} and elig == {"2026-11-01", "2026-11-02", "2026-11-04"}

    on, elig = suggestions.resolve_meal_behavior_dates(db, "breakfast_high_protein", "2026-11-01", "2026-11-04")
    assert on == {"2026-11-01"}

    on, elig = suggestions.resolve_meal_behavior_dates(db, "carbs_under:50", "2026-11-01", "2026-11-04")
    assert on == {"2026-11-01"}
    assert elig == {"2026-11-01", "2026-11-02"}  # day 4 had no carbs recorded

    on, elig = suggestions.resolve_meal_behavior_dates(db, "fibre_at_least:8", "2026-11-01", "2026-11-04")
    assert on == {"2026-11-01"}

    on, elig = suggestions.resolve_meal_behavior_dates(db, "swap:pasta", "2026-11-01", "2026-11-04")
    assert on == {"2026-11-01", "2026-11-04"}

    on, elig = suggestions.resolve_meal_behavior_dates(db, "avoid:pasta", "2026-11-01", "2026-11-04")
    assert on == {"2026-11-01", "2026-11-04"}

    on, elig = suggestions.resolve_meal_behavior_dates(db, "lentil", "2026-11-01", "2026-11-04")
    assert on == {"2026-11-01"}


def test_evaluate_experiment_with_meal_date_resolver_excludes_unlogged_days(tmp_path):
    db = str(tmp_path / "exp_meal.db")
    mem = _init_memory(db)
    engine = AnalysisEngine(mem)

    # Seed 18 days ending yesterday:
    # - Days 0..5 (6 days): early dinner (<19:30) -> high deep sleep next day (~7000s)
    # - Days 6..11 (6 days): late dinner (>=20:00) -> low deep sleep next day (~3500s)
    # - Days 12..16 (5 days): NO meals logged -> extreme deep sleep (9999s) that MUST be ignored!
    # - Day 17: summary only so day 16 has a lag-1 target (still ignored since day 16 unlogged)
    base = datetime.now() - timedelta(days=18)
    for o in range(18):
        d_dt = base + timedelta(days=o)
        d_str = d_dt.strftime("%Y-%m-%d")

        if o < 6:
            _log_meal(db, d_dt.replace(hour=18, minute=30), "Early dinner")
        elif o < 12:
            _log_meal(db, d_dt.replace(hour=20, minute=45), "Late dinner")
        # else: deliberately no meals logged

        # Sleep recorded on day o corresponds to evening o-1
        if 1 <= o <= 6:
            deep = 7000 + o * 25
        elif 7 <= o <= 12:
            deep = 3500 + o * 25
        else:
            deep = 9999  # unlogged-day poison value
        mem.upsert_daily_summary(d_str, {"deepSleepSeconds": deep, "is_complete": True}, {})

    start = base.strftime("%Y-%m-%d")
    resolver = functools.partial(
        suggestions.resolve_meal_behavior_dates, db, "last_meal_before:19:30"
    )
    res = engine.evaluate_experiment(
        "last_meal_before:19:30",
        "deepSleepSeconds",
        start,
        lag_days=1,
        min_days_per_arm=5,
        date_resolver=resolver,
    )
    assert res is not None
    assert res["n_on"] == 6
    assert res["n_off"] == 6
    assert res["mean_on"] > 6900
    assert res["mean_off"] < 4000  # poison 9999s from unlogged days did NOT leak into vals_off
    assert res["p_value"] is not None and res["p_value"] < 0.01
    assert res["sufficient_data"] is True


# ---------------------------------------------------------------------------
# P4-3: sensor_plan
# ---------------------------------------------------------------------------
def test_sensor_plan_active_day_5_and_staples(tmp_path):
    db = str(tmp_path / "plan.db")
    start_dt = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
    spikes = [
        (datetime(2026, 11, 2, 8, 0, tzinfo=timezone.utc), 2.1, 0.0),
        (datetime(2026, 11, 3, 8, 0, tzinfo=timezone.utc), 2.3, 0.0),
        (datetime(2026, 11, 4, 8, 0, tzinfo=timezone.utc), 1.8, 0.0),
        (datetime(2026, 11, 2, 13, 0, tzinfo=timezone.utc), 1.5, 0.0),
        (datetime(2026, 11, 3, 13, 0, tzinfo=timezone.utc), 1.6, 0.0),
        (datetime(2026, 11, 4, 13, 0, tzinfo=timezone.utc), 1.4, 0.0),
    ]
    _seed_day_curve(db, start_dt, days=5, spikes=spikes)

    # Porridge: 2 clean servings (needs 1 more)
    _log_meal(db, datetime(2026, 11, 2, 8, 0), "Porridge")
    _log_meal(db, datetime(2026, 11, 3, 8, 0), "Porridge")
    # Toast: 1 clean serving (needs 2 more)
    _log_meal(db, datetime(2026, 11, 4, 8, 0), "Toast")
    # Salad: 3 clean servings (already reliable)
    _log_meal(db, datetime(2026, 11, 2, 13, 0), "Chicken salad")
    _log_meal(db, datetime(2026, 11, 3, 13, 0), "Chicken salad")
    _log_meal(db, datetime(2026, 11, 4, 13, 0), "Chicken salad")

    plan = suggestions.sensor_plan(db, today="2026-11-05")
    assert plan["active"] is True
    assert plan["day_of_sensor"] == 5
    assert plan["days_left"] == 9
    assert plan["in_warmup_24h"] is False
    assert plan["sensor_start"].startswith("2026-11-01")
    assert len(plan["phases"]) == 4

    to_repeat = {s["description"]: s for s in plan["staples_to_repeat"]}
    assert "Porridge" in to_repeat and to_repeat["Porridge"]["servings_needed"] == 1
    assert "Toast" in to_repeat and to_repeat["Toast"]["servings_needed"] == 2
    assert "Chicken salad" not in to_repeat
    assert any("Porridge" in a for a in plan["next_actions"])

    # Also verify Day 1 warm-up detection
    day1 = suggestions.sensor_plan(db, today="2026-11-01")
    assert day1["active"] is True
    assert day1["day_of_sensor"] == 1
    assert day1["in_warmup_24h"] is True


def test_sensor_plan_inactive_when_no_or_expired_sensor(tmp_path):
    empty_db = str(tmp_path / "none.db")
    plan = suggestions.sensor_plan(empty_db, today="2026-11-10")
    assert plan["active"] is False
    assert plan["day_of_sensor"] is None
    assert plan["days_left"] == 0
    assert plan["prep_checklist"]
    assert plan["next_actions"]

    # Expired sensor (started 16 days before today)
    exp_db = str(tmp_path / "exp.db")
    _seed_day_curve(exp_db, datetime(2026, 10, 20, 0, 0, tzinfo=timezone.utc), days=3, spikes=[])
    exp_plan = suggestions.sensor_plan(exp_db, today="2026-11-05")
    assert exp_plan["active"] is False


# ---------------------------------------------------------------------------
# P4-4: fit_and_predict_meal_response
# ---------------------------------------------------------------------------
def test_meal_response_model_insufficient_meals(tmp_path):
    db = str(tmp_path / "few.db")
    start_dt = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
    spikes = []
    for d in range(1, 6):
        mt = datetime(2026, 11, 1 + d, 12, 0, tzinfo=timezone.utc)
        _log_meal(db, mt, "Meal", carbs_g=40)
        spikes.append((mt, 2.0, 0.2))
    _seed_day_curve(db, start_dt, days=7, spikes=spikes)

    res = suggestions.fit_and_predict_meal_response(db)
    assert res["available"] is False
    assert res["n_meals"] == 5
    assert res["needed"] == suggestions.MIN_MODEL_MEALS - 5


def test_meal_response_model_fits_and_predicts(tmp_path):
    db = str(tmp_path / "model.db")
    mem = _init_memory(db)
    start_dt = datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc)

    # 18 days * 2 well-separated meals/day (08:00 and 15:00) = 36 clean meals (skipping day 0 warmup)
    spikes: list[tuple[datetime, float, float]] = []
    for d in range(1, 19):
        day = start_dt + timedelta(days=d)
        sleep_score = 65 + (d % 5) * 6
        mem.upsert_daily_summary(day.strftime("%Y-%m-%d"), {"sleepScore": sleep_score, "is_complete": True}, {})
        for slot_i, hour in enumerate((8, 15)):
            idx = (d - 1) * 2 + slot_i
            carbs = 20.0 + (idx % 6) * 12.0       # 20..80g
            fibre = 2.0 + (idx % 4) * 3.0         # 2..11g
            sugar = carbs * 0.25
            protein = 15.0 + (idx % 3) * 8.0
            fat = 10.0 + (idx % 3) * 5.0
            walked = (idx % 5 == 0)
            mt = day.replace(hour=hour, minute=0)
            _log_meal(
                db, mt, f"Meal {idx}",
                carbs_g=carbs, sugar_g=sugar, fibre_g=fibre, protein_g=protein, fat_g=fat,
                tags=["walked after"] if walked else [],
            )
            # Clean synthetic linear ground truth + tiny deterministic wiggle
            true_rise = max(0.3, 0.045 * carbs - 0.08 * fibre - (0.5 if walked else 0.0) + 0.05 * ((idx % 3) - 1))
            true_dip = max(0.0, 0.015 * carbs - 0.3)
            if true_dip < 0.35:
                true_dip = 0.0
            spikes.append((mt, true_rise, true_dip))

    # 15-min step keeps seeding fast while still giving full 2h + 2-4h dip coverage
    _seed_day_curve(db, start_dt, days=20, spikes=spikes, step_min=15)

    base = suggestions.fit_and_predict_meal_response(db)
    assert base["rise_baseline_mae_mmol"] > 0
    # The synthetic data is driven by carbs/fibre, so the model must beat guessing.
    assert base["beats_baseline"] is True and base["rise_cv_mae_mmol"] < base["rise_baseline_mae_mmol"]

    res_hi = suggestions.fit_and_predict_meal_response(
        db,
        target_meal={
            "carbs_g": 80, "sugar_g": 20, "fibre_g": 2, "protein_g": 12, "fat_g": 10,
            "hour_of_day": 13.0, "prev_sleep_score": 75, "walked_after": False,
        },
    )
    assert res_hi["available"] is True
    assert res_hi["n_meals"] == 36
    assert res_hi["rise_cv_mae_mmol"] < 0.4
    assert res_hi["dip_cv_mae_mmol"] is not None
    pred_hi = res_hi["prediction"]
    assert pred_hi["is_prediction"] is True
    assert pred_hi["model_mae_mmol"] == res_hi["rise_cv_mae_mmol"]
    assert pred_hi["predicted_rise_mmol"] > 2.5
    assert pred_hi["predicted_dip_mmol"] is not None

    res_lo = suggestions.fit_and_predict_meal_response(
        db,
        target_meal={
            "carbs_g": 20, "sugar_g": 5, "fibre_g": 10, "protein_g": 30, "fat_g": 15,
            "hour_of_day": 13.0, "prev_sleep_score": 85, "walked_after": True,
        },
    )
    assert res_lo["prediction"]["predicted_rise_mmol"] < pred_hi["predicted_rise_mmol"] - 1.5


# ---------------------------------------------------------------------------
# P4-5: cycle_glucose_context
# ---------------------------------------------------------------------------
def test_cycle_glucose_context_strict_sex_gate(tmp_path):
    db = str(tmp_path / "male.db")
    assert suggestions.cycle_glucose_context(db, "2026-11-01", "2026-11-20", biological_sex="male") == {
        "available": False, "reason": "not_applicable",
    }
    assert suggestions.cycle_glucose_context(db, "2026-11-01", "2026-11-20", biological_sex=None) == {
        "available": False, "reason": "not_applicable",
    }


def test_cycle_glucose_context_female_follicular_vs_luteal(tmp_path):
    db = str(tmp_path / "female.db")
    mem = _init_memory(db)
    start_dt = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
    spikes: list[tuple[datetime, float, float]] = []

    # Day 1 = warmup; Days 2..6 = FOLLICULAR (5 days); Days 7..11 = LUTEAL (5 days)
    cycle_rows = []
    for d in range(1, 11):
        day = start_dt + timedelta(days=d)
        d_str = day.strftime("%Y-%m-%d")
        is_luteal = d >= 6
        phase = "LUTEAL" if is_luteal else "FOLLICULAR"
        cycle_rows.append((d_str, phase, 14 + d if is_luteal else 5 + d))
        mem.upsert_daily_summary(
            d_str,
            {
                "glucose_mean_mmol": 5.8 if is_luteal else 5.2,
                "glucose_cv_pct": 19.0 if is_luteal else 14.0,
                "glucose_tir_pct": 92.0 if is_luteal else 98.0,
                "is_complete": True,
            },
            {},
        )
        mt = day.replace(hour=12, minute=0)
        _log_meal(db, mt, "Oats", carbs_g=50)
        spikes.append((mt, 2.8 if is_luteal else 1.8, 0.3 if is_luteal else 0.0))

    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE menstrual_cycle ("
        "date TEXT PRIMARY KEY, current_cycle_phase TEXT, current_day_of_cycle INTEGER)"
    )
    conn.executemany(
        "INSERT INTO menstrual_cycle (date, current_cycle_phase, current_day_of_cycle) VALUES (?,?,?)",
        cycle_rows,
    )
    conn.commit()
    conn.close()
    _seed_day_curve(db, start_dt, days=12, spikes=spikes, step_min=15)

    out = suggestions.cycle_glucose_context(
        db, "2026-11-01", "2026-11-12", biological_sex="Female"
    )
    assert out["available"] is True
    assert set(out["phases"].keys()) == {"follicular", "luteal"}

    foll = out["phases"]["follicular"]
    lut = out["phases"]["luteal"]
    assert foll["n_days"] == 5 and lut["n_days"] == 5
    assert foll["n_meals"] == 5 and lut["n_meals"] == 5
    assert foll["median_mean_mmol"] == pytest.approx(5.2, abs=0.05)
    assert lut["median_mean_mmol"] == pytest.approx(5.8, abs=0.05)
    assert lut["median_meal_rise_mmol"] > foll["median_meal_rise_mmol"] + 0.7

    cmp = out["follicular_vs_luteal"]
    assert cmp is not None
    assert cmp["mean_glucose_delta_mmol"] == pytest.approx(0.6, abs=0.05)
    assert cmp["cv_delta_pct"] == pytest.approx(5.0, abs=0.1)
    assert cmp["meal_rise_delta_mmol"] > 0.7
    assert "physiology" in cmp["summary"].lower()
    assert "diagnos" not in cmp["summary"].lower()


def test_swap_spec_matches_description_variants(tmp_path):
    db = str(tmp_path / "swap.db")
    _log_meal(db, datetime(2026, 11, 1, 12, 0), "White rice & chicken")
    _log_meal(db, datetime(2026, 11, 2, 12, 0), "chicken with white rice")
    _log_meal(db, datetime(2026, 11, 3, 12, 0), "Salad")
    on, elig = suggestions.resolve_meal_behavior_dates(db, "swap:white rice & chicken", "2026-11-01", "2026-11-03")
    assert on == {"2026-11-03"}  # only the day the food was NOT eaten


def test_sensor_plan_finds_the_breakfast_actually_repeated_and_sums_up_the_test(tmp_path):
    db = str(tmp_path / "plan.db")
    start_dt = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
    spikes = [(datetime(2026, 11, d, 8, 0, tzinfo=timezone.utc), amp, 0.0) for d, amp in ((2, 2.9), (3, 3.1))]
    spikes.append((datetime(2026, 11, 3, 13, 0, tzinfo=timezone.utc), 4.0, 0.0))
    _seed_day_curve(db, start_dt, days=5, spikes=spikes)
    for d in (2, 3):
        _log_meal(db, datetime(2026, 11, d, 8, 0), "Yogurt and granola")
        _log_meal(db, datetime(2026, 11, d, 8, 5), "Latte")          # same sitting
    _log_meal(db, datetime(2026, 11, 3, 13, 0), "A one-off pub lunch")
    _log_meal(db, datetime(2026, 11, 1, 9, 0), "Toast")              # the sensor's first day

    plan = suggestions.sensor_plan(db, today="2026-11-05")
    anchor = plan["anchor_breakfast"]
    assert anchor["description"] == "Yogurt and granola + Latte" and anchor["days"] == 2
    assert plan["next_actions"][0].startswith("Your anchor breakfast is 'Yogurt and granola + Latte'")
    phase = next(p for p in plan["phases"] if "anchor" in p["name"].lower())
    assert phase["status"] == "current" and "already repeating" in phase["goal"]
    # The breakfast eaten twice ranks above the lunch eaten once, and the
    # one-off is not put on the to-do list.
    assert plan["staples_to_repeat"][0]["description"] == "Yogurt and granola + Latte"
    assert plan["staples_to_repeat"][0]["times_logged"] == 2
    assert not any("pub lunch" in a for a in plan["next_actions"])

    so_far = plan["so_far"]
    assert [d["day"] for d in so_far["days"]] == [1, 2, 3, 4, 5]
    assert so_far["days"][0]["status"] == "sensor_warmup" and so_far["days"][1]["tir_pct"] is not None
    assert so_far["sittings"] == 4 and so_far["measured"] == 3
    assert so_far["top_rises"][0]["description"] == "A one-off pub lunch"
    assert [len(r["servings"]) for r in so_far["repeats"]] == [2]
    assert so_far["missing"] == [{"eaten_at": "2026-11-01T09:00", "description": "Toast",
                                  "why": "sensor's first day"}]
