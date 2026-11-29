"""Tests for Phase 3 P3-3 peak-time-of-day hourly performance/energy curve."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from garmin_insights.insights import glucose, overnight, peak_time
from garmin_insights.insights.peak_time import compute_peak_time_profile


@pytest.fixture(autouse=True)
def _utc_zone(monkeypatch):
    """Pin local time to UTC so local-day/hour buckets equal UTC."""
    monkeypatch.setenv("TZ", "UTC")
    overnight._system_zone.cache_clear()
    yield
    overnight._system_zone.cache_clear()


def _create_garmin_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS stress_intraday (
            time TEXT,
            device TEXT,
            stress_level INTEGER,
            PRIMARY KEY (time, device)
        );
        CREATE TABLE IF NOT EXISTS body_battery_intraday (
            time TEXT,
            device TEXT,
            body_battery_level INTEGER,
            PRIMARY KEY (time, device)
        );
        """
    )


def _create_checkins_table(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS checkins (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            checked_at TEXT NOT NULL,
            energy INTEGER
        );
        """
    )


def test_planted_peak_and_slump_all_four_signals(tmp_path):
    """Planted 10:00-12:00 peak and 14:00-16:00 slump across 7 days with all 4 signals."""
    db = str(tmp_path / "full.db")
    conn = sqlite3.connect(db)
    _create_garmin_tables(conn)
    _create_checkins_table(conn)

    # Seed 2 warm-up days before the window so none of the 7 target days are
    # flagged as early-sensor (first 24h of a Libre session).
    start_day = datetime(2026, 11, 1, tzinfo=timezone.utc)
    glucose_rows: list[dict] = []
    for pre_day in (-2, -1):
        base = start_day + timedelta(days=pre_day)
        for h in range(24):
            for minute in (0, 15, 30, 45):
                ts = base + timedelta(hours=h, minutes=minute)
                glucose_rows.append({
                    "time": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "source": "nightscout",
                    "mg_dl": round(5.4 * glucose.MGDL_PER_MMOL, 1),
                    "sensor_id": "S1",
                })

    stress_rows: list[tuple[str, str, int]] = []
    bb_rows: list[tuple[str, str, int]] = []
    checkin_rows: list[tuple[str, int]] = []

    for d in range(7):
        day_dt = start_day + timedelta(days=d)
        jitter = (d % 3) - 1  # -1, 0, +1 for realistic day-to-day spread
        for h in range(6, 24):
            ts_iso = (day_dt + timedelta(hours=h, minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
            local_iso = (day_dt + timedelta(hours=h, minutes=15)).strftime("%Y-%m-%dT%H:%M")

            if h in (10, 11):
                # Peak window: high energy, rock-solid glucose, low stress, high body battery
                energy = 5
                stress = 14 + jitter * 2
                bb = 90 + jitter * 2
                mmol_pts = [5.1, 5.15, 5.12, 5.14]
            elif h in (14, 15):
                # Slump window: low energy, volatile out-of-range glucose, high stress, low BB
                energy = 1 if d % 2 == 0 else 2
                stress = 76 + jitter * 3
                bb = 28 + jitter * 2
                mmol_pts = [4.6, 8.9 + 0.1 * jitter, 9.6, 4.1]
            else:
                # Neutral baseline
                energy = 3
                stress = 38 + jitter * 2
                bb = 62 + jitter * 2
                mmol_pts = [5.4, 5.7, 5.5, 5.8]

            checkin_rows.append((local_iso, energy))
            stress_rows.append((ts_iso, "watch", stress))
            bb_rows.append((ts_iso, "watch", bb))

            for idx, mmol in enumerate(mmol_pts):
                gts = day_dt + timedelta(hours=h, minutes=idx * 15)
                glucose_rows.append({
                    "time": gts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "source": "nightscout",
                    "mg_dl": round(mmol * glucose.MGDL_PER_MMOL, 1),
                    "sensor_id": "S1",
                })

    conn.executemany("INSERT INTO stress_intraday VALUES (?,?,?)", stress_rows)
    conn.executemany("INSERT INTO body_battery_intraday VALUES (?,?,?)", bb_rows)
    conn.executemany("INSERT INTO checkins (checked_at, energy) VALUES (?,?)", checkin_rows)
    conn.commit()
    conn.close()

    glucose.upsert_readings(db, glucose_rows)

    result = compute_peak_time_profile(db, "2026-11-01", "2026-11-07")

    assert result["available"] is True
    assert result["start"] == "2026-11-01"
    assert result["end"] == "2026-11-07"
    assert result["days_covered"] == 7
    assert result["signals_used"] == [
        "checkin_energy",
        "glucose_stability",
        "stress",
        "body_battery",
    ]
    assert result["peak_window"] is not None
    assert result["slump_window"] is not None
    assert result["peak_window"]["start_hour"] in (9, 10, 11)
    assert result["peak_window"]["end_hour"] == result["peak_window"]["start_hour"] + 2
    assert result["slump_window"]["start_hour"] in (14, 15)
    assert result["slump_window"]["end_hour"] == result["slump_window"]["start_hour"] + 2
    assert result["peak_window"]["index"] > result["slump_window"]["index"]

    assert len(result["hours"]) == 18
    assert [h["hour"] for h in result["hours"]] == list(range(6, 24))
    for h in result["hours"]:
        assert h["n_days"] == 7
        assert h["index"] is not None
        assert 0.0 <= h["ci_low"] <= h["index"] <= h["ci_high"] <= 100.0
        assert h["stress_avg"] is not None
        assert h["body_battery_avg"] is not None
        assert h["energy_avg"] is not None
        assert h["glucose_tir_pct"] is not None
        assert h["glucose_sd_mmol"] is not None

    by_h = {h["hour"]: h for h in result["hours"]}
    assert by_h[10]["energy_avg"] == 5.0
    assert by_h[10]["glucose_tir_pct"] == 100.0
    assert by_h[14]["glucose_tir_pct"] < 70.0
    assert by_h[14]["glucose_sd_mmol"] > by_h[10]["glucose_sd_mmol"]


def test_garmin_only_filters_negative_stress_sentinels(tmp_path):
    """Garmin-only DB (no glucose_readings or checkins tables) recovers peak/slump
    and drops negative stress sentinels (-1, -2)."""
    db = str(tmp_path / "garmin_only.db")
    conn = sqlite3.connect(db)
    _create_garmin_tables(conn)

    start_day = datetime(2026, 11, 1, tzinfo=timezone.utc)
    stress_rows: list[tuple[str, str, int]] = []
    bb_rows: list[tuple[str, str, int]] = []

    for d in range(6):
        day_dt = start_day + timedelta(days=d)
        jitter = (d % 3) - 1
        for h in range(6, 24):
            ts_main = (day_dt + timedelta(hours=h, minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
            if h in (10, 11):
                stress = 15 + jitter
                bb = 92 + jitter
            elif h in (14, 15):
                stress = 80 + jitter * 2
                bb = 25 + jitter
                # Inject heavy -1 / -2 sentinels during slump hours; if not
                # filtered they would collapse mean stress toward zero.
                for m, sentinel in ((15, -1), (25, -2), (35, -1), (45, -2)):
                    ts_bad = (day_dt + timedelta(hours=h, minutes=m)).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    )
                    stress_rows.append((ts_bad, "watch", sentinel))
            elif h >= 22:
                # Late bedtime wind-down: low BB shouldn't mask the daytime slump.
                stress = 85
                bb = 10
            else:
                stress = 38 + jitter
                bb = 60 + jitter

            stress_rows.append((ts_main, "watch", stress))
            bb_rows.append((ts_main, "watch", bb))

    conn.executemany("INSERT INTO stress_intraday VALUES (?,?,?)", stress_rows)
    conn.executemany("INSERT INTO body_battery_intraday VALUES (?,?,?)", bb_rows)
    conn.commit()
    conn.close()

    result = compute_peak_time_profile(db, "2026-11-01", "2026-11-06")

    assert result["available"] is True
    assert result["days_covered"] == 6
    assert result["signals_used"] == ["stress", "body_battery"]
    assert result["peak_window"]["start_hour"] in (9, 10, 11)
    assert result["slump_window"]["start_hour"] in (14, 15)

    by_h = {h["hour"]: h for h in result["hours"]}
    assert by_h[14]["stress_avg"] == pytest.approx(80.0, abs=2.0)
    assert by_h[14]["energy_avg"] is None
    assert by_h[14]["glucose_tir_pct"] is None
    assert by_h[14]["ci_low"] <= by_h[14]["index"] <= by_h[14]["ci_high"]


def test_empty_db_returns_unavailable(tmp_path):
    """An empty SQLite DB (no tables) returns available=False without raising."""
    db = str(tmp_path / "empty.db")
    sqlite3.connect(db).close()

    result = compute_peak_time_profile(db, "2026-11-01", "2026-11-07")

    assert result["available"] is False
    assert result["start"] == "2026-11-01"
    assert result["end"] == "2026-11-07"
    assert result["days_covered"] == 0
    assert result["signals_used"] == []
    assert result["peak_window"] is None
    assert result["slump_window"] is None
    assert result["hours"] == []

    # Missing DB file path also returns cleanly without creating a stray file.
    missing = str(tmp_path / "does_not_exist.db")
    res_missing = compute_peak_time_profile(missing, "2026-11-01", "2026-11-07")
    assert res_missing["available"] is False


def test_insufficient_hours_returns_unavailable(tmp_path):
    """Fewer than 4 distinct waking hours with data reports available=False."""
    db = str(tmp_path / "sparse.db")
    conn = sqlite3.connect(db)
    _create_garmin_tables(conn)
    for h in (9, 10, 11):
        conn.execute(
            "INSERT INTO stress_intraday VALUES (?,?,?)",
            (f"2026-11-02T{h:02d}:00:00Z", "watch", 20 + h),
        )
    conn.commit()
    conn.close()

    result = compute_peak_time_profile(db, "2026-11-01", "2026-11-07")
    assert result["available"] is False
    assert result["signals_used"] == ["stress"]
    assert result["peak_window"] is None
    assert result["slump_window"] is None


def test_real_world_monotonic_bb_decay_and_sleep_hours(tmp_path):
    """Monotonic daytime Body Battery decay and sleeping 06:00-07:00 must not
    mask the real daytime waking peak (11:00-13:00) and afternoon slump (13:00-15:00)."""
    db = str(tmp_path / "realistic.db")
    conn = sqlite3.connect(db)
    _create_garmin_tables(conn)
    conn.execute("CREATE TABLE sleep_summary (time TEXT PRIMARY KEY)")

    start_day = datetime(2026, 11, 1, tzinfo=timezone.utc)
    stress_rows = []
    bb_rows = []
    for d in range(7):
        day_dt = start_day + timedelta(days=d)
        conn.execute(
            "INSERT INTO sleep_summary VALUES (?)",
            ((day_dt + timedelta(hours=7, minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ"),),
        )
        for h in range(6, 24):
            ts = (day_dt + timedelta(hours=h, minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
            # Linear BB decay from 75 at 07:00 down to 20 at 22:00 (recharging at 06:00)
            bb = 70 if h == 6 else max(15, 75 - (h - 7) * 4)
            if h in (6, 7):
                stress = 16  # asleep
            elif h in (11, 12):
                stress = 22  # real waking peak
            elif h in (13, 14):
                stress = 52  # real post-lunch slump
            else:
                stress = 35
            stress_rows.append((ts, "watch", stress))
            bb_rows.append((ts, "watch", bb))

    conn.executemany("INSERT INTO stress_intraday VALUES (?,?,?)", stress_rows)
    conn.executemany("INSERT INTO body_battery_intraday VALUES (?,?,?)", bb_rows)
    conn.commit()
    conn.close()

    res = compute_peak_time_profile(db, "2026-11-01", "2026-11-07")
    assert res["available"] is True
    assert res["wake_hour"] == 8
    assert res["peak_window"]["start_hour"] == 11
    assert res["slump_window"]["start_hour"] == 13



def test_post_workout_stress_is_masked(tmp_path):
    db = str(tmp_path / "workout.db")
    conn = sqlite3.connect(db)
    _create_garmin_tables(conn)
    conn.execute("CREATE TABLE activity_summary (time TEXT, elapsed_duration REAL)")
    conn.execute("INSERT INTO activity_summary VALUES (?, ?)", ("2026-11-03T16:00:00+00:00", 3600))
    rows = [(f"2026-11-03T{h:02d}:{m:02d}:00+00:00", "W", 20) for h in range(9, 20) for m in (0, 30)]
    rows = [(t, d, 70 if t.startswith("2026-11-03T17:") else v) for t, d, v in rows]  # post-walk spike
    conn.executemany("INSERT INTO stress_intraday VALUES (?,?,?)", rows)
    conn.commit()
    conn.close()
    windows = peak_time._activity_mask_windows(db, "2026-11-03", "2026-11-03")
    masked = peak_time._load_garmin_intraday(db, "stress_intraday", "stress_level", "2026-11-03", "2026-11-03",
                                             exclude_windows=windows)
    raw = peak_time._load_garmin_intraday(db, "stress_intraday", "stress_level", "2026-11-03", "2026-11-03")
    assert raw.loc[raw["hour"] == 17, "value"].iloc[0] == 70
    # 17:00 (end of walk) and 17:30 (end + 30 min) are both masked out.
    assert 17 not in set(masked["hour"])
    assert set(masked["hour"]) == set(raw["hour"]) - {16, 17}
