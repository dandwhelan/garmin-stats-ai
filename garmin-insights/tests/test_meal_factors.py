"""Carb source, gap since the last meal and carbs per protein on each sitting."""
from garmin_insights.insights import meal_factors as mf
from garmin_insights.insights.meals import CONFOUNDING_FLAGS


def _occ(at, desc, rise=None, base=5.0, flags=(), **macros):
    o = {"eaten_at": at, "description": desc, "kcal": 300, **macros}
    if rise is not None:
        o["response"] = {"baseline_mmol": base, "peak_mmol": base + rise, "rise_mmol": rise,
                         "flags": list(flags)}
    return o


def test_carb_sources_read_the_description_and_tags():
    assert mf.carb_sources("Sourdough bread with butter") == ["bread"]
    assert mf.carb_sources("Yogurt with granola", ["blueberries"]) == ["cereal_oats", "fruit", "dairy"]
    assert mf.carb_sources("Grilled chicken and salad") == []


def test_phrases_that_sound_like_another_source():
    # Tortilla chips are not a wrap, milk chocolate is not a milk drink,
    # pineapple is not an apple.
    assert "bread" not in mf.carb_sources("Rice with tortilla chips")
    assert mf.carb_sources("Milk chocolate honeycomb cluster") == ["sweets"]
    assert mf.carb_sources("Pineapple chunks") == ["fruit"]
    assert mf.carb_sources("Peanut butter on celery") == []


def test_gap_skips_a_cup_of_tea_and_missing_days():
    occs = [
        _occ("2026-12-01T08:00", "Porridge"),
        {"eaten_at": "2026-12-01T10:00", "description": "Tea", "kcal": 0},
        _occ("2026-12-01T12:30", "Soup"),
        _occ("2026-12-03T08:00", "Porridge"),
    ]
    mf.annotate(occs)
    assert "hours_since_meal" not in occs[0]
    assert occs[1]["hours_since_meal"] == 2.0
    assert occs[2]["hours_since_meal"] == 4.5      # from the porridge, not the tea
    assert "hours_since_meal" not in occs[3]       # a day with nothing logged


def test_carbs_per_protein_needs_real_amounts():
    occs = [_occ("2026-12-01T08:00", "Toast", carbs_g=60, protein_g=20),
            _occ("2026-12-01T12:00", "Apple", carbs_g=20, protein_g=0.4),
            _occ("2026-12-01T16:00", "Nuts", carbs_g=4, protein_g=6)]
    mf.annotate(occs)
    assert occs[0]["carbs_per_protein"] == 3.0
    assert "carbs_per_protein" not in occs[1]
    assert "carbs_per_protein" not in occs[2]


def test_summary_groups_clean_meals_only():
    occs = [
        _occ("2026-12-01T08:00", "Sourdough toast", rise=4.0, base=4.5, carbs_g=40, protein_g=8),
        _occ("2026-12-01T13:00", "Crumpet", rise=5.0, base=4.6, carbs_g=30, protein_g=5),
        _occ("2026-12-01T19:00", "Bagel", rise=3.0, base=4.8, carbs_g=50, protein_g=10),
        _occ("2026-12-02T08:00", "Rice and chicken", rise=1.0, base=6.2, carbs_g=60, protein_g=50),
        _occ("2026-12-02T09:00", "Toast", rise=9.0, flags=["overlap"]),
        _occ("2026-12-02T13:00", "Salad"),
    ]
    mf.annotate(occs)
    out = mf.factor_summary(occs, CONFOUNDING_FLAGS)
    assert out["clean_meals"] == 4
    bread = out["carb_source"][0]
    assert (bread["key"], bread["label"], bread["n"]) == ("bread", "Bread & wraps", 3)
    assert bread["median_rise_mmol"] == 4.0 and bread["reliable"] is True
    rice = next(g for g in out["carb_source"] if g["key"] == "rice_pasta")
    assert rice["n"] == 1 and rice["reliable"] is False
    starts = {g["key"]: g for g in out["start_glucose"]}
    assert starts["low"]["n"] == 3 and starts["low"]["hi_mmol"] == 5.0 and starts["low"]["lo_mmol"] is None
    assert starts["high"]["n"] == 1 and starts["high"]["hi_mmol"] is None
    assert {g["key"] for g in out["carbs_per_protein"]} == {"protein_rich", "carb_heavy"}
    assert [g["key"] for g in out["gap"]] == ["long"]


def test_summary_with_no_responses():
    occs = [_occ("2026-12-01T08:00", "Toast")]
    mf.annotate(occs)
    assert mf.factor_summary(occs, CONFOUNDING_FLAGS)["available"] is False
