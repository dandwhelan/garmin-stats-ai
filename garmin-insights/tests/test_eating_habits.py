"""Habit log: what is usually eaten when, and the usual sitting times."""

from __future__ import annotations

from datetime import datetime, timedelta

from garmin_insights.insights import eating_habits, meals

# A Thursday, so the fortnight before it has ten weekdays and two weekends.
NOW = datetime(2026, 12, 3, 8, 0)


def _log(db, when: datetime, description: str, **macros):
    meals.save_meal(db, {"eaten_at": when.strftime("%Y-%m-%dT%H:%M"),
                         "description": description, **macros})


def _seed(db):
    for back in range(1, 15):
        day = NOW - timedelta(days=back)
        if day.weekday() < 5:
            _log(db, day.replace(hour=7, minute=45), "Yogurt and granola", kcal=320, carbs_g=40)
            _log(db, day.replace(hour=7, minute=50), "Latte", kcal=130, carbs_g=10)
            _log(db, day.replace(hour=12, minute=30), "Chicken wrap", kcal=450)
        else:
            _log(db, day.replace(hour=10, minute=0), "Pancakes", kcal=500)
        _log(db, day.replace(hour=19, minute=30), "Pasta", kcal=700)


def test_usuals_follow_the_time_of_day(tmp_path):
    db = str(tmp_path / "g.db")
    _seed(db)
    morning = eating_habits.usual_meals(db, "2026-12-03T08:00")
    assert {morning[0]["description"], morning[1]["description"]} == {"Yogurt and granola", "Latte"}
    assert morning[0]["usual_time"] in ("07:45", "07:50")
    evening = eating_habits.usual_meals(db, "2026-12-03T19:00")
    assert evening[0]["description"] == "Pasta"
    assert eating_habits.usual_meals(db, "2026-12-03T12:45")[0]["description"] == "Chicken wrap"


def test_usuals_follow_the_kind_of_day(tmp_path):
    db = str(tmp_path / "g.db")
    _seed(db)
    # Saturday 09:00 sits between the weekday breakfast and the weekend one.
    saturday = eating_habits.usual_meals(db, "2026-12-05T09:00")
    assert saturday[0]["description"] == "Pancakes"
    thursday = eating_habits.usual_meals(db, "2026-12-03T09:00")
    assert thursday[0]["description"] != "Pancakes"
    assert sum(thursday[0]["days"][5:]) == 0


def test_usual_carries_one_portion_and_its_partners(tmp_path):
    db = str(tmp_path / "g.db")
    _seed(db)
    _log(db, NOW - timedelta(days=1, hours=-13), "Tacos", kcal=330, carbs_g=60, servings=3)
    tacos = next(u for u in eating_habits.usual_meals(db, "2026-12-03T21:00", limit=20)
                 if u["description"] == "Tacos")
    assert tacos["servings"] == 1 and tacos["kcal"] == 110 and tacos["carbs_g"] == 20
    yogurt = next(u for u in eating_habits.usual_meals(db, "2026-12-03T08:00")
                  if u["description"] == "Yogurt and granola")
    assert yogurt["with"] == ["Latte"]
    assert "with" not in next(u for u in eating_habits.usual_meals(db, "2026-12-03T19:00")
                              if u["description"] == "Pasta")


def test_already_logged_food_is_not_offered_again(tmp_path):
    db = str(tmp_path / "g.db")
    _seed(db)
    _log(db, NOW.replace(hour=7, minute=40), "Latte", kcal=130)
    names = [u["description"] for u in eating_habits.usual_meals(db, "2026-12-03T08:00")]
    assert "Latte" not in names and "Yogurt and granola" in names


def test_habits_give_usual_times_per_weekday(tmp_path):
    db = str(tmp_path / "g.db")
    _seed(db)
    _log(db, NOW.replace(hour=7, minute=40), "Latte")
    h = eating_habits.eating_habits(db, "2026-12-03T09:00")
    assert h["weekday"] == "Thursday" and h["basis"] == "weekday"
    today = {e["slot"]: e for e in h["today"]}
    assert today["morning"]["time"] == "07:45" and today["morning"]["logged"] is True
    assert today["midday"]["time"] == "12:30" and today["midday"]["logged"] is False
    assert h["next"]["slot"] == "midday"
    assert [e["slot"] for e in h["by_weekday"]["5"]] == ["morning", "evening"]
    assert h["by_weekday"]["5"][0]["time"] == "10:00"
    # Today is not part of what is usual: 14 past days, 10 of them with 3 sittings.
    assert h["days_logged"] == 14 and h["sittings"] == 10 * 3 + 4 * 2
    assert h["grid"][3][7] == 2 and h["grid"][5][10] == 2


def test_one_day_of_logs_pools_the_same_kind_of_day(tmp_path):
    db = str(tmp_path / "g.db")
    for back in (1, 2):  # Wednesday and Tuesday only
        day = NOW - timedelta(days=back)
        _log(db, day.replace(hour=8, minute=0), "Porridge")
    h = eating_habits.eating_habits(db, "2026-12-03T06:00")
    assert h["basis"] == "weekdays"
    assert h["today"][0]["slot"] == "morning" and h["today"][0]["time"] == "08:00"


def test_empty_log_and_midnight(tmp_path):
    db = str(tmp_path / "g.db")
    assert eating_habits.usual_meals(db) == []
    h = eating_habits.eating_habits(db)
    assert h["today"] == [] and h["next"] is None and h["basis"] is None
    assert eating_habits._hhmm(eating_habits._circular_median([23.5, 0.5])) == "00:00"
    assert eating_habits.slot_of(23.0) == "late" and eating_habits.slot_of(2.0) == "late"


def test_usuals_endpoint(api_client):
    day = datetime.now() - timedelta(days=2)
    for back in (2, 3, 4):
        d = (datetime.now() - timedelta(days=back)).strftime("%Y-%m-%d")
        api_client.post("/api/meals", json={"user": "default", "eaten_at": f"{d}T08:00",
                                            "description": "Skyr and granola", "kcal": 410})
    r = api_client.get(f"/api/meals/usuals?user=default&at={day:%Y-%m-%d}T08:10&limit=5")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["usuals"] == []  # logged within 90 min of that moment already
    r = api_client.get("/api/meals/usuals?user=default&at="
                       f"{datetime.now():%Y-%m-%d}T08:10")
    body = r.json()
    assert body["usuals"][0]["description"] == "Skyr and granola"
    assert body["usuals"][0]["kcal"] == 410 and body["usuals"][0]["n"] == 3
    assert "grid" in body["habits"] and body["units"]
