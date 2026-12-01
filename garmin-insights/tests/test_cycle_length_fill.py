"""cycle_length is derived from consecutive cycle starts.

Garmin's daily cycle payload has predictedCycleLength but no cycleLength, so
without this every cycle after the initial backfill stored NULL and the
charts showed the prediction instead of the real length.
"""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta

import pytest

pytest.importorskip("garmin_grafana", reason="garmin-grafana not installed")

from garmin_grafana.sqlite_manager import GarminDB  # noqa: E402


def _cycle_points(start: date, days: int, cycle_length=None, predicted=28):
    for i in range(days):
        d = start + timedelta(days=i)
        yield {
            "measurement": "MenstrualCycle",
            "time": f"{d.isoformat()}T00:00:00+00:00",
            "tags": {"Device": "watch"},
            "fields": {
                "date": d.isoformat(),
                "cycleStartDate": start.isoformat(),
                "currentDayOfCycle": i + 1,
                "cycleLength": cycle_length,
                "predictedCycleLength": predicted,
            },
        }


def _lengths(path):
    con = sqlite3.connect(path)
    rows = con.execute(
        "SELECT cycle_start_date, GROUP_CONCAT(DISTINCT IFNULL(cycle_length, 'null')) "
        "FROM menstrual_cycle GROUP BY 1 ORDER BY 1"
    ).fetchall()
    con.close()
    return dict(rows)


def test_finished_cycles_get_their_real_length(tmp_path):
    path = str(tmp_path / "g.db")
    db = GarminDB(path)
    a, b, c = date(2026, 5, 22), date(2026, 6, 24), date(2026, 7, 24)
    db.insert_points([*_cycle_points(a, 33), *_cycle_points(b, 30), *_cycle_points(c, 5)])
    assert _lengths(path) == {
        "2026-05-22": "33",
        "2026-06-24": "30",
        "2026-07-24": "null",  # current cycle: not finished, stays on the prediction
    }


def test_refetching_a_day_does_not_leave_it_blank(tmp_path):
    path = str(tmp_path / "g.db")
    db = GarminDB(path)
    a, b = date(2026, 5, 22), date(2026, 6, 24)
    db.insert_points([*_cycle_points(a, 33), *_cycle_points(b, 3)])
    # The fetcher re-pulls recent days; Garmin sends cycleLength=None again.
    db.insert_points(list(_cycle_points(a, 33))[-2:])
    assert _lengths(path)["2026-05-22"] == "33"


def test_garmin_value_kept_and_implausible_gap_left_null(tmp_path):
    path = str(tmp_path / "g.db")
    db = GarminDB(path)
    a, b, c = date(2026, 1, 1), date(2026, 1, 26), date(2026, 6, 1)
    db.insert_points([
        *_cycle_points(a, 3, cycle_length=24),  # Garmin-supplied: never overwritten
        *_cycle_points(b, 3),                   # next start 126 days later: tracking gap
        *_cycle_points(c, 3),
    ])
    lengths = _lengths(path)
    assert lengths["2026-01-01"] == "24"
    assert lengths["2026-01-26"] == "null"
