"""Tests for Phase 3 P3-7 (scan_glucose), P3-8 (portable prompt meals), and P3-9 (GLUCOSE_UNITS)."""

from __future__ import annotations

import copy
import json
import types
from datetime import datetime, timedelta, timezone

import pytest

from garmin_insights.agent import HealthAgent
from garmin_insights.config import Settings
from garmin_insights.db.memory import MemoryStore
from garmin_insights.insights import glucose, meals, overnight
from garmin_insights.insights.proactive import InsightScanner
from garmin_insights.tools.analysis_tools import AnalysisEngine, AnomalyResult


@pytest.fixture(autouse=True)
def _utc_zone(monkeypatch):
    """Pin local time to UTC so local-day keys match UTC timestamps."""
    monkeypatch.setenv("TZ", "UTC")
    overnight._system_zone.cache_clear()
    yield
    overnight._system_zone.cache_clear()


def _cgm_rows(start: datetime, values_mmol: list[float], step_min: int = 15, sensor: str = "S1"):
    return [
        {
            "time": (start + timedelta(minutes=i * step_min)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": "libreview_csv",
            "mg_dl": round(v * glucose.MGDL_PER_MMOL, 1),
            "sensor_id": sensor,
            "record_type": "historic",
        }
        for i, v in enumerate(values_mmol)
    ]


# ==================================================================
# P3-9: GLUCOSE_UNITS config & unit conversion
# ==================================================================
def test_settings_glucose_units_normalisation():
    assert Settings(_env_file=None).normalised_glucose_units == "mmol"
    assert Settings(_env_file=None, glucose_units="mgdl").normalised_glucose_units == "mgdl"
    assert Settings(_env_file=None, glucose_units="MG/DL").normalised_glucose_units == "mgdl"
    assert Settings(_env_file=None, glucose_units="mmol/L").normalised_glucose_units == "mmol"
    assert Settings(_env_file=None, glucose_units="invalid").normalised_glucose_units == "mmol"


def test_settings_for_user_isolates_and_overlays_glucose_units(tmp_path):
    users_dir = tmp_path / "users"
    users_dir.mkdir()
    (users_dir / "alice.env").write_text("DISPLAY_NAME=Alice\nGLUCOSE_UNITS=mgdl\n")
    (users_dir / "bob.env").write_text("DISPLAY_NAME=Bob\n")

    base = Settings(
        _env_file=None,
        users=f"alice:{tmp_path}/alice.db,bob:{tmp_path}/bob.db",
        users_dir=str(users_dir),
        glucose_units="mgdl",
        sqlite_db_path=f"{tmp_path}/alice.db",
    )
    alice = base.settings_for_user("alice")
    bob = base.settings_for_user("bob")
    assert alice.normalised_glucose_units == "mgdl"
    # Bob's env does not set GLUCOSE_UNITS — must reset to mmol, not inherit base mgdl.
    assert bob.normalised_glucose_units == "mmol"


def test_convert_glucose_summary_mmol_and_mgdl():
    raw = {
        "available": True,
        "start": "2026-11-10",
        "end": "2026-11-11",
        "units": "mmol/L",
        "tight_range_mmol": [3.9, 7.8],
        "window": {"mean_mmol": 5.5, "cv_pct": 12.0, "tir_pct": 98.0},
        "days": {
            "2026-11-11": {
                "glucose_mean_mmol": 5.5,
                "glucose_sd_mmol": 0.66,
                "glucose_min_mmol": 4.5,
                "glucose_max_mmol": 7.0,
                "glucose_cv_pct": 12.0,
                "glucose_tir_pct": 98.0,
            }
        },
        "series": [{"t": "2026-11-11T08:00", "v": 5.5}],
        "intraday": {"mmol_by_time": {"08:00": 5.5}},
    }
    snapshot = copy.deepcopy(raw)

    as_mmol = glucose.convert_glucose_summary(raw, "mmol")
    assert as_mmol["units"] == "mmol/L"
    assert as_mmol["tight_range"] == [3.9, 7.8]
    assert as_mmol["series"][0]["v"] == 5.5

    as_mgdl = glucose.convert_glucose_summary(raw, "mgdl")
    assert raw == snapshot  # original untouched
    assert as_mgdl["units"] == "mg/dL"
    assert as_mgdl["display_factor"] == glucose.MGDL_PER_MMOL
    assert as_mgdl["tight_range"] == [70.0, 140.0]
    assert as_mgdl["tight_range_mgdl"] == [70.0, 140.0]
    expected_55 = round(5.5 * glucose.MGDL_PER_MMOL, 0)
    assert as_mgdl["series"][0]["v"] == expected_55
    assert as_mgdl["window"]["mean_mmol"] == 5.5
    assert as_mgdl["window"]["mean_mgdl"] == expected_55
    assert as_mgdl["window"]["display_mean"] == expected_55
    d = as_mgdl["days"]["2026-11-11"]
    assert d["glucose_mean_mmol"] == 5.5
    assert d["glucose_mean_mgdl"] == expected_55
    assert d["glucose_max_mgdl"] == round(7.0 * glucose.MGDL_PER_MMOL, 0)
    assert as_mgdl["intraday"]["mgdl_by_time"]["08:00"] == expected_55


def test_convert_meals_payload_mmol_and_mgdl():
    raw = {
        "start": "2026-11-10",
        "end": "2026-11-11",
        "glucose_available": True,
        "meals": [
            {
                "eaten_at": "2026-11-11T08:00",
                "description": "Porridge",
                "response": {
                    "baseline_mmol": 5.0,
                    "peak_mmol": 8.0,
                    "rise_mmol": 3.0,
                    "iauc_mmol_h": 2.0,
                    "dip_mmol": 0.8,
                    "flags": [],
                },
            }
        ],
        "foods": [
            {
                "description": "Porridge",
                "servings": 3,
                "median_rise_mmol": 3.0,
                "median_iauc_mmol_h": 2.0,
                "median_dip_mmol": 0.8,
                "rise_range_mmol": [2.5, 3.5],
                "reliable": True,
            }
        ],
        "unlogged_rises": [{"start": "2026-11-11T15:00", "peak_at": "2026-11-11T15:40", "rise_mmol": 2.4}],
    }
    snapshot = copy.deepcopy(raw)

    as_mmol = glucose.convert_meals_payload(raw, None)
    assert as_mmol["units"] == "mmol/L"
    assert "rise_mgdl" not in as_mmol["meals"][0]["response"]

    as_mgdl = glucose.convert_meals_payload(raw, "mg/dL")
    assert raw == snapshot
    assert as_mgdl["units"] == "mg/dL"
    r = as_mgdl["meals"][0]["response"]
    assert r["baseline_mgdl"] == round(5.0 * glucose.MGDL_PER_MMOL, 0)
    assert r["peak_mgdl"] == round(8.0 * glucose.MGDL_PER_MMOL, 0)
    assert r["rise_mgdl"] == round(3.0 * glucose.MGDL_PER_MMOL, 0)
    assert r["dip_mgdl"] == round(0.8 * glucose.MGDL_PER_MMOL, 0)
    assert r["iauc_mgdl_h"] == round(2.0 * glucose.MGDL_PER_MMOL, 1)
    f = as_mgdl["foods"][0]
    assert f["median_rise_mgdl"] == round(3.0 * glucose.MGDL_PER_MMOL, 0)
    assert f["median_dip_mgdl"] == round(0.8 * glucose.MGDL_PER_MMOL, 0)
    assert f["rise_range_mgdl"] == [
        round(2.5 * glucose.MGDL_PER_MMOL, 0),
        round(3.5 * glucose.MGDL_PER_MMOL, 0),
    ]
    assert as_mgdl["unlogged_rises"][0]["rise_mgdl"] == round(2.4 * glucose.MGDL_PER_MMOL, 0)


# ==================================================================
# P3-7: InsightScanner.scan_glucose()
# ==================================================================
def _make_scanner(db_path: str, sex: str = "Male") -> InsightScanner:
    settings = Settings(_env_file=None, sqlite_db_path=db_path, biological_sex=sex)
    memory = MemoryStore(settings)
    memory.initialise_schema()
    analysis = AnalysisEngine(memory)
    return InsightScanner(memory, analysis, biological_sex=sex)


def test_scan_glucose_empty_without_data(tmp_path):
    scanner = _make_scanner(str(tmp_path / "empty.db"))
    assert scanner.scan_glucose() == []


def test_scan_glucose_good_days_never_alarm(tmp_path):
    db = str(tmp_path / "good.db")
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    start = today - timedelta(days=8)
    # 9 full days of steady 5.2-5.6 mmol/L (CV ~3%, TIR 100%, no rises)
    vals = [5.2 + 0.2 * ((i % 4) / 3) for i in range(96 * 9)]
    glucose.upsert_readings(db, _cgm_rows(start, vals))

    scanner = _make_scanner(db)
    assert scanner.scan_glucose() == []


def test_scan_anomalies_marks_favourable_glucose_directions():
    memory = types.SimpleNamespace(is_insight_suppressed=lambda n: False, save_insight=lambda **kw: None)
    analysis = types.SimpleNamespace(
        run_full_anomaly_scan=lambda: [
            AnomalyResult("glucose_cv_pct", "2026-11-27", 10.0, 18.0, 2.0, -4.0, "below"),
            AnomalyResult("glucose_tir_pct", "2026-11-27", 99.0, 90.0, 2.0, 4.5, "above"),
        ],
    )
    scanner = InsightScanner(memory, analysis, biological_sex="Male")
    findings = scanner.scan_anomalies()
    assert len(findings) == 2
    assert all(f.get("favourable_direction") is True for f in findings)
    assert all("evidence_tier" not in f for f in findings)


def test_scan_glucose_detects_all_five_patterns(tmp_path):
    db = str(tmp_path / "patterns.db")
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    start = today - timedelta(days=7)

    # Build 8 days of 15-min readings (day 0 is early-sensor warmup).
    # Days 1..5: calm baseline (~5.2 mmol/L) with a logged "White Rice" meal at 12:00
    # that spikes +3.0 mmol/L and dips 0.9 mmol/L below baseline 3 h later.
    # Day 6 (yesterday): wild swings (high CV > 25%, low TIR < 85%) + an unlogged rise at 16:00.
    vals = [5.2] * (96 * 8)

    # Seed 3 clean "White Rice" meals on days 2, 3, 4 at 12:00 UTC with +3.0 spike and -0.9 dip.
    for day_offset in (2, 3, 4):
        day_dt = start + timedelta(days=day_offset)
        base_idx = day_offset * 96 + 12 * 4  # 12:00
        # 12:15..13:15 spike up to 8.2 (+3.0 over 5.2)
        vals[base_idx + 1] = 6.5
        vals[base_idx + 2] = 7.6
        vals[base_idx + 3] = 8.2
        vals[base_idx + 4] = 7.5
        vals[base_idx + 5] = 6.2
        # 14:30..15:15 dip down to 4.3 (-0.9 below 5.2)
        vals[base_idx + 10] = 4.6
        vals[base_idx + 11] = 4.3
        vals[base_idx + 12] = 4.5
        meals.save_meal(
            db,
            {
                "eaten_at": (day_dt + timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M"),
                "description": "White Rice",
                "carbs_g": 75,
            },
        )

    # Yesterday (day 6): high volatility -> high CV > 25%, low TIR < 85%, plus daytime unlogged rise
    y_idx = 6 * 96
    for slot in range(96):
        if 32 <= slot < 56:  # 08:00-14:00 high plateau
            vals[y_idx + slot] = 9.4
        elif 64 <= slot < 68:  # 16:00-17:00 sharp unlogged rise from 5.2 -> 8.2
            vals[y_idx + slot] = 5.2 + (slot - 63) * 0.8
        elif 68 <= slot < 72:
            vals[y_idx + slot] = 8.4

    glucose.upsert_readings(db, _cgm_rows(start, vals))

    scanner = _make_scanner(db, sex="Male")
    findings = scanner.scan_glucose(days=14)
    by_kind = {f["kind"]: f for f in findings}

    assert {"high_cv", "low_tir", "unlogged_rises", "high_response_food", "post_meal_dip_pattern"} <= set(by_kind)

    for kind, f in by_kind.items():
        assert f["source"] == "glucose_cgm", kind
        assert f["evidence_tier"] in {"A", "B", "C"}, kind
        assert f.get("citation"), kind
        assert "luteal_phase" not in f.get("confounders", []), kind

    assert by_kind["high_response_food"]["rule_name"] == "personal_glycaemic_variability"
    assert by_kind["high_response_food"]["food"] == "White Rice"
    assert by_kind["high_response_food"]["servings"] == 3
    assert by_kind["post_meal_dip_pattern"]["rule_name"] == "post_meal_glucose_dip"
    # Low TIR is a variability finding, not a sleep one.
    assert by_kind["low_tir"]["rule_name"] == "personal_glycaemic_variability"
    assert by_kind["post_meal_dip_pattern"]["count"] >= 2

    # run_full_scan integrates glucose and stays JSON-serialisable
    full = scanner.run_full_scan()
    assert "glucose" in full and len(full["glucose"]) == len(findings)
    json.dumps(full)


# ==================================================================
# P3-8: Portable prompt meals & glucose responses
# ==================================================================
def test_portable_prompt_omits_meals_section_when_empty(sample_db):
    settings = Settings(
        _env_file=None,
        sqlite_db_path=sample_db,
        anthropic_api_key="sk-ant-test",
        display_name="Dan",
        biological_sex="Male",
    )
    agent = HealthAgent(settings)
    try:
        prompt = agent.build_portable_prompt(message="How am I doing?", snapshot_days=7)
        assert "## Meals & glucose responses" not in prompt
    finally:
        agent.close()


def test_portable_prompt_includes_meals_and_glucose_rules_when_present(sample_db):
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    start = today - timedelta(days=3)
    vals = [5.3] * (96 * 4)
    # Spike after lunch on day 2
    idx = 2 * 96 + 12 * 4
    vals[idx + 1 : idx + 5] = [6.4, 7.5, 7.9, 6.8]
    glucose.upsert_readings(sample_db, _cgm_rows(start, vals))
    lunch_dt = start + timedelta(days=2, hours=12)
    meals.save_meal(
        sample_db,
        {
            "eaten_at": lunch_dt.strftime("%Y-%m-%dT%H:%M"),
            "description": "Sourdough toast",
            "carbs_g": 45,
            "protein_g": 12,
        },
    )

    settings = Settings(
        _env_file=None,
        sqlite_db_path=sample_db,
        anthropic_api_key="sk-ant-test",
        display_name="Dan",
        biological_sex="Male",
        glucose_units="mgdl",
    )
    agent = HealthAgent(settings)
    try:
        prompt = agent.build_portable_prompt(message="How did my meals affect glucose?", snapshot_days=7)
        assert "## Meals & glucose responses" in prompt
        assert "Sourdough toast" in prompt
        assert "mg/dL" in prompt
        assert "rise_mgdl" in prompt
        # Glucose KB rules must survive KB subsetting when glucose/meal data is present
        assert "post_meal_glucose_dip" in prompt
        assert "personal_glycaemic_variability" in prompt
        assert "cgm_accuracy_caveats" in prompt
        # Section appears right after Workouts when workouts exist
        if "## Workouts" in prompt:
            assert prompt.index("## Workouts") < prompt.index("## Meals & glucose responses")
    finally:
        agent.close()


def test_scan_glucose_ignores_partial_today(tmp_path):
    """A volatile part-day today must not raise CV / TIR findings."""
    db = str(tmp_path / "today.db")
    now = datetime.now(timezone.utc)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = today - timedelta(days=8)
    vals = [5.3] * (96 * 8)  # 8 calm complete days
    # Today: calm night, then swinging 4.0 <-> 10.0 from 08:00 (daytime, so the
    # swings are not filtered as compression lows); 14 h passes coverage.
    vals += [5.3] * 32 + [4.0 if i % 2 else 10.0 for i in range(24)]
    glucose.upsert_readings(db, _cgm_rows(start, vals))
    kinds = {f["kind"] for f in _make_scanner(db).scan_glucose()}
    assert "high_cv" not in kinds and "low_tir" not in kinds
