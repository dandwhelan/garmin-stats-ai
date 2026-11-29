"""Journal → Food: plant extraction, weekly plant points, daily totals vs
targets, and the /api/nutrition endpoint."""

from __future__ import annotations

from datetime import datetime

from garmin_insights.insights import meals, nutrition


def _names(text):
    return [p["name"] for p in nutrition.extract_plants(text)]


def test_extract_plants_handles_phrases_before_their_words():
    assert _names("Cherry tomatoes, basil and mozzarella") == ["Tomato", "Basil"]
    assert _names("Steak with peppercorn sauce, sweet potato fries") == ["Sweet potato", "Black pepper"]
    assert _names("2 garlic cloves, ajvar/pepper spread") == ["Garlic", "Pepper"]
    assert _names("pumpkin seeds and roast pumpkin") == ["Pumpkin seed", "Pumpkin"]


def test_extract_plants_ignores_refined_grains_flavours_and_negation():
    assert _names("White rice, pasta, sourdough bread, cornflakes") == []
    assert _names("orange-flavoured squash") == []
    assert _names("burger, no onion") == []
    assert _names("Honeycomb cluster, sausage, coffee") == []
    assert _names("brown rice with peanuts") == ["Peanut", "Brown rice"]
    assert _names("fruit salad with grapes") == ["Grapes"]


def test_meal_plants_reads_estimate_items():
    meal = {"description": "Lunch", "estimate_json": '{"items": [{"name": "Hummus"}, {"name": "Carrot sticks"}]}'}
    assert [p["name"] for p in nutrition.meal_plants(meal)] == ["Chickpeas", "Carrot"]


def test_plant_weeks_counts_distinct_plants_with_quarter_herbs(tmp_path):
    db = str(tmp_path / "m.db")
    meals.save_meal(db, {"eaten_at": "2026-11-23T08:00", "description": "Porridge with banana and cinnamon"})
    meals.save_meal(db, {"eaten_at": "2026-11-25T13:00", "description": "Banana, apple and oats"})  # repeats
    meals.save_meal(db, {"eaten_at": "2026-11-30T08:00", "description": "Kiwi"})  # next Monday
    weeks = nutrition.plant_weeks(db, "2026-11-29", weeks=2)
    assert [w["start"] for w in weeks] == ["2026-11-16", "2026-11-23"]
    this = weeks[-1]
    assert this["count"] == 4  # oats, banana, apple, cinnamon
    assert this["points"] == 3.25
    assert this["by_category"]["herb_spice"] == 1
    assert this["days_logged"] == 2
    assert weeks[0]["count"] == 0


def test_targets_prefer_garmin_goal_and_weight():
    t = nutrition.targets("Male", 80, {"calories": 2350, "adjusted": 2596})
    assert t["kcal"]["value"] == 2596 and "Garmin" in t["kcal"]["source"]
    assert t["protein_g"]["value"] == 60 and t["protein_g"]["kind"] == "min"
    assert t["fat_g"]["value"] == round(2596 * 0.35 / 9) and t["fat_g"]["kind"] == "max"
    assert t["carbs_g"]["value"] == round(2596 * 0.5 / 4)
    t2 = nutrition.targets("Female")
    assert t2["kcal"]["value"] == 2000 and t2["protein_g"]["value"] == 45
    assert t2["fibre_g"]["value"] == 30 and t2["sugar_g"]["value"] == 90


def test_day_review_totals_and_missing(tmp_path):
    db = str(tmp_path / "m.db")
    meals.save_meal(db, {"eaten_at": "2026-11-29T08:00", "description": "Kiwi",
                         "kcal": 46, "carbs_g": 11, "fibre_g": 2.2, "protein_g": 0.8})
    meals.save_meal(db, {"eaten_at": "2026-11-29T13:00", "description": "Toast", "kcal": 200})
    r = nutrition.day_review(db, "2026-11-29")
    assert r["totals"]["kcal"] == 246.0
    assert r["totals"]["fibre_g"] == 2.2
    assert r["missing"]["fibre_g"] == 1 and r["missing"]["kcal"] == 0
    assert r["meals"][0]["plants"] == ["Kiwi"] and r["meals"][0]["time"] == "08:00"


def test_nutrition_api(api_client, sample_settings):
    today = datetime.now().strftime("%Y-%m-%d")
    r = api_client.post("/api/meals", json={
        "user": "default", "eaten_at": f"{today}T08:00",
        "description": "Porridge with blueberries and walnuts", "kcal": 350, "protein_g": 12, "fibre_g": 7})
    assert r.status_code == 200, r.text
    data = api_client.get(f"/api/nutrition?user=default&date={today}").json()
    assert data["totals"]["kcal"] == 350.0
    assert data["targets"]["kcal"]["value"] == 2000  # sample user is female, no Garmin goal
    assert data["garmin_goal"] is None
    assert data["plants"]["this_week"]["count"] == 3
    assert len(data["plants"]["weeks"]) == 8
    assert "items" not in data["plants"]["weeks"][0]
    assert api_client.get("/api/nutrition?user=default&date=nope").status_code == 400


def test_every_plant_has_a_chinese_name():
    import re
    from pathlib import Path

    js = (Path(nutrition.__file__).parent.parent / "web" / "static" / "i18n.js").read_text(encoding="utf-8")
    keys = set(re.findall(r"'((?:[^'\\]|\\.)*)'\s*:", js))
    missing = [name for name, _, _ in nutrition._PLANTS if name not in keys]
    missing += [label for label in nutrition.CATEGORY_LABELS.values() if label not in keys]
    assert not missing, missing
