"""Fixes found by reading a week of real meal and glucose data."""
import numpy as np
import pandas as pd

from garmin_insights.insights import meal_factors, meals


def _curve(points):
    """1-minute curve through (minute offset from 12:00, mmol) knots."""
    t0 = pd.Timestamp("2026-12-01T12:00")
    mins = np.arange(points[0][0], points[-1][0] + 1)
    vals = np.interp(mins, [p[0] for p in points], [p[1] for p in points])
    return pd.Series(vals, index=[t0 + pd.Timedelta(minutes=int(m)) for m in mins]), t0


def test_response_cut_short_by_a_sensor_gap_is_kept_as_a_lower_bound():
    # Readings stop 45 min after eating, with the climb already on record.
    curve, t0 = _curve([(-40, 4.2), (0, 4.2), (45, 9.3)])
    r = meals.meal_response(curve, t0, 1.0)
    assert r["incomplete"] is True and "partial" not in r
    assert r["rise_mmol"] == 5.1
    assert "incomplete" in meals.CONFOUNDING_FLAGS     # shown, never ranked


def test_response_with_no_reading_before_eating_uses_the_first_after():
    curve, t0 = _curve([(25, 5.1), (60, 8.5), (120, 5.0)])
    r = meals.meal_response(curve, t0, 1.0)
    assert r["incomplete"] is True and 5.1 <= r["baseline_mmol"] <= 5.3 and r["peak_mmol"] == 8.5


def test_a_few_stray_readings_are_still_no_response():
    curve, t0 = _curve([(-40, 4.2), (0, 4.2), (10, 4.4)])
    assert meals.meal_response(curve, t0, 1.0) is None


def test_full_window_is_not_marked_incomplete():
    curve, t0 = _curve([(-40, 5.0), (0, 5.0), (45, 7.0), (240, 5.0)])
    assert "incomplete" not in meals.meal_response(curve, t0, 1.0)


def test_rise_peaking_as_a_meal_is_logged_is_not_unlogged():
    # Climb starts 06:30, peaks 07:30; breakfast logged 07:37, outside the
    # hour around the start but obviously the cause.
    t = pd.Timestamp("2026-12-04T06:30")
    idx = pd.date_range("2026-12-04T05:00", "2026-12-04T10:00", freq="5min")
    vals = np.interp((idx - t).total_seconds() / 60, [-90, 0, 60, 120, 210], [4.2, 4.2, 6.5, 5.0, 5.0])
    curve = pd.Series(vals, index=idx)
    assert meals.unlogged_rises(curve, [], [], "2026-12-04", "2026-12-04")
    assert not meals.unlogged_rises(curve, [pd.Timestamp("2026-12-04T07:37")], [],
                                    "2026-12-04", "2026-12-04")


def test_beer_is_its_own_carb_source():
    assert meal_factors.carb_sources("Pale ale") == ["alcohol"]
    assert "alcohol" not in meal_factors.carb_sources("Ginger and turmeric kombucha")
