"""The suite runs in UTC whatever zone the machine is in (see conftest), and
``set_tz`` moves both ways the code reads the zone at once."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from garmin_insights.insights import overnight

_JULY_NOON = datetime(2026, 7, 1, 12, tzinfo=timezone.utc)


def test_suite_runs_in_utc_on_both_clock_paths():
    assert _JULY_NOON.astimezone().utcoffset() == timedelta(0)  # libc
    assert overnight._system_zone() == ZoneInfo("UTC")          # cached IANA zone


def test_set_tz_moves_both_paths_together(set_tz):
    set_tz("Europe/London")
    assert _JULY_NOON.astimezone().utcoffset() == timedelta(hours=1)
    assert overnight._system_zone() == ZoneInfo("Europe/London")


def test_the_next_test_is_back_in_utc():
    assert _JULY_NOON.astimezone().utcoffset() == timedelta(0)
    assert overnight._system_zone() == ZoneInfo("UTC")
