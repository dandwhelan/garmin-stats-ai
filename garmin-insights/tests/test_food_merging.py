"""Similar food names count as one food; overlap only when it can matter."""
from datetime import datetime, timezone


from garmin_insights.insights import meal_factors, meals
from tests.test_meals import START, _meal, _seed_events_curve


def test_amounts_varieties_and_plurals_do_not_make_a_new_food():
    assert meals.food_key("Pink lady apple") == meals.food_key("One medium red-yellow apple") == "apple"
    assert meals.food_key("A whole kiwi fruit") == "kiwi"
    assert meals.food_key("Nature Valley Bar (40g)") == meals.food_key("nature valley bars")
    assert meals.food_key("Yoghurt with berries") == meals.food_key("Berry yogurt")
    assert meals.food_key("Taco ×3") == meals.food_key("taco")
    # ...but colour still tells real foods apart
    assert meals.food_key("Red wine") != meals.food_key("White wine")
    assert meals.food_key("Apple pie") != "apple"
    assert meals.food_key("2") == "2"                      # nothing but an amount: kept


def test_near_identical_descriptions_merge_into_the_most_logged():
    full, short = "Yogurt with granola and berries + Latte", "Yogurt with granola + Latte"
    merged = meals.merge_food_keys([(full, 48.5), (full, 48.5), (short, 43.0),
                                    ("Yogurt with granola and berries + White coffee", 41.0),
                                    ("Latte", 10.5)])
    assert merged[meals.food_key(short)] == meals.food_key(full)
    assert len(set(merged.values())) == 3                  # white-coffee version and latte stay apart


def test_same_words_with_very_different_carbs_stay_apart():
    merged = meals.merge_food_keys([("Chicken rice salad bowl deluxe", 90.0),
                                    ("Chicken rice salad deluxe wrap", 30.0)])
    assert len(set(merged.values())) == 2


def test_food_summary_ranks_merged_names_as_one_food():
    def occ(desc, rise, key):
        return {"description": desc, "food_key": key, "eaten_at": "2026-12-01T11:00",
                "response": {"rise_mmol": rise, "iauc_mmol_h": 1.0, "flags": []}}
    foods = meals.food_summary([occ("Pink lady apple", 4.5, "apple"), occ("Pink lady apple", 3.2, "apple"),
                                occ("One medium red-yellow apple", 3.6, "apple")])
    assert len(foods) == 1
    f = foods[0]
    assert f["description"] == "Pink lady apple" and f["servings"] == 3 and f["reliable"]
    assert f["also_logged_as"] == ["One medium red-yellow apple"] and f["keys"] == ["apple"]


def test_meal_after_the_peak_does_not_spoil_the_rise(tmp_path):
    db = str(tmp_path / "o.db")
    snack, lunch = datetime(2026, 11, 2, 11, 0, tzinfo=timezone.utc), datetime(2026, 11, 2, 12, 30, tzinfo=timezone.utc)
    _seed_events_curve(db, START, days=3, events=[{"at": snack, "amp": 3.0, "peak_at": 40},
                                                  {"at": lunch, "amp": 2.0}])
    _meal(db, snack, "Apple", carbs_g=21)
    _meal(db, lunch, "Soup and roll", carbs_g=60)
    occs = {o["description"]: o for o in meals.analyse(db, "2026-11-02", "2026-11-02")["occasions"]}
    apple = occs["Apple"]["response"]
    assert "overlap" not in apple["flags"] and "cut_short" in apple["flags"]
    assert apple["rise_mmol"] >= 2.8 and "dip_mmol" not in apple
    assert "overlap" in occs["Soup and roll"]["response"]["flags"]   # still coming down from the apple


def test_meal_before_the_peak_is_still_an_overlap(tmp_path):
    db = str(tmp_path / "o2.db")
    first, second = datetime(2026, 11, 2, 11, 0, tzinfo=timezone.utc), datetime(2026, 11, 2, 11, 40, tzinfo=timezone.utc)
    _seed_events_curve(db, START, days=3, events=[{"at": first, "amp": 1.0, "peak_at": 40},
                                                  {"at": second, "amp": 3.0}])
    _meal(db, first, "Toast", carbs_g=30)
    _meal(db, second, "Cake", carbs_g=40)
    occs = {o["description"]: o for o in meals.analyse(db, "2026-11-02", "2026-11-02")["occasions"]}
    assert "overlap" in occs["Toast"]["response"]["flags"]


def test_a_cup_of_tea_is_not_another_meal(tmp_path):
    db = str(tmp_path / "o3.db")
    lunch, tea = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc), datetime(2026, 11, 2, 13, 0, tzinfo=timezone.utc)
    _seed_events_curve(db, START, days=3, events=[{"at": lunch, "amp": 3.0}])
    _meal(db, lunch, "Pasta", carbs_g=70)
    _meal(db, tea, "Herbal tea", carbs_g=0)
    occs = {o["description"]: o for o in meals.analyse(db, "2026-11-02", "2026-11-02")["occasions"]}
    assert occs["Pasta"]["response"]["flags"] == []


def test_carb_sources_from_the_review():
    src = meal_factors.carb_sources
    assert "rice_pasta" in src("Korean Style Rump Steak Bibimbap")
    assert "potato" in src("Hunters chicken, chorizo, chips, BBQ sauce")
    assert "potato" not in src("Chilli with tortilla chips") and "bread" not in src("Chilli with tortilla chips")
    assert "sweets" in src("Sticky toffee pudding with ice cream")
    assert "sweets" not in src("Pork and honey chipolata sausages with black pudding")


def test_suggestion_wording_matches_the_spread():
    from garmin_insights.insights import suggestions
    steady = {"rise_range_mmol": [3.0, 4.5]}
    mixed = {"rise_range_mmol": [0.2, 4.5]}
    assert suggestions._how_often(steady, False) == "consistently" and suggestions._range_note(steady, False) == ""
    assert suggestions._how_often(mixed, False) == "typically"
    assert suggestions._range_note(mixed, False) == " (it ranged from +0.2 to +4.5)"
