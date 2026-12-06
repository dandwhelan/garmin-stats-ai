"""What a meal's glucose rise depends on besides its carb grams.

Three things are attached to every sitting from data already logged — nothing
new is stored:

* ``carb_sources`` — where the carbs come from ("Bread & wraps", "Fruit",
  ...), read from the description and tags by keyword. Bread and rice
  with the same grams do not behave the same, and grams alone cannot say so.
* ``hours_since_meal`` — the gap to the previous sitting that had real food.
* ``carbs_per_protein`` — grams of carbohydrate per gram of protein.

``factor_summary`` then groups the clean responses by each of those, and by
the glucose the meal started from, so a rise can be read against its context.
The groups are descriptive medians from a handful of meals: they say where to
look, not what causes what.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

import numpy as np

# Order matters only for display. A meal can have several sources.
_SOURCE_WORDS: dict[str, tuple[str, ...]] = {
    "bread": ("bread", "sourdough", "toast", "toastie", "crumpet", "sarnie", "sandwich", "bagel",
              "wrap", "tortilla", "taco", "tacos", "burrito", "pitta", "pita", "naan", "chapati",
              "bun", "roll", "baguette", "panini", "pizza", "brioche", "burger", "flatbread"),
    "rice_pasta": ("rice", "risotto", "pasta", "spaghetti", "noodle", "noodles", "lasagne",
                   "couscous", "quinoa", "gnocchi", "ramen", "macaroni", "bibimbap", "paella", "biryani"),
    "cereal_oats": ("oats", "oat", "porridge", "granola", "muesli", "cereal", "cornflake",
                    "cornflakes", "weetabix"),
    "potato": ("potato", "potatoes", "chips", "fries", "mash", "wedges", "crisps", "hash brown", "roasties"),
    "fruit": ("apple", "banana", "kiwi", "berries", "raspberries", "blueberries", "strawberries",
              "orange", "satsuma", "clementine", "grapes", "mango", "pear", "melon", "pineapple",
              "fruit", "dates", "raisins", "peach", "plum"),
    "legumes": ("bean", "beans", "lentil", "lentils", "chickpea", "chickpeas", "hummus", "houmous",
                "dal", "dhal"),
    "dairy": ("latte", "cappuccino", "flat white", "milk", "yogurt", "yoghurt", "skyr", "kefir"),
    "sweets": ("chocolate", "honeycomb", "cake", "biscuit", "biscuits", "cookie", "dessert",
               "pastry", "croissant", "muffin", "ice cream", "honey", "jam", "sweets", "doughnut",
               "flapjack", "brownie", "pudding", "sponge", "toffee", "drizzle"),
    "alcohol": ("beer", "ale", "lager", "stout", "cider", "wine", "prosecco", "ipa",
                "gin", "whisky", "vodka", "rum", "cocktail"),
    "sweet_drink": ("kombucha", "soda", "juice", "cola", "smoothie", "lemonade", "squash"),
}
# Phrases whose words would otherwise be read as another source.
_NOT_WHAT_THEY_SOUND_LIKE = (
    (r"\btortilla chips\b", "corn snack"),       # not a wrap, not potato
    (r"\bmilk chocolate\b", "chocolate"),        # not a milk drink
    (r"\b(?:peanut|almond|nut) butter\b", "nut spread"),
    (r"\b(?:yorkshire|black|white) puddings?\b", "savoury side"),
    # honey as a glaze or flavour on meat is not a dessert
    (r"\bhoney(?= (?:chipolatas?|sausages?|roast|roasted|glazed|mustard)\b)", "glazed"),
)
_SOURCE_LABELS = {
    "bread": "Bread & wraps", "rice_pasta": "Rice & pasta", "cereal_oats": "Cereal & oats",
    "potato": "Potato", "fruit": "Fruit", "legumes": "Beans & lentils", "dairy": "Milk & yogurt",
    "sweets": "Sweets & pastry", "alcohol": "Beer, wine & spirits", "sweet_drink": "Sweet drinks",
}
_SOURCE_RE = {
    key: re.compile(r"\b(?:" + "|".join(re.escape(w) for w in words) + r")\b", re.IGNORECASE)
    for key, words in _SOURCE_WORDS.items()
}

_FOOD_KCAL = 50          # a sitting under this (tea, a mint) does not reset the gap
_MAX_GAP_H = 20          # longer than this means missing logs, not a fast
_MIN_CARBS_FOR_RATIO = 10
RELIABLE_N = 3

# (key, label, lower bound inclusive, upper bound exclusive)
GAP_BUCKETS = (("short", "Under 3 h since last meal", 0, 3),
               ("medium", "3–5 h since last meal", 3, 5),
               ("long", "Over 5 h since last meal", 5, _MAX_GAP_H + 0.001))
START_BUCKETS = (("low", 0.0, 5.0), ("mid", 5.0, 6.0), ("high", 6.0, 99.0))
RATIO_BUCKETS = (("protein_rich", "Under 1.5 g carbs per g protein", 0, 1.5),
                 ("balanced", "1.5–3 g carbs per g protein", 1.5, 3),
                 ("carb_heavy", "Over 3 g carbs per g protein", 3, 1e9))


def carb_sources(description: str, tags: list[str] | None = None) -> list[str]:
    """Carb-source keys named in a meal's description or tags, in a fixed order."""
    text = " ".join([description or "", *(tags or [])])
    for phrase, plain in _NOT_WHAT_THEY_SOUND_LIKE:
        text = re.sub(phrase, plain, text, flags=re.IGNORECASE)
    return [key for key, rx in _SOURCE_RE.items() if rx.search(text)]


def source_label(key: str) -> str:
    return _SOURCE_LABELS.get(key, key)


def annotate(occasions: list[dict[str, Any]]) -> None:
    """Attach ``carb_sources``, ``hours_since_meal`` and ``carbs_per_protein``
    to time-ordered sittings, in place."""
    last_food: datetime | None = None
    for occ in occasions:
        # Stored as readable names: the page and the AI agent both show them.
        occ["carb_sources"] = [source_label(k) for k in
                               carb_sources(str(occ.get("description") or ""), occ.get("tags"))]
        try:
            t0 = datetime.fromisoformat(str(occ.get("eaten_at")))
        except ValueError:
            continue
        if last_food is not None:
            gap = (t0 - last_food).total_seconds() / 3600
            if 0 < gap <= _MAX_GAP_H:
                occ["hours_since_meal"] = round(gap, 1)
        carbs, protein = occ.get("carbs_g"), occ.get("protein_g")
        if carbs is not None and protein and carbs >= _MIN_CARBS_FOR_RATIO and protein >= 1:
            occ["carbs_per_protein"] = round(float(carbs) / float(protein), 1)
        kcal = occ.get("kcal")
        if kcal is None or kcal >= _FOOD_KCAL:
            last_food = t0


def _group(key: str, label: str, rs: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {
        "key": key, "label": label, "n": len(rs),
        "median_rise_mmol": round(float(np.median([r["rise_mmol"] for r in rs])), 1),
        "median_peak_mmol": round(float(np.median([r["peak_mmol"] for r in rs])), 1),
        "reliable": len(rs) >= RELIABLE_N, **extra,
    }


def factor_summary(occasions: list[dict[str, Any]], confounding: frozenset[str]) -> dict[str, Any]:
    """Median rise and peak of the clean responses, grouped by carb source, by
    the gap since the last meal, by starting glucose and by carbs per protein.
    A meal with two carb sources counts under both."""
    clean = [o for o in occasions
             if o.get("response") and not (set(o["response"].get("flags", [])) & confounding)]

    by_source: dict[str, list[dict[str, Any]]] = {}
    for o in clean:
        for label in o.get("carb_sources") or []:
            by_source.setdefault(label, []).append(o["response"])
    keys = {label: key for key, label in _SOURCE_LABELS.items()}
    sources = sorted((_group(keys.get(label, label), label, rs) for label, rs in by_source.items()),
                     key=lambda g: (-g["median_rise_mmol"], g["label"]))

    def bucketed(buckets: tuple, value) -> list[dict[str, Any]]:
        out = []
        for key, label, lo, hi in buckets:
            rs = [o["response"] for o in clean if (v := value(o)) is not None and lo <= v < hi]
            if rs:
                out.append(_group(key, label, rs))
        return out

    start = []
    for key, lo, hi in START_BUCKETS:
        rs = [o["response"] for o in clean if lo <= o["response"]["baseline_mmol"] < hi]
        if rs:
            # Bounds travel as numbers so the page can print them in the user's units.
            start.append(_group(key, "", rs, lo_mmol=lo or None, hi_mmol=hi if hi < 99 else None))

    return {
        "available": bool(clean),
        "clean_meals": len(clean),
        "carb_source": sources,
        "gap": bucketed(GAP_BUCKETS, lambda o: o.get("hours_since_meal")),
        "start_glucose": start,
        "carbs_per_protein": bucketed(RATIO_BUCKETS, lambda o: o.get("carbs_per_protein")),
    }
