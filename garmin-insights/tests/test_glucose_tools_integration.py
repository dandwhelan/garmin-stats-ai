"""Integration tests for Phase 3 & 4 wiring: MemoryStore, CacheBuilder,
QueryToolHandler (check-ins, peak-time, suggestions, log_meal, meal-based
experiments, glucose display units), and MCP server write-gating."""

from __future__ import annotations

import json
import math
import sqlite3
import types
from datetime import datetime, timedelta, timezone

import pytest

from garmin_insights.config import Settings
from garmin_insights.db.cache import CacheBuilder
from garmin_insights.db.memory import MemoryStore
from garmin_insights.db.sqlite_repo import SqliteRepo
from garmin_insights.insights import checkins, glucose, meals
from garmin_insights.mcp_server import WRITE_TOOL_NAMES, filter_tool_defs
from garmin_insights.tools.analysis_tools import AnalysisEngine
from garmin_insights.tools.query_tools import QueryToolHandler, get_all_tools_anthropic


def _make_settings(db_path: str, **extra) -> Settings:
    return Settings(sqlite_db_path=db_path, **extra)


def _seed_glucose_curve(
    db_path: str,
    start_utc: datetime,
    days: int,
    meal_events: list[tuple[datetime, float]] | None = None,
    step_min: int = 15,
) -> None:
    """Seed flat 5.2 mmol/L CGM readings with optional Gaussian meal peaks."""
    meal_events = meal_events or []
    rows = []
    n = days * 24 * 60 // step_min
    for i in range(n):
        t = start_utc + timedelta(minutes=i * step_min)
        v = 5.2
        for m_dt, amp in meal_events:
            dx = (t - m_dt).total_seconds() / 60.0
            if -5 <= dx <= 120:
                v += amp * math.exp(-((dx - 45.0) ** 2) / (2 * 20.0 ** 2))
        rows.append({
            "time": t.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": "nightscout",
            "mg_dl": round(v * glucose.MGDL_PER_MMOL, 1),
            "sensor_id": "S1",
        })
    glucose.upsert_readings(db_path, rows)


# ----------------------------------------------------------------------
# MemoryStore schema & idempotent migration
# ----------------------------------------------------------------------
def test_memory_schema_and_experiments_source_migration(tmp_path):
    db = str(tmp_path / "legacy.db")
    # Simulate a pre-existing DB whose experiments table lacks the `source` column.
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE experiments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            hypothesis TEXT NOT NULL,
            behavior TEXT NOT NULL,
            metric TEXT NOT NULL,
            expected_direction TEXT NOT NULL DEFAULT 'increase',
            lag_days INTEGER NOT NULL DEFAULT 1,
            min_days_per_arm INTEGER NOT NULL DEFAULT 5,
            status TEXT NOT NULL DEFAULT 'active',
            verdict TEXT,
            result_json TEXT,
            started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            ended_at TEXT
        );
        INSERT INTO experiments (name, hypothesis, behavior, metric)
        VALUES ('old-exp', 'h', 'Magnesium', 'deepSleepSeconds');
        """
    )
    conn.commit()
    conn.close()

    store = MemoryStore(types.SimpleNamespace(sqlite_db_path=db))
    store.initialise_schema()
    # Second call must be safe / idempotent.
    store.initialise_schema()

    old = store.get_experiment("old-exp")
    assert old is not None and old["source"] == "lifestyle"

    store.create_experiment(
        "meal-exp", "Earlier dinner helps sleep", "last_meal_before:19:30",
        "deepSleepSeconds", "increase", 1, 5, source="meals",
    )
    row = store.get_experiment("meal-exp")
    assert row is not None and row["source"] == "meals"

    # checkins table was created by initialise_schema
    conn = sqlite3.connect(db)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    conn.close()
    assert "checkins" in tables


# ----------------------------------------------------------------------
# CacheBuilder merges check-in summary keys
# ----------------------------------------------------------------------
def test_cache_builder_merges_checkin_metrics(tmp_path):
    db = str(tmp_path / "cache.db")
    settings = _make_settings(db)
    memory = MemoryStore(settings)
    memory.initialise_schema()
    repo = SqliteRepo(settings)

    # Seed check-ins on two days: day1 has morning + afternoon, day2 morning only.
    checkins.save_checkin(db, {"checked_at": "2026-10-10T09:00", "energy": 5})
    checkins.save_checkin(db, {"checked_at": "2026-10-10T14:30", "energy": 3})
    checkins.save_checkin(db, {"checked_at": "2026-10-10T16:00", "energy": 4})
    checkins.save_checkin(db, {"checked_at": "2026-10-11T08:30", "energy": 4})

    builder = CacheBuilder(repo, memory)
    s1 = builder.build_daily_summary("2026-10-10")
    s2 = builder.build_daily_summary("2026-10-11")

    assert s1["checkin_energy_mean"] == pytest.approx(4.0)
    assert s1["afternoon_energy"] == pytest.approx(3.5)
    assert "checkins_logged" not in s1  # only CHECKIN_SUMMARY_KEYS merged

    assert s2["checkin_energy_mean"] == pytest.approx(4.0)
    assert "afternoon_energy" not in s2


# ----------------------------------------------------------------------
# Tool schemas, count == 42, cache_control, MCP filtering
# ----------------------------------------------------------------------
def test_tool_registry_has_42_tools_and_single_trailing_cache_control():
    tools = get_all_tools_anthropic(None)
    assert len(tools) == 42

    names = [t["name"] for t in tools]
    assert len(names) == len(set(names))
    marked = [i for i, t in enumerate(tools) if "cache_control" in t]
    assert marked == [41]

    for new_tool in ("get_checkins", "get_peak_time_of_day", "get_meal_suggestions",
                     "get_day_answers", "log_meal"):
        assert new_tool in names
        assert callable(getattr(QueryToolHandler, new_tool, None))

    start_exp = next(t for t in tools if t["name"] == "start_experiment")
    source_prop = start_exp["input_schema"]["properties"]["source"]
    assert source_prop["enum"] == ["lifestyle", "meals"]


def test_mcp_filter_hides_log_meal_unless_allow_writes():
    assert "log_meal" in WRITE_TOOL_NAMES
    all_defs = get_all_tools_anthropic(None)

    ro_names = {t["name"] for t in filter_tool_defs(all_defs, allow_writes=False)}
    rw_names = {t["name"] for t in filter_tool_defs(all_defs, allow_writes=True)}

    assert "log_meal" not in ro_names
    assert "log_meal" in rw_names
    assert {"get_checkins", "get_peak_time_of_day", "get_meal_suggestions"} <= ro_names


# ----------------------------------------------------------------------
# Handlers: get_checkins, get_peak_time_of_day, get_meal_suggestions, log_meal
# ----------------------------------------------------------------------
def test_get_checkins_returns_rows_and_pending_nudge(tmp_path):
    db = str(tmp_path / "chk.db")
    settings = _make_settings(db)
    memory = MemoryStore(settings)
    memory.initialise_schema()
    repo = SqliteRepo(settings)
    handler = QueryToolHandler(repo=repo, memory=memory, analysis=AnalysisEngine(memory))

    today = datetime.now()
    two_hours_ago = today - timedelta(minutes=150)
    meals.save_meal(db, {
        "eaten_at": two_hours_ago.strftime("%Y-%m-%dT%H:%M"),
        "description": "Chicken wrap",
        "carbs_g": 45,
    })
    yesterday = (today - timedelta(days=1)).strftime("%Y-%m-%d")
    checkins.save_checkin(db, {
        "checked_at": f"{yesterday}T15:00",
        "energy": 4,
        "focus": 5,
        "note": "Steady afternoon",
    })

    out = json.loads(handler.get_checkins())
    assert len(out["checkins"]) == 1
    assert out["checkins"][0]["energy"] == 4
    assert out["pending_nudge"] is not None
    assert out["pending_nudge"]["description"] == "Chicken wrap"


def test_get_peak_time_of_day_handler(tmp_path):
    db = str(tmp_path / "peak.db")
    settings = _make_settings(db)
    memory = MemoryStore(settings)
    memory.initialise_schema()
    repo = SqliteRepo(settings)
    handler = QueryToolHandler(repo=repo, memory=memory, analysis=AnalysisEngine(memory))

    # Seed multi-day check-ins across waking hours: high energy at 10-11, low at 14-15.
    base = datetime.now().date() - timedelta(days=5)
    for d_off in range(4):
        day = (base + timedelta(days=d_off)).isoformat()
        for hr, energy in ((9, 4), (10, 5), (11, 5), (14, 2), (15, 2), (17, 4)):
            checkins.save_checkin(db, {"checked_at": f"{day}T{hr:02d}:15", "energy": energy})

    out = json.loads(handler.get_peak_time_of_day())
    assert out["available"] is True
    assert "checkin_energy" in out["signals_used"]
    assert out["peak_window"]["start_hour"] in (9, 10)
    assert out["slump_window"]["start_hour"] == 14


def test_get_meal_suggestions_passes_biological_sex(tmp_path):
    db = str(tmp_path / "sug.db")
    settings_m = _make_settings(db, biological_sex="male")
    settings_f = _make_settings(db, biological_sex="female")
    memory = MemoryStore(settings_m)
    memory.initialise_schema()
    repo = SqliteRepo(settings_m)

    # Create menstrual_cycle table + daily summaries with glucose for female context.
    base = datetime.now().date() - timedelta(days=10)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE menstrual_cycle (date TEXT PRIMARY KEY, current_cycle_phase TEXT)")
    for o in range(4):
        d = (base + timedelta(days=o)).isoformat()
        conn.execute("INSERT INTO menstrual_cycle VALUES (?, 'follicular')", (d,))
    for o in range(4, 8):
        d = (base + timedelta(days=o)).isoformat()
        conn.execute("INSERT INTO menstrual_cycle VALUES (?, 'luteal')", (d,))
    conn.commit()
    conn.close()

    for o in range(4):
        d = (base + timedelta(days=o)).isoformat()
        memory.upsert_daily_summary(d, {"glucose_mean_mmol": 5.3, "glucose_cv_pct": 12.0, "glucose_tir_pct": 98.0})
    for o in range(4, 8):
        d = (base + timedelta(days=o)).isoformat()
        memory.upsert_daily_summary(d, {"glucose_mean_mmol": 5.8, "glucose_cv_pct": 15.0, "glucose_tir_pct": 94.0})

    h_male = QueryToolHandler(repo=repo, memory=memory, analysis=AnalysisEngine(memory), settings=settings_m)
    out_m = json.loads(h_male.get_meal_suggestions())
    assert set(out_m.keys()) == {"suggestions", "late_meals", "sensor_plan", "cycle"}
    assert out_m["cycle"]["available"] is False
    assert out_m["cycle"]["reason"] == "not_applicable"

    h_female = QueryToolHandler(repo=repo, memory=memory, analysis=AnalysisEngine(memory), settings=settings_f)
    out_f = json.loads(h_female.get_meal_suggestions())
    assert out_f["cycle"]["available"] is True
    assert "follicular" in out_f["cycle"]["phases"]
    assert "luteal" in out_f["cycle"]["phases"]


def test_log_meal_saves_and_attaches_prediction_when_enough_history(tmp_path):
    db = str(tmp_path / "logmeal.db")
    settings = _make_settings(db)
    memory = MemoryStore(settings)
    memory.initialise_schema()
    repo = SqliteRepo(settings)
    handler = QueryToolHandler(repo=repo, memory=memory, analysis=AnalysisEngine(memory))

    # First log with no history -> saved, no prediction.
    res1 = json.loads(handler.log_meal(
        description="Greek yoghurt bowl",
        carbs_g=25.0,
        protein_g=20.0,
        tags=["breakfast", "high protein"],
    ))
    assert res1["saved"] is True
    assert res1["meal"]["description"] == "Greek yoghurt bowl"
    assert "prediction" not in res1

    # Seed 32 clean meals + CGM curve so Ridge predictor becomes available (>=30).
    start_utc = datetime(2026, 8, 1, 0, 0, tzinfo=timezone.utc)
    meal_events = []
    for day_i in range(2, 18):  # 16 days, 2 meals/day = 32 clean meals (after 24h warmup)
        for hr, carbs, amp in ((8, 30.0 + (day_i % 5) * 5, 1.5 + (day_i % 5) * 0.2),
                               (13, 60.0 + (day_i % 4) * 5, 2.8 + (day_i % 4) * 0.2)):
            m_utc = start_utc + timedelta(days=day_i, hours=hr)
            meal_events.append((m_utc, amp))
            # Use local wall clock matching _to_local_naive
            local_ts = glucose._to_local_naive(
                glucose.pd.DatetimeIndex([glucose.pd.Timestamp(m_utc)])
            )[0].to_pydatetime()
            meals.save_meal(db, {
                "eaten_at": local_ts.strftime("%Y-%m-%dT%H:%M"),
                "description": f"Meal {day_i}-{hr}",
                "carbs_g": carbs,
                "protein_g": 20.0,
                "fibre_g": 5.0,
            })
    _seed_glucose_curve(db, start_utc, days=20, meal_events=meal_events, step_min=15)

    res2 = json.loads(handler.log_meal(
        description="Pasta lunch",
        eaten_at="2026-08-25T13:00",
        carbs_g=65.0,
        protein_g=18.0,
        fibre_g=4.0,
    ))
    assert res2["saved"] is True
    assert res2["meal"]["description"] == "Pasta lunch"
    assert "prediction" in res2
    assert res2["prediction"]["is_prediction"] is True
    assert res2["prediction"]["predicted_rise_mmol"] > 0


# ----------------------------------------------------------------------
# Meal-based experiments end-to-end (P4-2)
# ----------------------------------------------------------------------
def test_meal_based_experiment_end_to_end(tmp_path):
    db = str(tmp_path / "mealexp.db")
    settings = _make_settings(db)
    memory = MemoryStore(settings)
    memory.initialise_schema()
    repo = SqliteRepo(settings)
    handler = QueryToolHandler(repo=repo, memory=memory, analysis=AnalysisEngine(memory))

    # Seed 16 days ending yesterday:
    # - 6 early dinner days (last meal 18:30) -> next-day deepSleepSeconds ~7200
    # - 6 late dinner days (last meal 21:00)  -> next-day deepSleepSeconds ~3600
    # - 4 unlogged days (no meals logged)     -> must be excluded from off-arm!
    base = datetime.now() - timedelta(days=16)
    for o in range(16):
        d = (base + timedelta(days=o)).strftime("%Y-%m-%d")
        if o < 12:
            early = (o % 2 == 0)
            dinner_time = "18:30" if early else "21:00"
            meals.save_meal(db, {"eaten_at": f"{d}T{dinner_time}", "description": "Dinner"})
        # Next-day deep sleep reflects yesterday's dinner time (lag_days=1).
        if 1 <= o <= 12:
            prev_early = ((o - 1) % 2 == 0)
            deep = (7200 if prev_early else 3600) + o * 15
        else:
            deep = 9999  # unlogged days' next-day value shouldn't affect off-arm
        memory.upsert_daily_summary(d, {"deepSleepSeconds": deep, "is_complete": True})

    # Invalid source rejected.
    bad = json.loads(handler.start_experiment(
        "bad-src", "h", "last_meal_before:19:30", "deepSleepSeconds", source="bogus"
    ))
    assert "error" in bad and "source" in bad["error"]

    # Valid meal-based experiment: no lifestyle warning, source persisted as "meals".
    created = json.loads(handler.start_experiment(
        "early-dinner",
        "Eating dinner before 19:30 increases deep sleep",
        "last_meal_before:19:30",
        "deepSleepSeconds",
        expected_direction="increase",
        lag_days=1,
        min_days_per_arm=5,
        source="meals",
    ))
    assert created["created"] is True
    assert created["experiment"]["source"] == "meals"
    assert "warning" not in created

    # Backdate started_at so seeded history falls inside the experiment window.
    conn = sqlite3.connect(db)
    started = (datetime.now() - timedelta(days=16)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("UPDATE experiments SET started_at = ? WHERE name = ?", (started, "early-dinner"))
    conn.commit()
    conn.close()

    ev = json.loads(handler.evaluate_experiment("early-dinner"))
    assert ev["verdict"] == "supported"
    assert ev["result"]["n_on"] == 6
    assert ev["result"]["n_off"] == 6  # unlogged days excluded!
    assert ev["result"]["mean_on"] > ev["result"]["mean_off"]


# ----------------------------------------------------------------------
# Glucose units conversion (P3-9)
# ----------------------------------------------------------------------
def test_glucose_and_meal_tools_support_mgdl_units(tmp_path):
    db = str(tmp_path / "units.db")
    settings_mg = _make_settings(db, glucose_units="mgdl")
    memory = MemoryStore(settings_mg)
    memory.initialise_schema()
    repo = SqliteRepo(settings_mg)

    start_utc = (datetime.now(timezone.utc) - timedelta(days=5)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    meal_utc = start_utc + timedelta(days=2, hours=12)
    _seed_glucose_curve(db, start_utc, days=4, meal_events=[(meal_utc, 3.0)], step_min=15)

    local_meal = glucose._to_local_naive(
        glucose.pd.DatetimeIndex([glucose.pd.Timestamp(meal_utc)])
    )[0].to_pydatetime()
    meals.save_meal(db, {
        "eaten_at": local_meal.strftime("%Y-%m-%dT%H:%M"),
        "description": "Rice bowl",
        "carbs_g": 60.0,
    })

    day = local_meal.strftime("%Y-%m-%d")

    # Via settings.glucose_units="mgdl"
    h_settings = QueryToolHandler(repo=repo, memory=memory, analysis=None, settings=settings_mg)
    g_out = json.loads(h_settings.get_glucose_data(intraday_date=day))
    assert g_out["units"] == "mg/dL"
    assert g_out["tight_range"] == [70, 140]
    assert "mean_mgdl" in g_out["window"]
    assert "glucose_mean_mgdl" in g_out["days"][day]
    assert "mgdl_by_time" in g_out["intraday"]

    # Via explicit glucose_units="mgdl" kwarg
    h_kwarg = QueryToolHandler(repo=repo, memory=memory, analysis=None, glucose_units="mgdl")
    m_out = json.loads(h_kwarg.get_meal_responses())
    assert m_out["units"] == "mg/dL"
    assert "rise_mgdl" in m_out["meals"][0]["response"]
    assert "median_rise_mgdl" in m_out["foods"][0]
    assert m_out["meals"][0]["response"]["rise_mgdl"] == pytest.approx(
        round(m_out["meals"][0]["response"]["rise_mmol"] * glucose.MGDL_PER_MMOL, 0), abs=2
    )
