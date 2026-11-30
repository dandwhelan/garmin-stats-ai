"""Food review — the day's logged meals added up against daily targets, and
the week's plant diversity ("30 plants a week").

Pure functions over the ``meals`` table (see ``insights/meals.py``); nothing
here writes to the database.

Targets
-------
UK government dietary recommendations (PHE 2016 / SACN) unless a better
personal number exists:

* energy — the Garmin Connect daily nutrition goal when the account has one
  (``adjustedCalories`` includes the day's activity), else the UK estimated
  average requirement (2500 kcal men / 2000 kcal women);
* protein — at least 0.75 g per kg body weight (UK RNI) from the latest
  weight, else 55 g / 45 g;
* fibre — at least 30 g (SACN 2015);
* carbohydrate — about 50% of energy (SACN 2015);
* fat — no more than 35% of energy;
* sugars — no more than 90 g *total* sugars (the UK front-of-pack reference
  intake). Meal estimates record total sugars, which include fruit and milk
  sugars, so the stricter 30 g free-sugars limit can't be checked from them.

Plant diversity
---------------
The American Gut Project (McDonald et al. 2018, mSystems, n=11,336) found
people eating more than 30 different plant types a week had more diverse gut
microbiomes than those eating 10 or fewer. It compared the two extremes only,
so 30 is a guideline, not a threshold. Plants are counted from the meal
descriptions and the photo estimate's item names with a curated dictionary:
vegetables, fruit, wholegrains, legumes, nuts and seeds count 1 each per week;
herbs and spices count ¼ (the common "plant points" convention). Refined
grains (white bread, white rice, plain pasta) don't count; wholegrain
versions do.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import date as _date
from datetime import datetime, timedelta
from typing import Any

TARGET_PLANT_POINTS = 30
HERB_SPICE_POINTS = 0.25

CATEGORIES = ("vegetable", "fruit", "wholegrain", "legume", "nut_seed", "herb_spice")
CATEGORY_LABELS = {
    "vegetable": "Vegetables",
    "fruit": "Fruit",
    "wholegrain": "Wholegrains",
    "legume": "Beans & pulses",
    "nut_seed": "Nuts & seeds",
    "herb_spice": "Herbs & spices",
}

# (canonical name, category, synonyms). Order matters: the text is scanned
# top to bottom and each match is blanked out, so specific phrases ("cherry
# tomato", "black pepper", "sweet potato", "garlic cloves") must come before
# the shorter words they contain ("cherry", "pepper", "potato", "cloves").
_PLANTS: list[tuple[str, str, tuple[str, ...]]] = [
    # Phrases that would otherwise be misread.
    ("Tomato", "vegetable", ("cherry tomato", "cherry tomatoes", "plum tomato", "plum tomatoes",
                             "sun-dried tomato", "sun dried tomato", "tomato", "tomatoes", "passata")),
    ("Sweet potato", "vegetable", ("sweet potato", "sweet potatoes")),
    ("Garlic", "vegetable", ("garlic cloves", "garlic clove", "cloves of garlic", "clove of garlic",
                             "cloves garlic", "garlic")),
    ("Black pepper", "herb_spice", ("black pepper", "white pepper", "peppercorn", "peppercorns",
                                    "salt and pepper", "salt & pepper", "cracked pepper",
                                    "peppercorn sauce", "pepper sauce")),
    ("Chilli", "herb_spice", ("chilli peppers", "chilli pepper", "chili pepper", "chilli flakes", "chili flakes", "chilli powder", "chili powder",
                              "chilli", "chillies", "chili", "chilies", "jalapeno", "jalapeño")),
    ("Fennel seed", "herb_spice", ("fennel seed", "fennel seeds")),
    ("Mustard seed", "herb_spice", ("mustard seed", "mustard seeds")),
    ("Pumpkin seed", "nut_seed", ("pumpkin seed", "pumpkin seeds", "pepitas")),
    ("Sunflower seed", "nut_seed", ("sunflower seed", "sunflower seeds")),
    ("Spring onion", "vegetable", ("spring onion", "spring onions", "scallion", "scallions")),
    ("Butternut squash", "vegetable", ("butternut squash", "butternut")),
    ("Green beans", "vegetable", ("green beans", "green bean", "runner beans", "french beans")),
    ("Mangetout", "vegetable", ("mangetout", "sugar snap", "sugar snaps", "snap peas", "sugar snap peas")),
    ("Sweetcorn", "vegetable", ("sweetcorn", "sweet corn", "corn on the cob", "baby corn")),
    ("Popcorn", "wholegrain", ("popcorn",)),
    ("Red cabbage", "vegetable", ("red cabbage",)),
    ("Brussels sprouts", "vegetable", ("brussels sprouts", "brussel sprouts", "sprouts")),
    ("Peanut", "nut_seed", ("peanut butter", "peanut", "peanuts", "satay")),
    ("Coconut", "nut_seed", ("coconut",)),
    ("Passion fruit", "fruit", ("passion fruit", "passionfruit")),
    # Beans & pulses.
    ("Chickpeas", "legume", ("chickpea", "chickpeas", "hummus", "houmous", "falafel", "chana")),
    ("Lentils", "legume", ("lentil", "lentils", "dal", "dhal", "daal")),
    ("Kidney beans", "legume", ("kidney beans", "kidney bean")),
    ("Black beans", "legume", ("black beans", "black bean")),
    ("Haricot beans", "legume", ("baked beans", "haricot beans", "haricot")),
    ("Butter beans", "legume", ("butter beans", "butter bean", "lima beans")),
    ("Cannellini beans", "legume", ("cannellini",)),
    ("Pinto beans", "legume", ("pinto beans", "refried beans")),
    ("Borlotti beans", "legume", ("borlotti",)),
    ("Broad beans", "legume", ("broad beans", "fava beans")),
    ("Soya", "legume", ("edamame", "tofu", "tempeh", "soy beans", "soya beans", "miso")),
    ("Split peas", "legume", ("split peas",)),
    ("Mixed beans", "legume", ("mixed beans", "beans")),
    # Wholegrains (refined grains deliberately absent).
    ("Oats", "wholegrain", ("oats", "oat", "porridge", "oatmeal", "granola", "muesli", "overnight oats",
                            "flapjack", "oatcake", "oatcakes")),
    ("Brown rice", "wholegrain", ("brown rice", "wholegrain rice")),
    ("Wild rice", "wholegrain", ("wild rice", "red rice", "black rice")),
    ("Quinoa", "wholegrain", ("quinoa",)),
    ("Buckwheat", "wholegrain", ("buckwheat", "soba")),
    ("Barley", "wholegrain", ("barley", "pearl barley")),
    ("Rye", "wholegrain", ("rye", "pumpernickel", "ryvita")),
    ("Spelt", "wholegrain", ("spelt",)),
    ("Bulgur", "wholegrain", ("bulgur", "bulgar", "freekeh", "tabbouleh")),
    ("Millet", "wholegrain", ("millet", "amaranth")),
    ("Wholewheat", "wholegrain", ("wholemeal", "wholewheat", "whole wheat", "wholegrain bread",
                                  "whole grain bread", "granary", "shredded wheat", "weetabix")),
    # Nuts & seeds.
    ("Almond", "nut_seed", ("almond", "almonds")),
    ("Walnut", "nut_seed", ("walnut", "walnuts")),
    ("Cashew", "nut_seed", ("cashew", "cashews")),
    ("Pistachio", "nut_seed", ("pistachio", "pistachios")),
    ("Hazelnut", "nut_seed", ("hazelnut", "hazelnuts")),
    ("Pecan", "nut_seed", ("pecan", "pecans")),
    ("Brazil nut", "nut_seed", ("brazil nut", "brazil nuts")),
    ("Macadamia", "nut_seed", ("macadamia", "macadamias")),
    ("Pine nuts", "nut_seed", ("pine nut", "pine nuts")),
    ("Chia", "nut_seed", ("chia",)),
    ("Flaxseed", "nut_seed", ("flaxseed", "flaxseeds", "flax", "linseed", "linseeds")),
    ("Sesame", "nut_seed", ("sesame", "tahini")),
    ("Hemp seed", "nut_seed", ("hemp seed", "hemp seeds", "hemp hearts")),
    ("Mixed nuts", "nut_seed", ("mixed nuts", "nuts")),
    # Fruit.
    ("Apple", "fruit", ("apple", "apples")),
    ("Pear", "fruit", ("pear", "pears")),
    ("Banana", "fruit", ("banana", "bananas")),
    ("Orange", "fruit", ("orange", "oranges", "orange juice")),
    ("Easy peeler", "fruit", ("satsuma", "satsumas", "clementine", "clementines", "mandarin",
                              "mandarins", "tangerine", "tangerines")),
    ("Lemon", "fruit", ("lemon", "lemons")),
    ("Lime", "fruit", ("lime", "limes")),
    ("Grapefruit", "fruit", ("grapefruit",)),
    ("Grapes", "fruit", ("grape", "grapes", "raisin", "raisins", "sultana", "sultanas")),
    ("Strawberry", "fruit", ("strawberry", "strawberries")),
    ("Raspberry", "fruit", ("raspberry", "raspberries")),
    ("Blueberry", "fruit", ("blueberry", "blueberries")),
    ("Blackberry", "fruit", ("blackberry", "blackberries")),
    ("Cranberry", "fruit", ("cranberry", "cranberries")),
    ("Cherry", "fruit", ("cherry", "cherries")),
    ("Plum", "fruit", ("plum", "plums", "prune", "prunes")),
    ("Peach", "fruit", ("peach", "peaches", "nectarine", "nectarines")),
    ("Apricot", "fruit", ("apricot", "apricots")),
    ("Mango", "fruit", ("mango", "mangoes", "mangos")),
    ("Pineapple", "fruit", ("pineapple",)),
    ("Kiwi", "fruit", ("kiwi", "kiwis", "kiwifruit")),
    ("Melon", "fruit", ("melon", "melons", "watermelon", "cantaloupe", "honeydew")),
    ("Pomegranate", "fruit", ("pomegranate",)),
    ("Fig", "fruit", ("fig", "figs")),
    ("Dates", "fruit", ("dates", "medjool")),
    ("Avocado", "fruit", ("avocado", "avocados", "guacamole")),
    ("Olive", "fruit", ("olive", "olives")),
    ("Rhubarb", "fruit", ("rhubarb",)),
    ("Papaya", "fruit", ("papaya",)),
    ("Lychee", "fruit", ("lychee", "lychees")),
    ("Mixed berries", "fruit", ("mixed berries", "berries", "berry")),
    # Vegetables.
    ("Potato", "vegetable", ("potato", "potatoes", "chips", "mash", "jacket potato")),
    ("Carrot", "vegetable", ("carrot", "carrots")),
    ("Onion", "vegetable", ("onion", "onions", "shallot", "shallots", "red onion")),
    ("Leek", "vegetable", ("leek", "leeks")),
    ("Broccoli", "vegetable", ("broccoli", "tenderstem")),
    ("Cauliflower", "vegetable", ("cauliflower",)),
    ("Cabbage", "vegetable", ("cabbage", "coleslaw", "sauerkraut", "kimchi")),
    ("Kale", "vegetable", ("kale", "cavolo nero")),
    ("Spinach", "vegetable", ("spinach",)),
    ("Lettuce", "vegetable", ("lettuce", "romaine", "iceberg", "little gem")),
    ("Rocket", "vegetable", ("rocket", "arugula")),
    ("Watercress", "vegetable", ("watercress",)),
    ("Salad leaves", "vegetable", ("salad leaves", "salad greens", "mixed leaves", "mixed salad",
                                   "side salad", "salad")),
    ("Cucumber", "vegetable", ("cucumber", "cucumbers", "gherkin", "gherkins")),
    ("Courgette", "vegetable", ("courgette", "courgettes", "zucchini")),
    ("Aubergine", "vegetable", ("aubergine", "aubergines", "eggplant")),
    ("Pepper", "vegetable", ("ajvar", "pepper spread", "red pepper", "green pepper", "yellow pepper",
                             "bell pepper", "peppers", "pepper", "capsicum", "pimento")),
    ("Mushroom", "vegetable", ("mushroom", "mushrooms")),
    ("Peas", "vegetable", ("peas", "pea", "petits pois")),
    ("Asparagus", "vegetable", ("asparagus",)),
    ("Celery", "vegetable", ("celery", "celeriac")),
    ("Beetroot", "vegetable", ("beetroot", "beetroots", "beet", "beets")),
    ("Parsnip", "vegetable", ("parsnip", "parsnips")),
    ("Swede", "vegetable", ("swede", "turnip", "turnips")),
    ("Radish", "vegetable", ("radish", "radishes")),
    ("Pumpkin", "vegetable", ("pumpkin",)),
    ("Artichoke", "vegetable", ("artichoke", "artichokes")),
    ("Fennel", "vegetable", ("fennel",)),
    ("Pak choi", "vegetable", ("pak choi", "bok choy", "bok choi")),
    ("Okra", "vegetable", ("okra",)),
    ("Seaweed", "vegetable", ("seaweed", "nori", "kelp")),
    ("Bean sprouts", "vegetable", ("bean sprouts", "beansprouts")),
    # Herbs & spices (¼ point each).
    ("Basil", "herb_spice", ("basil", "pesto")),
    ("Oregano", "herb_spice", ("oregano",)),
    ("Thyme", "herb_spice", ("thyme",)),
    ("Rosemary", "herb_spice", ("rosemary",)),
    ("Parsley", "herb_spice", ("parsley",)),
    ("Coriander", "herb_spice", ("coriander", "cilantro")),
    ("Mint", "herb_spice", ("mint",)),
    ("Dill", "herb_spice", ("dill",)),
    ("Chives", "herb_spice", ("chives",)),
    ("Sage", "herb_spice", ("sage",)),
    ("Bay", "herb_spice", ("bay leaf", "bay leaves")),
    ("Cumin", "herb_spice", ("cumin",)),
    ("Turmeric", "herb_spice", ("turmeric",)),
    ("Paprika", "herb_spice", ("paprika",)),
    ("Cinnamon", "herb_spice", ("cinnamon",)),
    ("Ginger", "herb_spice", ("ginger",)),
    ("Nutmeg", "herb_spice", ("nutmeg",)),
    ("Cardamom", "herb_spice", ("cardamom",)),
    ("Cloves", "herb_spice", ("cloves",)),
    ("Star anise", "herb_spice", ("star anise",)),
    ("Saffron", "herb_spice", ("saffron",)),
    ("Vanilla", "herb_spice", ("vanilla",)),
    ("Curry spices", "herb_spice", ("curry powder", "garam masala", "curry paste")),
    ("Mixed herbs", "herb_spice", ("mixed herbs", "herbes de provence", "italian herbs")),
]

# Words that, right before a plant word, mean the plant isn't really there
# ("apple-flavoured", "no onion"). Kept short on purpose.
_NEGATORS = ("no", "without", "minus")


def _compile() -> list[tuple[str, str, re.Pattern[str]]]:
    out = []
    for name, cat, syns in _PLANTS:
        alt = "|".join(re.escape(s) for s in sorted(syns, key=len, reverse=True))
        pat = re.compile(rf"(?<![\w-])(?:(?P<neg>{'|'.join(_NEGATORS)})\s+)?(?:{alt})(?![\w-])")
        out.append((name, cat, pat))
    return out


_COMPILED = _compile()


def extract_plants(text: str) -> list[dict[str, str]]:
    """Distinct plants named in ``text``, in the order the dictionary lists them."""
    s = " " + (text or "").lower().replace("’", "'") + " "
    # Flavour words ("orange-flavoured") never count, and "fruit salad" /
    # "egg salad" aren't salad leaves.
    s = re.sub(r"(?<![\w-])[\w]+[- ]flavou?r(?:ed)?(?![\w-])", " ", s)
    s = re.sub(r"(?<![\w-])(?:fruit|egg) salad(?![\w-])", " ", s)
    found: list[dict[str, str]] = []
    seen: set[str] = set()
    for name, cat, pat in _COMPILED:
        def _hit(m: re.Match[str]) -> str:
            if not m.group("neg") and name not in seen:
                seen.add(name)
                found.append({"name": name, "category": cat})
            return " " * len(m.group(0))
        s = pat.sub(_hit, s)
    return found


def meal_plants(meal: dict[str, Any]) -> list[dict[str, str]]:
    """Plants in one meal: its description plus the photo estimate's item names."""
    parts = [meal.get("description") or ""]
    est = meal.get("estimate_json")
    if isinstance(est, str) and est:
        try:
            est = json.loads(est)
        except ValueError:
            est = None
    if isinstance(est, dict):
        # The estimate's own long description, now that the meal's own is a
        # short name, plus every item it listed.
        parts.append(str(est.get("detail") or ""))
        parts += [str(i.get("name") or "") for i in est.get("items") or [] if isinstance(i, dict)]
    return extract_plants(" ; ".join(parts))


def _meals_with_estimates(db_path: str, start: str, end: str) -> list[dict[str, Any]]:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        try:
            rows = conn.execute(
                "SELECT id, eaten_at, date, description, carbs_g, sugar_g, protein_g, fat_g, "
                "fibre_g, kcal, estimate_json FROM meals WHERE date >= ? AND date <= ? "
                "ORDER BY eaten_at, id",
                (start, end),
            ).fetchall()
        except sqlite3.OperationalError:  # no meals table yet
            return []
    finally:
        conn.close()
    return [dict(r) for r in rows]


def _points(items: list[dict[str, str]]) -> float:
    return sum(HERB_SPICE_POINTS if i["category"] == "herb_spice" else 1.0 for i in items)


def week_start(day: str) -> str:
    d = _date.fromisoformat(day)
    return (d - timedelta(days=d.weekday())).isoformat()


def plant_weeks(db_path: str, end_day: str, weeks: int = 8) -> list[dict[str, Any]]:
    """Monday–Sunday weeks ending with the one containing ``end_day``, oldest first."""
    last_mon = _date.fromisoformat(week_start(end_day))
    first_mon = last_mon - timedelta(weeks=weeks - 1)
    rows = _meals_with_estimates(db_path, first_mon.isoformat(), (last_mon + timedelta(days=6)).isoformat())
    by_week: dict[str, dict[str, dict[str, str]]] = {}
    logged_days: dict[str, set[str]] = {}
    for m in rows:
        wk = week_start(m["date"])
        logged_days.setdefault(wk, set()).add(m["date"])
        plants = by_week.setdefault(wk, {})
        for p in meal_plants(m):
            plants.setdefault(p["name"], {**p, "first": m["date"]})
    out = []
    for i in range(weeks):
        mon = first_mon + timedelta(weeks=i)
        wk = mon.isoformat()
        items = sorted(by_week.get(wk, {}).values(), key=lambda p: (CATEGORIES.index(p["category"]), p["name"]))
        out.append({
            "start": wk,
            "end": (mon + timedelta(days=6)).isoformat(),
            "count": len(items),
            "points": round(_points(items), 2),
            "by_category": {c: sum(1 for p in items if p["category"] == c) for c in CATEGORIES},
            "days_logged": len(logged_days.get(wk, ())),
            "items": items,
        })
    return out


def targets(sex: str = "", weight_kg: float | None = None,
            garmin_goal: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """Daily targets. ``kind``: ``min`` (aim for at least), ``max`` (stay under)
    or ``target`` (aim close to)."""
    female = str(sex or "").strip().lower().startswith("f")
    kcal, kcal_src = (2000.0, "UK average requirement (women)") if female else (2500.0, "UK average requirement (men)")
    if garmin_goal:
        g = garmin_goal.get("adjusted") or garmin_goal.get("calories")
        if g:
            kcal = float(g)
            kcal_src = ("Garmin Connect goal incl. today's activity" if garmin_goal.get("adjusted")
                        else "Garmin Connect goal")
    if weight_kg and 30 <= weight_kg <= 300:
        protein, protein_src = round(0.75 * weight_kg), f"UK RNI 0.75 g/kg × {weight_kg:.1f} kg"
    else:
        protein, protein_src = (45, "UK RNI (women)") if female else (55, "UK RNI (men)")
    return {
        "kcal": {"value": round(kcal), "kind": "target", "unit": "kcal", "source": kcal_src},
        "protein_g": {"value": protein, "kind": "min", "unit": "g", "source": protein_src},
        "fibre_g": {"value": 30, "kind": "min", "unit": "g", "source": "SACN 2015: 30 g a day"},
        "carbs_g": {"value": round(kcal * 0.50 / 4), "kind": "target", "unit": "g",
                    "source": "SACN 2015: about 50% of energy"},
        "fat_g": {"value": round(kcal * 0.35 / 9), "kind": "max", "unit": "g",
                  "source": "UK: no more than 35% of energy"},
        "sugar_g": {"value": 90, "kind": "max", "unit": "g",
                    "source": "UK reference intake: 90 g total sugars (free sugars should stay under 30 g)"},
    }


_TOTAL_FIELDS = ("kcal", "carbs_g", "sugar_g", "protein_g", "fat_g", "fibre_g")


def day_review(db_path: str, day: str) -> dict[str, Any]:
    """The day's meals with their plants, the macro totals and how many meals
    are missing each macro (a missing value would make a total read low)."""
    meals = _meals_with_estimates(db_path, day, day)
    totals = {f: 0.0 for f in _TOTAL_FIELDS}
    missing = {f: 0 for f in _TOTAL_FIELDS}
    out_meals = []
    for m in meals:
        for f in _TOTAL_FIELDS:
            if m.get(f) is None:
                missing[f] += 1
            else:
                totals[f] += float(m[f])
        out_meals.append({
            "id": m["id"],
            "time": m["eaten_at"][11:16],
            "description": m["description"],
            **{f: m[f] for f in _TOTAL_FIELDS if m.get(f) is not None},
            "plants": [p["name"] for p in meal_plants(m)],
        })
    return {
        "date": day,
        "meals": out_meals,
        "totals": {f: round(v, 1) for f, v in totals.items()},
        "missing": missing,
    }


def review(db_path: str, day: str, *, sex: str = "", weight_kg: float | None = None,
           garmin_goal: dict[str, Any] | None = None, weeks: int = 8) -> dict[str, Any]:
    """Everything the Journal → Food sub-tab shows for ``day``."""
    wk = plant_weeks(db_path, day, weeks=weeks)
    return {
        **day_review(db_path, day),
        "targets": targets(sex, weight_kg, garmin_goal),
        "plants": {
            "target_points": TARGET_PLANT_POINTS,
            "herb_spice_points": HERB_SPICE_POINTS,
            "category_labels": CATEGORY_LABELS,
            "this_week": wk[-1],
            "weeks": [{k: v for k, v in w.items() if k != "items"} for w in wk],
        },
        "garmin_goal": garmin_goal or None,
    }


def fetch_garmin_goal(token_dir: str, expected_email: str, day: str) -> dict[str, Any] | None:
    """Read the day's calorie goal from Garmin Connect's nutrition service.

    Read-only, token-only (same ownership check as uploads). Returns ``None``
    when the account has no goal or Garmin can't be reached.
    """
    from garmin_insights.garmin_upload import _verify_token_owner

    from garminconnect import Garmin

    garmin = Garmin()
    garmin.login(token_dir)
    _verify_token_owner(garmin, token_dir, expected_email)
    log = garmin.get_nutrition_daily_food_log(day) or {}
    goals = log.get("dailyNutritionGoals") or {}
    if not goals.get("calories") and not goals.get("adjustedCalories"):
        return None
    return {
        "calories": goals.get("calories"),
        "adjusted": goals.get("adjustedCalories"),
        "fetched_at": datetime.now().strftime("%H:%M"),
    }
