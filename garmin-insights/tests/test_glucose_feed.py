"""A quiet glucose feed is reported; a known food saved without numbers gets its own."""
from datetime import datetime, timedelta, timezone

from garmin_insights.insights import glucose, meals


def _reading(db, when):
    glucose.upsert_readings(db, [{"time": when.strftime("%Y-%m-%dT%H:%M:%SZ"), "source": "nightscout",
                                  "mg_dl": 99.0}])


def test_feed_status(tmp_path):
    db = str(tmp_path / "g.db")
    assert glucose.feed_status(db) == {"available": False}
    now = datetime(2026, 12, 8, 22, 0, tzinfo=timezone.utc)
    _reading(db, now - timedelta(minutes=5))
    live = glucose.feed_status(db, now)
    assert live["stale"] is False and live["minutes_since"] == 5
    assert glucose.feed_status(db, now + timedelta(hours=36))["stale"] is True
    # weeks later the sensor has simply finished: nothing to nag about
    assert glucose.feed_status(db, now + timedelta(days=30))["stale"] is False


def test_known_macros_come_from_the_same_food(tmp_path):
    db = str(tmp_path / "m.db")
    for day in (1, 2):
        meals.save_meal(db, {"eaten_at": f"2026-12-0{day}T16:00", "description": "Banana",
                             "carbs_g": 27, "kcal": 105})
    assert meals.known_macros(db, "banana") == {"carbs_g": 27.0, "kcal": 105.0}
    assert meals.known_macros(db, "Banana", servings=2)["carbs_g"] == 54.0
    assert meals.known_macros(db, "Banana bread") == {}       # a different food
    assert meals.known_macros(db, "Mystery stew") == {}
