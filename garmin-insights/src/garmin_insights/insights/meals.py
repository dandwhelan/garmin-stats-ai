"""Meal log + per-meal glucose response.

A meal is a local wall-clock time plus a description and (optional) macros.
Macros come from the user, a Claude photo estimate (``estimate_from_photo``)
or an Open Food Facts barcode lookup (``lookup_barcode``).

For every meal with enough CGM coverage, ``meal_response`` computes:

* **baseline** — median glucose in the 30 min before eating;
* **rise** — peak above baseline within 2 h, and **time to peak**;
* **iAUC** — incremental area above baseline over 0-2 h (mmol/L·h);
* **dip** — how far glucose fell *below* baseline 2-4 h later. A post-meal
  dip predicts hunger and energy slumps (Wyatt 2021, *Nature Metabolism*,
  PREDICT 2, n≈1,070) — the "sluggish after lunch" signal.

Context flags travel with each response so a reader never mistakes a
confounded curve for the food's effect: ``overlap`` (another meal inside the
window), ``exercise`` (a recorded activity during 0-2 h), ``partial``
(coverage gaps). Identical meals vary a lot between days (Hall 2018; Berry
2020 PREDICT 1), so food-level summaries are only marked ``reliable`` from
three servings.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

import numpy as np
import pandas as pd
import requests

from garmin_insights.insights import checkins, glucose, meal_factors
from garmin_insights.stats_utils import (
    benjamini_hochberg,
    correlate_pair,
    finalize_correlations,
)

from garmin_insights.stats_utils import scipy_stats

logger = logging.getLogger(__name__)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    eaten_at TEXT NOT NULL,
    date TEXT NOT NULL,
    description TEXT NOT NULL,
    carbs_g REAL, sugar_g REAL, protein_g REAL, fat_g REAL, fibre_g REAL, kcal REAL,
    tags TEXT,
    servings REAL NOT NULL DEFAULT 1,
    source TEXT NOT NULL DEFAULT 'manual',
    estimate_json TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_meals_date ON meals (date);
"""

MACRO_FIELDS = ("carbs_g", "sugar_g", "protein_g", "fat_g", "fibre_g", "kcal")
SOURCES = ("manual", "photo", "text", "barcode", "repeat")

# Response windows (minutes after the logged eating time).
_BASELINE_MIN = 30
_PEAK_WINDOW_MIN = 120
_DIP_WINDOW = (120, 240)
_MIN_WINDOW_COVERAGE = 0.6
_INCOMPLETE_MIN_SPAN = 20   # minutes of readings a cut-short response still needs
# A dip only counts when it is a real fall below baseline, not sensor noise.
_DIP_MIN_MMOL = 0.3
RELIABLE_SERVINGS = 3
# Response flags that make a meal's numbers untrustworthy for rankings,
# medians, correlations and the response model:
#   overlap  — another meal inside the 2 h rise window
#   exercise — a recorded workout between eating and the peak (one that
#              starts after the peak cannot have shaped the rise, and a walk
#              is the ``walked_after`` covariate, not a reason to discard)
#   late_log — peak ≤10 min after the logged time, so the "baseline" already
#              contains part of the rise and the rise is understated
#   low_baseline — eaten from a low (baseline under 4.0, or within an hour of
#              finishing a workout): the climb back to normal is counted as
#              the food's rise, so 3.5 g of carbs can look like +3.4
CONFOUNDING_FLAGS = frozenset({"overlap", "exercise", "late_log", "low_baseline", "incomplete"})
_LOW_BASELINE_MMOL = 4.0
# A logged row under this many grams of carbs does not count as another meal
# when deciding ``overlap``; food eaten later needs about this long to reach
# the blood, so a peak before then belongs to the earlier meal.
_NEGLIGIBLE_CARBS_G = 5.0
_ABSORB_LAG_MIN = 10
_POST_WORKOUT_MIN = 60

# Rows logged within this many minutes of the first one are one sitting
# (yogurt + latte, or soup + roll + apple): the glucose curve cannot tell them
# apart, so they get ONE response for the combined plate instead of each row
# flagging the others as "overlap" and all of them being thrown away.
_OCCASION_MIN = 30

# Post-meal walking from Garmin's 15-min step buckets (no recorded activity
# needed). Buffey 2022: even short light walks after eating blunt the rise;
# ~1000 steps in the hour after a meal is roughly a 10-minute walk.
_WALK_WINDOW_MIN = 60
WALK_STEPS_THRESHOLD = 1000

# Words that don't change what a meal is, so "Skyr, kefir & granola" and
# "skyr with kefir and granola" group as one food.
_FOOD_STOPWORDS = frozenset({"a", "an", "and", "the", "with", "of", "some", "plus", "my", "on", "in"})
# How much there was or how it was served — not what it was. A photo estimate
# writes "One medium red-yellow apple" where a typed log says "Pink lady apple".
_FOOD_AMOUNT_WORDS = frozenset({
    "one", "two", "three", "four", "single", "whole", "half", "small", "medium", "large", "big",
    "handful", "slice", "piece", "portion", "serving", "bowl", "cup", "glass", "mug", "plate",
    "homemade", "fresh", "cooked", "x",
})
_FOOD_SPELLINGS = {"yoghurt": "yogurt", "berries": "berry", "tomatoes": "tomato",
                   "potatoes": "potato", "crisps": "crisps", "chips": "chips", "oats": "oats",
                   "hummus": "hummus", "houmous": "hummus", "couscous": "couscous"}
# A piece of fruit is the same food whatever its variety or colour.
_PLAIN_FRUIT = frozenset({"apple", "banana", "kiwi", "pear", "orange", "satsuma", "clementine",
                          "plum", "peach", "nectarine", "mango"})
_FRUIT_VARIETY_WORDS = frozenset({
    "pink", "lady", "red", "yellow", "green", "golden", "delicious", "gala", "braeburn", "jazz",
    "fuji", "granny", "smith", "royal", "cox", "conference", "ripe", "fruit",
})
# Two descriptions sharing this much of their wording are one food ("Yogurt
# with granola + Latte" and "Yogurt with granola and berries + Latte") unless
# their carbs say otherwise.
_FOOD_MERGE_JACCARD = 0.75
_FOOD_MERGE_CARB_RATIO = 0.7


def _food_token(token: str) -> str:
    """Spelling and plural folded: "yoghurts" and "yogurt" are one word."""
    if token in _FOOD_SPELLINGS:
        return _FOOD_SPELLINGS[token]
    if len(token) > 3 and token.endswith("s") and not token.endswith(("ss", "us", "is")):
        token = token[:-1]
    return _FOOD_SPELLINGS.get(token, token)


def food_key(description: str) -> str:
    """Grouping key for a meal description: case, punctuation, filler words,
    amounts ("one medium", "40g", "×3"), plurals and word order are ignored,
    and a plain piece of fruit is keyed by the fruit alone. Falls back to the
    lower-cased text when the description is nothing but filler."""
    text = str(description or "").lower().replace("&", " and ").replace("+", " plus ")
    tokens = [t for t in re.findall(r"[a-z0-9]+", text) if t not in _FOOD_STOPWORDS]
    named = {_food_token(t) for t in tokens
             if t not in _FOOD_AMOUNT_WORDS and not re.fullmatch(r"\d+(?:g|kg|ml|cl|l|oz)?|x\d+", t)}
    if not named:
        named = set(tokens)
    fruit = named - _FRUIT_VARIETY_WORDS
    if len(fruit) == 1 and fruit <= _PLAIN_FRUIT:
        named = fruit
    return " ".join(sorted(named)) or text.strip()


def merge_food_keys(entries: Sequence[tuple[str, float | None]]) -> dict[str, str]:
    """``{food_key: key of the food it counts as}`` for (description, carbs)
    pairs. Keys whose words overlap by ``_FOOD_MERGE_JACCARD`` join the
    most-logged of them, so near-identical descriptions are ranked as one
    food — unless both have carbs and those differ by more than 30%, which
    means they are not the same plate."""
    count: dict[str, int] = {}
    carbs: dict[str, list[float]] = {}
    for description, c in entries:
        k = food_key(description)
        count[k] = count.get(k, 0) + 1
        if c is not None:
            carbs.setdefault(k, []).append(float(c))
    heads: list[tuple[str, set[str], float | None]] = []
    out: dict[str, str] = {}
    for k in sorted(count, key=lambda x: (-count[x], x)):
        words = set(k.split())
        c = float(np.median(carbs[k])) if k in carbs else None
        for head, head_words, head_c in heads:
            if len(words & head_words) / len(words | head_words) < _FOOD_MERGE_JACCARD:
                continue
            if c and head_c and min(c, head_c) / max(c, head_c) < _FOOD_MERGE_CARB_RATIO:
                continue
            out[k] = head
            break
        else:
            heads.append((k, words, c))
            out[k] = k
    return out


def key_of(item: dict[str, Any]) -> str:
    """The food a sitting or food-summary row counts as: the merged key
    ``analyse`` attached, else the plain key of its description."""
    return item.get("food_key") or food_key(item.get("description") or "")

_trapezoid = getattr(np, "trapezoid", None) or np.trapz  # numpy<2 fallback

# Unlogged-rise detection (daytime, away from logged meals and activities).
_UNLOGGED_RISE_MMOL = 2.0
_UNLOGGED_WITHIN_MIN = 60
_UNLOGGED_MEAL_GAP_MIN = 60
_UNLOGGED_LATE_LOG_MIN = 15
_UNLOGGED_HOURS = (6, 23)


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------
def _conn(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_SQL)
    # Added after the table shipped: three helpings used to be three rows.
    if "servings" not in {r[1] for r in conn.execute("PRAGMA table_info(meals)")}:
        conn.execute("ALTER TABLE meals ADD COLUMN servings REAL NOT NULL DEFAULT 1")
        conn.commit()
    return conn


def normalise_eaten_at(value: str) -> str:
    """Accept ``YYYY-MM-DDTHH:MM[:SS]`` (local) → ``YYYY-MM-DDTHH:MM``."""
    try:
        dt = datetime.fromisoformat(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(f"eaten_at must be a local ISO datetime, got {value!r}") from None
    if dt.tzinfo is not None:  # convert to local wall clock
        dt = dt.astimezone().replace(tzinfo=None)
    return dt.strftime("%Y-%m-%dT%H:%M")


def _clean_macro(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return round(f, 1) if np.isfinite(f) and 0 <= f < 10000 else None


def _clean_servings(v: Any) -> float:
    """How many portions this one row stands for (0.25-20, default 1).

    The macros stored are the TOTAL for all of them, so three tacos are one
    row with ``servings=3`` — not three rows that each claim the same
    glucose rise.
    """
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 1.0
    if not np.isfinite(f) or not 0.25 <= f <= 20:
        return 1.0
    return round(f, 2)


def save_meal(db_path: str, meal: dict[str, Any], meal_id: int | None = None) -> int:
    eaten_at = normalise_eaten_at(meal.get("eaten_at", ""))
    description = str(meal.get("description") or "").strip()[:300]
    if not description:
        raise ValueError("description is required")
    source = meal.get("source") if meal.get("source") in SOURCES else "manual"
    tags = meal.get("tags")
    if isinstance(tags, (list, tuple)):
        tags = ",".join(str(t).strip().lower() for t in tags if str(t).strip())
    estimate = meal.get("estimate")
    values = (
        eaten_at, eaten_at[:10], description,
        *(_clean_macro(meal.get(f)) for f in MACRO_FIELDS),
        (tags or None), _clean_servings(meal.get("servings", 1)), source,
        json.dumps(estimate) if estimate else None,
    )
    conn = _conn(db_path)
    try:
        if meal_id is None:
            cur = conn.execute(
                "INSERT INTO meals (eaten_at, date, description, carbs_g, sugar_g, protein_g, "
                "fat_g, fibre_g, kcal, tags, servings, source, estimate_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                values,
            )
            conn.commit()
            return int(cur.lastrowid)
        cur = conn.execute(
            "UPDATE meals SET eaten_at=?, date=?, description=?, carbs_g=?, sugar_g=?, protein_g=?, "
            # An edit that sends no estimate (fixing a portion or a macro) keeps the
            # photo breakdown the row already has.
            "fat_g=?, fibre_g=?, kcal=?, tags=?, servings=?, source=?, "
            "estimate_json=COALESCE(?, estimate_json) WHERE id=?",
            (*values, meal_id),
        )
        conn.commit()
        if cur.rowcount == 0:
            raise KeyError(meal_id)
        return meal_id
    finally:
        conn.close()


def delete_meal(db_path: str, meal_id: int) -> bool:
    conn = _conn(db_path)
    try:
        cur = conn.execute("DELETE FROM meals WHERE id = ?", (meal_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def get_meals(db_path: str, start: str, end: str) -> list[dict[str, Any]]:
    """Meals on local dates [start, end], oldest first."""
    conn = _conn(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM meals WHERE date >= ? AND date <= ? ORDER BY eaten_at", (start, end)
        ).fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        d = {k: r[k] for k in r.keys()}
        d.pop("estimate_json", None)
        d["tags"] = [t for t in (d.get("tags") or "").split(",") if t]
        out.append({k: v for k, v in d.items() if v is not None})
    return out


def get_meal(db_path: str, meal_id: int) -> dict[str, Any] | None:
    conn = _conn(db_path)
    try:
        r = conn.execute("SELECT * FROM meals WHERE id = ?", (meal_id,)).fetchone()
    finally:
        conn.close()
    if r is None:
        return None
    d = {k: r[k] for k in r.keys()}
    d.pop("estimate_json", None)
    d["tags"] = [t for t in (d.get("tags") or "").split(",") if t]
    return {k: v for k, v in d.items() if v is not None}


def daily_meal_metrics(db_path: str, start: str, end: str) -> dict[str, dict[str, Any]]:
    """``{date: {meals_logged, meal_carbs_g, last_meal_hour, first_meal_hour}}``.

    ``last_meal_hour`` is a decimal local hour (20.5 = 20:30); the night that
    follows is keyed to the NEXT date in sleep_summary (wake-date keying).
    """
    out: dict[str, dict[str, Any]] = {}
    for m in get_meals(db_path, start, end):
        d = out.setdefault(m["date"], {"meals_logged": 0})
        d["meals_logged"] += 1
        if m.get("carbs_g") is not None:
            d["meal_carbs_g"] = round(d.get("meal_carbs_g", 0) + m["carbs_g"], 1)
        else:
            d["meals_missing_carbs"] = d.get("meals_missing_carbs", 0) + 1
        hour = int(m["eaten_at"][11:13]) + int(m["eaten_at"][14:16]) / 60
        d["first_meal_hour"] = round(min(d.get("first_meal_hour", 99), hour), 2)
        d["last_meal_hour"] = round(max(d.get("last_meal_hour", -1), hour), 2)
    # A partial sum read as the day's total makes an un-filled meal look like
    # a low-carb day, so the total is only reported when every meal has carbs.
    for d in out.values():
        if d.get("meals_missing_carbs"):
            d.pop("meal_carbs_g", None)
    return out


def recent_staples(db_path: str, limit: int = 10, days: int = 365) -> list[dict[str, Any]]:
    """Most-logged meals of the last ``days`` — one-tap re-log chips (top 10).

    Uses the latest macros for each description (case-insensitive). The join
    is on the newest **row id**, not the newest timestamp: three helpings
    logged at the same minute share one ``MAX(eaten_at)`` and used to come
    back as three identical chips.
    """
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    conn = _conn(db_path)
    try:
        rows = conn.execute(
            """
            SELECT m.* , c.n FROM meals m
            JOIN (SELECT lower(description) AS d, COUNT(*) AS n,
                         MAX(eaten_at) AS last, MAX(id) AS newest
                  FROM meals WHERE date >= ? GROUP BY lower(description)) c
              ON m.id = c.newest
            ORDER BY c.n DESC, c.last DESC LIMIT ?
            """,
            (since, limit),
        ).fetchall()
    finally:
        conn.close()
    return [
        # ``servings`` goes with the macros: they are the total for that many,
        # and the form needs both to work out one portion.
        {k: r[k] for k in ("description", *MACRO_FIELDS, "tags", "n") if r[k] is not None}
        | {"short": display_name(r["description"]), "servings": r["servings"] or 1}
        for r in rows
    ]


# A chip or a list row wants a name, not a paragraph. Photo estimates used to
# write whole sentences, so shorten for display while the full text stays in
# the database (the AI and the plant counter both read it).
_NAME_MAX = 38
_NAME_MIN = 12
_NAME_SPLITS = (",", " followed by ", " alongside ", " served with ", " and a ", " with ")


def display_name(description: str, limit: int = _NAME_MAX) -> str:
    """A short label for ``description`` — its first clause, else truncated."""
    text = " ".join(str(description or "").split())
    if len(text) <= limit:
        return text
    for sep in _NAME_SPLITS:
        head = text.split(sep, 1)[0].strip(" .;:-")
        if _NAME_MIN <= len(head) <= limit:
            return head
    cut = text[:limit].rsplit(" ", 1)[0].strip(" ,.;:-")
    return (cut or text[:limit].strip()) + "\u2026"


# ---------------------------------------------------------------------------
# Typing a meal: your own history first
# ---------------------------------------------------------------------------
_SUGGEST_DAYS = 400
_SUGGEST_LIMIT = 6


def _median(values: list[float]) -> float | None:
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    mid = len(vals) // 2
    med = vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2
    return round(med, 1)


def suggest_meals(db_path: str, query: str, limit: int = _SUGGEST_LIMIT,
                  days: int = _SUGGEST_DAYS) -> list[dict[str, Any]]:
    """Past meals matching the typed text, with the macros to reuse.

    The cheapest and most accurate way to fill a repeat meal: no model call,
    no network, and the numbers are whatever the user accepted last time.
    Each macro is the **median** of that meal's logged values, so one
    mistyped entry does not skew a staple. A description matches when every
    word typed appears in it (word order and filler ignored, as in
    ``food_key``), which makes "porr ban" find "Porridge with banana".
    """
    tokens = [t for t in re.findall(r"[a-z0-9]+", str(query or "").lower())
              if t not in _FOOD_STOPWORDS]
    if not tokens:
        return []
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    conn = _conn(db_path)
    try:
        rows = conn.execute(
            "SELECT description, eaten_at, tags, servings, "
            + ", ".join(MACRO_FIELDS)
            + " FROM meals WHERE date >= ? ORDER BY eaten_at DESC",
            (since,),
        ).fetchall()
    finally:
        conn.close()

    groups: dict[str, dict[str, Any]] = {}
    for r in rows:
        desc = r["description"] or ""
        hay = " " + " ".join(re.findall(r"[a-z0-9]+", desc.lower())) + " "
        # Every typed word must appear, as a whole word or the start of one.
        if not all(f" {t}" in hay for t in tokens):
            continue
        g = groups.setdefault(food_key(desc), {
            "description": desc, "n": 0, "last": r["eaten_at"], "tags": r["tags"],
            "_macros": {f: [] for f in MACRO_FIELDS},
        })
        g["n"] += 1
        # Stored macros are the total for ``servings`` portions: compare like
        # with like, so a half portion does not drag the median down.
        per = float(r["servings"] or 1) or 1.0
        for f in MACRO_FIELDS:
            if r[f] is not None:
                g["_macros"][f].append(float(r[f]) / per)

    out = []
    for g in groups.values():
        macros = {f: _median(v) for f, v in g.pop("_macros").items()}
        macros = {f: (None if v is None else round(v, 1)) for f, v in macros.items()}
        entry = {k: v for k, v in g.items() if v is not None}
        entry["servings"] = 1
        entry |= {f: v for f, v in macros.items() if v is not None}
        entry["source"] = "history"
        entry["short"] = display_name(entry["description"])
        entry["has_macros"] = any(v is not None for v in macros.values())
        out.append(entry)
    # Most recent first, then (stably) most-logged; a meal with macros beats
    # one without, since the point of a suggestion is the numbers.
    out.sort(key=lambda e: e["last"], reverse=True)
    out.sort(key=lambda e: (not e["has_macros"], -e["n"]))
    return out[:limit]


def known_macros(db_path: str, description: str, servings: float = 1.0) -> dict[str, float]:
    """Macros for a food this user has logged before under the same name
    (as ``food_key`` sees it): the median per portion times ``servings``.
    Empty when the food is new or was never logged with numbers."""
    key = food_key(description)
    for hit in suggest_meals(db_path, description, limit=_SUGGEST_LIMIT):
        if hit.get("has_macros") and food_key(hit["description"]) == key:
            return {f: round(float(hit[f]) * servings, 1) for f in MACRO_FIELDS if hit.get(f) is not None}
    return {}


# ---------------------------------------------------------------------------
# Open Food Facts
# ---------------------------------------------------------------------------
OFF_URL = "https://world.openfoodfacts.org/api/v2/product/{code}.json"
_OFF_FIELDS = "product_name,brands,serving_size,serving_quantity,nutriments"


def lookup_barcode(code: str, timeout: float = 10) -> dict[str, Any] | None:
    """Per-100 g macros (and serving size when known) for a barcode, or None."""
    code = "".join(ch for ch in str(code) if ch.isdigit())
    if not 6 <= len(code) <= 14:
        raise ValueError("barcode must be 6-14 digits")
    r = requests.get(
        OFF_URL.format(code=code), params={"fields": _OFF_FIELDS}, timeout=timeout,
        headers={"User-Agent": "garmin-insights/1.0 (personal health dashboard)"},
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    body = r.json()
    if body.get("status") != 1 or not body.get("product"):
        return None
    p = body["product"]
    n = p.get("nutriments") or {}

    def g(key: str) -> float | None:
        return _clean_macro(n.get(f"{key}_100g"))

    # Many EU entries carry energy only in kJ (``energy_100g`` is always kJ).
    kcal = g("energy-kcal")
    if kcal is None:
        kj = next((v for v in (g("energy-kj"), g("energy")) if v is not None), None)
        kcal = round(kj / 4.184, 1) if kj is not None else None
    # Either field can come back as null for sparse products.
    brand = str(p.get("brands") or "").split(",")[0].strip()
    name = " ".join(x for x in (brand, str(p.get("product_name") or "").strip()) if x)
    return {
        "barcode": code,
        "name": name or code,
        "per_100g": {
            "carbs_g": g("carbohydrates"), "sugar_g": g("sugars"), "protein_g": g("proteins"),
            "fat_g": g("fat"), "fibre_g": g("fiber"), "kcal": kcal,
        },
        "serving_g": _clean_macro(p.get("serving_quantity")),
        "serving_size": p.get("serving_size"),
    }


# ---------------------------------------------------------------------------
# Photo estimate (Claude vision)
# ---------------------------------------------------------------------------
_ESTIMATE_TOOL = {
    "name": "record_meal_estimate",
    "description": "Record the estimated contents and macronutrients of the meal in the photo.",
    "input_schema": {
        "type": "object",
        "properties": {
            "description": {
                "type": "string",
                "description": ("SHORT meal name for a list: 2-6 words, at most 38 characters "
                                "(e.g. 'Street taco with salsa', 'Yogurt bowl with granola'). "
                                "Never a sentence, and no portion detail - that goes in items and detail."),
            },
            "detail": {
                "type": "string",
                "description": "The full description of what was eaten, one sentence.",
            },
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "grams": {"type": "number"},
                    },
                    "required": ["name"],
                },
            },
            "carbs_g": {"type": "number"},
            "sugar_g": {"type": "number"},
            "protein_g": {"type": "number"},
            "fat_g": {"type": "number"},
            "fibre_g": {"type": "number"},
            "kcal": {"type": "number"},
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Lower-case food-type tags, e.g. 'refined carbs', 'wholegrain', 'fruit', 'dairy', 'alcohol', 'fried', 'high protein', 'sweet'.",
            },
            "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
            "notes": {"type": "string", "description": "Anything uncertain (hidden sauces, portion size)."},
        },
        "required": ["description", "carbs_g", "protein_g", "fat_g", "kcal", "confidence"],
    },
}

_ESTIMATE_PROMPT = (
    "Estimate this meal for a personal food log that is compared against a "
    "continuous glucose monitor. Identify each item and its likely portion in "
    "grams, then total the carbohydrate, sugar, protein, fat, fibre and kcal. "
    "Prefer typical UK portions when unsure and say what you were unsure of. "
    "Name the meal in 2-6 words, as it would read in a list ('Street taco with "
    "salsa'); put the full description in 'detail' and the items in 'items'."
    "\n\nIf an image is a nutrition label, a nutrition table or a screenshot of "
    "one (a packet, a website or an app) rather than food, do NOT estimate: "
    "read the printed values exactly. Use the per-serving / per-pack column "
    "when there is one, otherwise the per-100 g column, and scale to the "
    "amount the user says they ate if they give one. Name the product if it "
    "is shown, set confidence to 'high' when the figures are legible, and say "
    "in 'notes' which basis the numbers are for, e.g. 'Read from the label: "
    "per 30 g serving'."
)

_ESTIMATE_MULTI_NOTE = (
    "\n\nMultiple photos are attached for this single meal (e.g. different angles, "
    "courses, drinks, or nutrition labels). Combine all items across the photos "
    "without double-counting items shown from more than one angle, and prefer exact "
    "values from any nutrition label shown."
)

_MEDIA_TYPES = ("image/jpeg", "image/png", "image/webp", "image/gif")
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_PHOTOS = 5

GEMINI_API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

_GEMINI_ESTIMATE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "description": {"type": "STRING"},
        "detail": {"type": "STRING"},
        "items": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "name": {"type": "STRING"},
                    "grams": {"type": "NUMBER"},
                },
                "required": ["name"],
            },
        },
        "carbs_g": {"type": "NUMBER"},
        "sugar_g": {"type": "NUMBER"},
        "protein_g": {"type": "NUMBER"},
        "fat_g": {"type": "NUMBER"},
        "fibre_g": {"type": "NUMBER"},
        "kcal": {"type": "NUMBER"},
        "tags": {"type": "ARRAY", "items": {"type": "STRING"}},
        "confidence": {"type": "STRING", "enum": ["low", "medium", "high"]},
        "notes": {"type": "STRING"},
    },
    "required": ["description", "items", "carbs_g", "protein_g", "fat_g", "kcal", "confidence", "notes"],
}


def _validate_photos(images: list[tuple[str, str]]) -> None:
    if not images:
        raise ValueError("at least one image is required")
    if len(images) > MAX_PHOTOS:
        raise ValueError(f"at most {MAX_PHOTOS} images are allowed")
    for image_b64, media_type in images:
        if media_type not in _MEDIA_TYPES:
            raise ValueError(f"unsupported image type {media_type!r}")
        try:
            raw = base64.b64decode(image_b64, validate=True)
        except Exception:
            raise ValueError("image is not valid base64") from None
        if len(raw) > MAX_IMAGE_BYTES:
            raise ValueError("image is larger than 5 MB")


def _build_estimate_prompt(n_images: int, note: str = "") -> str:
    prompt = _ESTIMATE_PROMPT
    if n_images > 1:
        prompt += _ESTIMATE_MULTI_NOTE
    if note.strip():
        prompt += f"\n\nThe user adds: {note.strip()[:500]}"
    return prompt


def _normalise_estimate(est: dict[str, Any]) -> dict[str, Any]:
    out = dict(est)
    for f in MACRO_FIELDS:
        if f in out:
            out[f] = _clean_macro(out[f])
    out["tags"] = [str(t).lower() for t in out.get("tags") or []][:8]
    # Models drift back into sentences; keep the long version as the detail
    # so the log stays readable whatever comes back.
    name = " ".join(str(out.get("description") or "").split())
    if len(name) > _NAME_MAX:
        out.setdefault("detail", name)
        out["description"] = display_name(name)
    return out


def estimate_from_photos(client: Any, model: str, images: list[tuple[str, str]],
                         note: str = "") -> dict[str, Any]:
    """Ask Claude for a structured macro estimate from 1..MAX_PHOTOS meal photos."""
    _validate_photos(images)
    content: list[dict[str, Any]] = [
        {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": image_b64}}
        for image_b64, media_type in images
    ]
    content.append({"type": "text", "text": _build_estimate_prompt(len(images), note)})
    response = client.messages.create(
        model=model,
        max_tokens=1500,
        tools=[_ESTIMATE_TOOL],
        tool_choice={"type": "tool", "name": _ESTIMATE_TOOL["name"]},
        messages=[{"role": "user", "content": content}],
    )
    for block in response.content:
        if getattr(block, "type", None) == "tool_use":
            return _normalise_estimate(block.input)
    raise RuntimeError("model returned no estimate")


def estimate_from_photos_gemini(
    api_key: str,
    model: str,
    images: list[tuple[str, str]],
    note: str = "",
    timeout: float = 45,
) -> dict[str, Any]:
    """Ask Gemini REST API for a structured macro estimate from 1..MAX_PHOTOS meal photos."""
    if not (api_key or "").strip():
        raise ValueError("GEMINI_API_KEY is not set")
    _validate_photos(images)
    parts: list[dict[str, Any]] = [
        {"inline_data": {"mime_type": media_type, "data": image_b64}}
        for image_b64, media_type in images
    ]
    parts.append({"text": _build_estimate_prompt(len(images), note)})
    payload = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseSchema": _GEMINI_ESTIMATE_SCHEMA,
            "temperature": 0.2,
            "maxOutputTokens": 1500,
        },
    }
    r = requests.post(
        GEMINI_API_URL.format(model=model),
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key.strip()},
        json=payload,
        timeout=timeout,
    )
    if not r.ok:
        detail = r.text[:400]
        try:
            detail = r.json().get("error", {}).get("message") or detail
        except Exception:
            pass
        raise RuntimeError(f"Gemini API HTTP {r.status_code}: {detail}")
    body = r.json()
    for cand in body.get("candidates") or []:
        for part in (cand.get("content") or {}).get("parts") or []:
            text = part.get("text")
            if text:
                try:
                    parsed = json.loads(text)
                except json.JSONDecodeError as ex:
                    raise RuntimeError(f"Gemini returned invalid JSON: {ex}") from None
                if isinstance(parsed, dict):
                    return _normalise_estimate(parsed)
    raise RuntimeError("Gemini returned no estimate")


_TEXT_ESTIMATE_PROMPT = (
    "Estimate the macronutrients of a meal from the user's own description, "
    "for a personal food log that is compared against a continuous glucose "
    "monitor. Work out each item and its likely portion in grams, then total "
    "the carbohydrate, sugar, protein, fat, fibre and kcal. The description "
    "may be terse ('2 slices toast, 2 eggs') or name a brand. Use the "
    "portions the user gives; where none is given assume a typical UK "
    "portion and say so in the notes. Set confidence to 'low' when the "
    "description is too vague to size the meal."
)

_TEXT_MAX_CHARS = 500


def _text_estimate_prompt(description: str) -> str:
    text = " ".join(str(description or "").split())[:_TEXT_MAX_CHARS]
    if not text:
        raise ValueError("a meal description is required")
    return f"{_TEXT_ESTIMATE_PROMPT}\n\nThe meal: {text}"


# ---------------------------------------------------------------------------
# Nutrition from a web link (product or recipe page)
# ---------------------------------------------------------------------------
_PAGE_MAX_BYTES = 2_000_000
_PAGE_TEXT_CHARS = 6000
_PAGE_REDIRECTS = 4
_PAGE_UA = "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
_NUTRITION_WORDS = re.compile(
    r"carbohydrate|\bcarbs\b|\bkcal\b|calories|of which sugars|nutrition", re.I)
_URL_RE = re.compile(r"^https?://\S+$", re.I)

_PAGE_ESTIMATE_PROMPT = (
    "Below is text taken from a product or recipe web page. Fill in a food-log "
    "entry from the nutrition information it STATES - read the figures, do not "
    "estimate them. Use the per-serving / per-portion / per-pack values when "
    "the page gives them, otherwise per 100 g (or per 100 ml). Name the product "
    "or dish in 2-6 words. In 'notes' say which basis the numbers are for, "
    "e.g. 'From the page: per 150 g pot'. Set confidence to 'high' when the "
    "page states the figures, and 'low' (with your best estimate) when it "
    "does not state them at all."
)


def looks_like_url(text: str) -> bool:
    return bool(_URL_RE.match(str(text or "").strip()))


def _check_public_host(url: str) -> None:
    """Refuse anything but http(s) to a public address. The fetch runs on the
    home network, so a link must not be able to reach the router, Home
    Assistant or this machine."""
    import ipaddress
    import socket
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("that is not a web link")
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or None, proto=socket.IPPROTO_TCP)
    except OSError:
        raise ValueError("could not find that website") from None
    for info in infos:
        if not ipaddress.ip_address(info[4][0]).is_global:
            raise ValueError("that link points at a private address")


def _html_to_text(html: str) -> str:
    import html as _html
    text = re.sub(r"(?is)<(script|style|noscript|svg|template)\b.*?</\1>", " ", html)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return " ".join(_html.unescape(text).split())


def extract_page_nutrition(html: str) -> str:
    """The parts of a page that carry its nutrition: the title, any
    schema.org blocks that mention nutrition, and the visible text around the
    nutrition table. Raises ``ValueError`` when the page has none."""
    title = re.search(r"(?is)<title[^>]*>(.*?)</title>", html)
    parts = [f"Page title: {_html_to_text(title.group(1))[:200]}"] if title else []
    for block in re.findall(r'(?is)<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html):
        if re.search(r"nutrition|calories", block, re.I):
            parts.append("Structured data: " + " ".join(block.split())[:2500])
    text = _html_to_text(html)
    hits = [m.start() for m in _NUTRITION_WORDS.finditer(text)]
    if hits:
        # The densest stretch of nutrition words is the table itself.
        best = max(hits, key=lambda h: sum(1 for x in hits if h <= x < h + 1500))
        parts.append("Page text: " + text[max(0, best - 600): best + 2400])
    if len(parts) <= (1 if title else 0):
        raise ValueError(
            "no nutrition information found on that page (some shops only show it "
            "to a real browser) - send a screenshot of the nutrition table instead")
    return "\n\n".join(parts)[:_PAGE_TEXT_CHARS]


def page_nutrition_text(url: str, timeout: float = 12) -> str:
    """Fetch a product / recipe page and return its nutrition text."""
    from urllib.parse import urljoin

    url = str(url or "").strip()
    for _ in range(_PAGE_REDIRECTS + 1):
        _check_public_host(url)
        try:
            r = requests.get(url, timeout=timeout, stream=True, allow_redirects=False,
                             headers={"User-Agent": _PAGE_UA, "Accept": "text/html,*/*;q=0.5",
                                      "Accept-Language": "en-GB,en;q=0.8"})
        except requests.RequestException:
            raise ValueError("could not reach that website") from None
        if r.is_redirect and r.headers.get("Location"):
            url = urljoin(url, r.headers["Location"])
            r.close()
            continue
        break
    else:
        raise ValueError("that link redirects too many times")
    try:
        if not r.ok:
            raise ValueError(
                f"the website refused the request (HTTP {r.status_code}) - "
                "send a screenshot of the nutrition table instead")
        if "html" not in r.headers.get("Content-Type", "html").lower():
            raise ValueError("that link is not a web page")
        raw = r.raw.read(_PAGE_MAX_BYTES + 1, decode_content=True)
    finally:
        r.close()
    return extract_page_nutrition(raw[:_PAGE_MAX_BYTES].decode(r.encoding or "utf-8", errors="replace"))


def page_estimate_prompt(page_text: str) -> str:
    return f"{_PAGE_ESTIMATE_PROMPT}\n\n{page_text}"


def estimate_from_text(client: Any, model: str, description: str,
                       prompt: str | None = None) -> dict[str, Any]:
    """Structured macro estimate from a typed description (Claude, no image).

    The same tool schema the photo path uses, so the browser fills the form
    the same way — but with no image tokens, which makes it cheap enough to
    run on every typed meal that has no macros yet.
    """
    response = client.messages.create(
        model=model,
        max_tokens=1200,
        tools=[_ESTIMATE_TOOL],
        tool_choice={"type": "tool", "name": _ESTIMATE_TOOL["name"]},
        messages=[{"role": "user", "content": prompt or _text_estimate_prompt(description)}],
    )
    for block in response.content:
        if getattr(block, "type", None) == "tool_use":
            return _normalise_estimate(block.input)
    raise RuntimeError("model returned no estimate")


def estimate_from_text_gemini(api_key: str, model: str, description: str,
                              timeout: float = 30, prompt: str | None = None) -> dict[str, Any]:
    """Structured macro estimate from a typed description (Gemini REST)."""
    if not (api_key or "").strip():
        raise ValueError("GEMINI_API_KEY is not set")
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt or _text_estimate_prompt(description)}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseSchema": _GEMINI_ESTIMATE_SCHEMA,
            "temperature": 0.2,
            "maxOutputTokens": 1200,
        },
    }
    r = requests.post(
        GEMINI_API_URL.format(model=model),
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key.strip()},
        json=payload,
        timeout=timeout,
    )
    if not r.ok:
        detail = r.text[:400]
        try:
            detail = r.json().get("error", {}).get("message") or detail
        except Exception:
            pass
        raise RuntimeError(f"Gemini API HTTP {r.status_code}: {detail}")
    for cand in r.json().get("candidates") or []:
        for part in (cand.get("content") or {}).get("parts") or []:
            if part.get("text"):
                try:
                    parsed = json.loads(part["text"])
                except json.JSONDecodeError as ex:
                    raise RuntimeError(f"Gemini returned invalid JSON: {ex}") from None
                if isinstance(parsed, dict):
                    return _normalise_estimate(parsed)
    raise RuntimeError("Gemini returned no estimate")


def estimate_from_photo(client: Any, model: str, image_b64: str, media_type: str,
                        note: str = "") -> dict[str, Any]:
    """Ask Claude for a structured macro estimate of a single meal photo."""
    return estimate_from_photos(client, model, [(image_b64, media_type)], note=note)


# ---------------------------------------------------------------------------
# Glucose response
# ---------------------------------------------------------------------------
def _is_walk(activity_type: Any) -> bool:
    t = str(activity_type or "").lower()
    return "walk" in t or "hik" in t


def _activity_windows(db_path: str, start: str, end: str, workouts_only: bool = False,
                      ) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
    """Recorded activities as local-naive (start, end) windows.
    ``workouts_only`` leaves out walks and hikes."""
    s = (datetime.fromisoformat(start) - timedelta(days=1)).strftime("%Y-%m-%d")
    e = (datetime.fromisoformat(end) + timedelta(days=2)).strftime("%Y-%m-%d")
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(activity_summary)")}
            # Older databases have no activity_type: every activity is a workout.
            typ = "activity_type" if "activity_type" in cols else "NULL AS activity_type"
            df = pd.read_sql_query(
                f"SELECT time, elapsed_duration, {typ} FROM activity_summary WHERE time >= ? AND time < ?",
                conn, params=(s, e),
            )
        finally:
            conn.close()
    except Exception:
        return []
    if workouts_only and not df.empty:
        df = df[~df["activity_type"].map(_is_walk)]
    if df.empty:
        return []
    # activity_summary.time is the GMT start time.
    starts = pd.to_datetime(df["time"], format="ISO8601", utc=True)
    local = glucose._to_local_naive(pd.DatetimeIndex(starts))
    durs = pd.to_timedelta(df["elapsed_duration"].fillna(0), unit="s")
    return [(st, st + d) for st, d in zip(local, durs)]


def _steps_series(db_path: str, start: str, end: str) -> pd.Series:
    """Garmin 15-min step buckets as a local-naive-indexed Series (bucket start)."""
    s = (datetime.fromisoformat(start) - timedelta(days=1)).strftime("%Y-%m-%d")
    e = (datetime.fromisoformat(end) + timedelta(days=2)).strftime("%Y-%m-%d")
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            df = pd.read_sql_query(
                "SELECT time, steps_count FROM steps_intraday "
                "WHERE time >= ? AND time < ? AND steps_count IS NOT NULL",
                conn, params=(s, e),
            )
        finally:
            conn.close()
    except Exception:
        return pd.Series(dtype=float)
    if df.empty:
        return pd.Series(dtype=float)
    ts = pd.to_datetime(df["time"], format="ISO8601", utc=True, errors="coerce")
    ok = ts.notna()
    if not ok.any():
        return pd.Series(dtype=float)
    local = glucose._to_local_naive(pd.DatetimeIndex(ts[ok]))
    steps = pd.Series(pd.to_numeric(df.loc[ok, "steps_count"], errors="coerce").to_numpy(), index=local)
    # Several devices can report the same bucket; keep the largest.
    return steps.groupby(level=0).max().sort_index()


def post_meal_steps(steps: pd.Series, t0: pd.Timestamp) -> int | None:
    """Steps in the hour after eating, or ``None`` when there is no step data then.

    Buckets are 15 min and stamped at their start, so the bucket the meal falls
    in counts from the meal onwards.
    """
    if steps.empty:
        return None
    lo = t0.floor("15min")
    win = steps[(steps.index >= lo) & (steps.index < t0 + pd.Timedelta(minutes=_WALK_WINDOW_MIN))]
    if win.empty:
        return None
    return int(win.sum())


def _window(curve: pd.Series, t0: pd.Timestamp, a_min: float, b_min: float) -> pd.Series:
    return curve[(curve.index >= t0 + pd.Timedelta(minutes=a_min)) &
                 (curve.index <= t0 + pd.Timedelta(minutes=b_min))]


def meal_response(curve: pd.Series, t0: pd.Timestamp, interval_min: float,
                  until_min: float | None = None) -> dict[str, Any] | None:
    """Response metrics for one meal from a clean local-time glucose curve (mmol/L).

    ``until_min`` ends the rise window early (the next meal arrived): peak and
    iAUC are measured up to there and no dip is reported."""
    peak_window = min(_PEAK_WINDOW_MIN, until_min) if until_min else _PEAK_WINDOW_MIN
    pre = _window(curve, t0, -_BASELINE_MIN, 0)
    post = _window(curve, t0, 0, peak_window)
    # Use the spacing of the readings around THIS meal: a window-wide median
    # (1 min once Juggluco data exists) would reject meals that fall in a
    # 15-min LibreView-only stretch for "too few points".
    around = _window(curve, t0, -_BASELINE_MIN, _DIP_WINDOW[1])
    if len(around) >= 3:
        diffs = np.diff(around.index.as_unit("ns").asi8) / 6e10  # ns → minutes
        diffs = diffs[diffs > 0]
        if diffs.size:
            interval_min = float(np.clip(np.median(diffs), 1.0, 15.0))
    expected = peak_window / interval_min
    # A gap in the readings used to drop the meal altogether — including a
    # lunch whose peak was already on record before the sensor cut out. Keep
    # what was seen as a lower bound, marked ``incomplete`` so it is shown
    # but never ranked.
    incomplete = False
    if pre.empty:
        # No reading before eating: the first ones after it stand in, which
        # can only understate the rise.
        pre = _window(curve, t0, 0, _BASELINE_MIN).iloc[:3]
        incomplete = True
    if len(post) < max(3, _MIN_WINDOW_COVERAGE * expected):
        incomplete = True
    if pre.empty or len(post) < 3 or (
            incomplete and (post.index[-1] - post.index[0]).total_seconds() / 60 < _INCOMPLETE_MIN_SPAN):
        return None
    baseline = float(pre.median())
    peak_t = post.idxmax()
    peak = float(post.max())
    mins = (post.index - t0).total_seconds().to_numpy() / 60
    excess = np.clip(post.to_numpy() - baseline, 0, None)
    iauc = float(_trapezoid(excess, mins)) / 60 if len(post) > 1 else 0.0
    out: dict[str, Any] = {
        "baseline_mmol": round(baseline, 1),
        "peak_mmol": round(peak, 1),
        "rise_mmol": round(max(0.0, peak - baseline), 1),
        "time_to_peak_min": int(round((peak_t - t0).total_seconds() / 60)),
        "iauc_mmol_h": round(iauc, 2),
    }
    late = _window(curve, t0, *_DIP_WINDOW)
    if not until_min and len(late) >= max(3, _MIN_WINDOW_COVERAGE * (_DIP_WINDOW[1] - _DIP_WINDOW[0]) / interval_min):
        low = float(late.min())
        dip = baseline - low
        out["dip_mmol"] = round(dip, 1) if dip >= _DIP_MIN_MMOL else 0.0
        out["dip_min_after"] = int(round((late.idxmin() - t0).total_seconds() / 60))
    if incomplete:
        out["incomplete"] = True
    elif len(post) < 0.85 * expected:
        out["partial"] = True
    if out["time_to_peak_min"] <= 10 and out["rise_mmol"] >= 0.5:
        out["late_log"] = True
    return out


def _clean_curve(df: pd.DataFrame) -> pd.Series:
    clean = df[glucose.clean_mask(df)]
    return pd.Series(clean["mmol"].to_numpy(), index=pd.DatetimeIndex(clean["local"])).sort_index()


def _time_bucket(eaten_at: str) -> str:
    """Map local ``YYYY-MM-DDTHH:MM`` to ``breakfast`` / ``lunch`` / ``dinner``."""
    hour = int(eaten_at[11:13])
    if hour < 11:
        return "breakfast"
    if hour < 16:
        return "lunch"
    return "dinner"


_TIME_BUCKETS = ("breakfast", "lunch", "dinner")
_CHECKIN_WINDOW_MIN = (90, 240)
_SLUGGISHNESS_METRICS = ("dip_mmol", "rise_mmol", "iauc_mmol_h", "carbs_g")
_LATE_MEAL_CUTOFF_HOUR = 19.5
_LATE_MEAL_CORR_METRICS = (
    "hr_dip_pct",
    "hr_nadir_pct_of_night",
    "avgOvernightHrv",
    "deepSleepMinutes",
    "glucose_overnight_mmol",
)
_LATE_MEAL_SPLIT_METRICS = (
    "meal_to_sleep_hours",
    "hr_dip_pct",
    "hr_nadir_pct_of_night",
    "waso_minutes",
    "avgOvernightHrv",
    "deepSleepMinutes",
    "sleepScore",
    "glucose_overnight_mmol",
)


def _rank_array(a: np.ndarray) -> np.ndarray:
    """Average-tie ranks in pure NumPy (matches ``scipy.stats.rankdata``)."""
    order = np.argsort(a, kind="mergesort")
    sorted_a = a[order]
    ranks = np.empty(len(a), dtype=float)
    i = 0
    while i < len(a):
        j = i + 1
        while j < len(a) and sorted_a[j] == sorted_a[i]:
            j += 1
        avg_rank = 0.5 * (i + j - 1) + 1.0
        ranks[order[i:j]] = avg_rank
        i = j
    return ranks


def _spearman_r_p(
    x: Sequence[float], y: Sequence[float]
) -> tuple[float | None, float | None, int]:
    """Spearman rank correlation ``(r, two_sided_p, n)`` with NumPy fallback."""
    ax = np.asarray(x, dtype=float)
    ay = np.asarray(y, dtype=float)
    mask = ~(np.isnan(ax) | np.isnan(ay))
    ax, ay = ax[mask], ay[mask]
    n = int(ax.size)
    if n < 4 or np.std(ax) == 0 or np.std(ay) == 0:
        return None, None, n
    if scipy_stats() is not None:
        r, p = scipy_stats().spearmanr(ax, ay)
        r_f = float(r)
        p_f = float(p)
        if np.isnan(r_f):
            return None, None, n
        return r_f, (None if np.isnan(p_f) else p_f), n
    rx = _rank_array(ax)
    ry = _rank_array(ay)
    if np.std(rx) == 0 or np.std(ry) == 0:
        return None, None, n
    r_f = float(np.corrcoef(rx, ry)[0, 1])
    return (None if np.isnan(r_f) else r_f), None, n


def _negligible(row: dict[str, Any]) -> bool:
    carbs = row.get("carbs_g")
    return carbs is not None and float(carbs) < _NEGLIGIBLE_CARBS_G


def _group_occasions(times: Sequence[pd.Timestamp]) -> list[list[int]]:
    """Indices of time-ordered meal rows grouped into sittings: a row joins
    the current sitting while it is within ``_OCCASION_MIN`` of its first row."""
    groups: list[list[int]] = []
    for i, t in enumerate(times):
        if groups and (t - times[groups[-1][0]]).total_seconds() / 60 <= _OCCASION_MIN:
            groups[-1].append(i)
        else:
            groups.append([i])
    return groups


def _occasion(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """One analysable meal for a sitting. A single row is returned as-is; several
    rows become a copy of the first with the names joined and the macros summed
    (a macro is left out when any row lacks it, so a total is never understated)."""
    if len(rows) == 1:
        return rows[0]
    occ = dict(rows[0])
    counts: dict[str, int] = {}
    for r in rows:
        d = str(r.get("description") or "").strip()
        counts[d] = counts.get(d, 0) + 1
    occ["description"] = " + ".join(d if n == 1 else f"{d} ×{n}" for d, n in counts.items())
    for f in MACRO_FIELDS:
        vals = [r.get(f) for r in rows]
        if any(v is None for v in vals):
            occ.pop(f, None)
        else:
            occ[f] = round(float(sum(vals)), 1)
    tags: list[str] = []
    for r in rows:
        tags += [t for t in r.get("tags") or [] if t not in tags]
    occ["tags"] = tags
    occ["servings"] = 1
    occ["items"] = [
        {k: r[k] for k in ("id", "eaten_at", "description", "carbs_g", "kcal", "servings") if k in r}
        for r in rows
    ]
    return occ


def analyse(db_path: str, start: str, end: str) -> dict[str, Any]:
    """Meals in [start, end] with their glucose responses, food summaries and unlogged rises."""
    meals = get_meals(db_path, start, end)
    # Responses reach 4 h past the last meal of ``end``; load the next day too.
    g_end = (datetime.fromisoformat(end) + timedelta(days=1)).strftime("%Y-%m-%d")
    df = glucose.load_flagged(db_path, start, g_end)
    has_glucose = not df.empty
    curve = _clean_curve(df) if has_glucose else pd.Series(dtype=float)
    interval = glucose._sampling_minutes(df) if has_glucose else 15.0
    activities = _activity_windows(db_path, start, end) if meals or has_glucose else []
    workouts = _activity_windows(db_path, start, end, workouts_only=True) if meals and has_glucose else []
    times = [pd.Timestamp(m["eaten_at"]) for m in meals]
    steps = _steps_series(db_path, start, g_end) if meals else pd.Series(dtype=float)

    try:
        checkin_rows = checkins.get_checkins(db_path, start, g_end)
    except Exception:
        checkin_rows = []
    checkin_times = [pd.Timestamp(c["checked_at"]) for c in checkin_rows]

    for i, m in enumerate(meals):
        t0 = times[i]
        n_steps = post_meal_steps(steps, t0)
        if n_steps is not None:
            m["steps_after"] = n_steps
            m["walked_after"] = n_steps >= WALK_STEPS_THRESHOLD
        # Attach nearest check-in within [90, 240] min after eating.
        best_c: tuple[float, dict[str, Any]] | None = None
        for c, ct in zip(checkin_rows, checkin_times):
            mins = (ct - t0).total_seconds() / 60.0
            if _CHECKIN_WINDOW_MIN[0] <= mins <= _CHECKIN_WINDOW_MIN[1]:
                if best_c is None or mins < best_c[0]:
                    best_c = (mins, c)
        if best_c is not None:
            mins, c = best_c
            post_c: dict[str, Any] = {
                "id": c["id"],
                "checked_at": c["checked_at"],
                "minutes_after": int(round(mins)),
                "energy": c["energy"],
            }
            for opt in ("focus", "hunger", "mood"):
                if c.get(opt) is not None:
                    post_c[opt] = c[opt]
            m["post_meal_checkin"] = post_c

    # One response per sitting, measured from its first row. Only rows of
    # OTHER sittings can overlap it.
    occasions: list[dict[str, Any]] = []
    for members in _group_occasions(times):
        rows = [meals[k] for k in members]
        occ = _occasion(rows)
        occasions.append(occ)
        if len(rows) > 1:
            for r in rows:
                r["occasion"] = {"id": rows[0].get("id"), "items": len(rows),
                                 "description": occ["description"]}
        if not has_glucose:
            continue
        t0 = times[members[0]]
        inside = set(members)
        resp = meal_response(curve, t0, interval)
        if resp is None:
            continue
        flags = []
        # Other sittings inside the 2 h rise window. A row with next to no
        # carbs (a tea, a few nuts) cannot move glucose and is ignored. A
        # meal eaten AFTER this one's peak cannot have caused that peak, so
        # the rise stands — measured up to when the later food could arrive.
        near = [(t - t0).total_seconds() / 60 for j, t in enumerate(times)
                if j not in inside and not _negligible(meals[j])]
        before = [g for g in near if -_PEAK_WINDOW_MIN < g <= 0]
        after = [g for g in near if 0 < g < _PEAK_WINDOW_MIN]
        if after and not before and resp["time_to_peak_min"] <= min(after) + _ABSORB_LAG_MIN:
            cut = meal_response(curve, t0, interval, until_min=min(after) + _ABSORB_LAG_MIN)
            if cut is not None and not cut.get("incomplete"):
                resp = cut
                flags.append("cut_short")
            else:
                flags.append("overlap")
        elif before or after:
            flags.append("overlap")
        # A later meal/snack 2–4 h after eating lands in the dip window and
        # lifts (or masks) the dip; the rise is still valid, the dip is not.
        if "dip_mmol" in resp and any(
            j not in inside and _PEAK_WINDOW_MIN <= (t - t0).total_seconds() / 60 <= _DIP_WINDOW[1]
            for j, t in enumerate(times)
        ):
            resp.pop("dip_mmol", None)
            resp.pop("dip_min_after", None)
            flags.append("dip_overlap")
        peak_t = t0 + pd.Timedelta(minutes=resp["time_to_peak_min"])
        if any(a < peak_t and b > t0 for a, b in workouts):
            flags.append("exercise")
        if resp["baseline_mmol"] < _LOW_BASELINE_MMOL or any(
                t0 - pd.Timedelta(minutes=_POST_WORKOUT_MIN) <= b <= t0 for _, b in workouts):
            flags.append("low_baseline")
        if resp.pop("partial", False):
            flags.append("partial")
        if resp.pop("incomplete", False):
            flags.append("incomplete")
        if resp.pop("late_log", False):
            flags.append("late_log")
        resp["flags"] = flags
        occ["response"] = resp
        # Each row of the sitting shows the shared response in the meal log.
        for r in rows:
            if r is not occ:
                r["response"] = dict(resp, flags=list(flags))

    # Context a carb count cannot see: carb source, gap since the last meal,
    # carbs per protein. Rows of a sitting show the sitting's values.
    meal_factors.annotate(occasions)
    merged = merge_food_keys([(o.get("description") or "", o.get("carbs_g")) for o in occasions])
    for occ in occasions:
        occ["food_key"] = merged[food_key(occ.get("description") or "")]
    for occ in occasions:
        ctx = {k: occ[k] for k in ("carb_sources", "hours_since_meal", "carbs_per_protein") if k in occ}
        for it in occ.get("items") or []:
            row = next((m for m in meals if m.get("id") == it.get("id")), None)
            if row is not None and row is not occ:
                row.update(ctx)

    # ``meals`` are the rows as logged (for the log and editing); ``occasions``
    # are the unit of analysis — use them for anything that compares responses.
    return {
        "start": start,
        "end": end,
        "glucose_available": has_glucose,
        "meals": meals,
        "occasions": occasions,
        "foods": food_summary(occasions),
        "unlogged_rises": _answered_rises(
            db_path, unlogged_rises(curve, times, activities, start, end)) if has_glucose else [],
        "sluggishness": sluggishness_analysis(occasions),
        "time_of_day": time_of_day_summary(occasions),
        "factors": meal_factors.factor_summary(occasions, CONFOUNDING_FLAGS),
    }


def sluggishness_analysis(meals: list[dict[str, Any]]) -> dict[str, Any]:
    """Correlate post-meal energy with glucose dips/rises/iAUC/carbs and rank foods."""
    paired: list[dict[str, Any]] = []
    for m in meals:
        r = m.get("response")
        c = m.get("post_meal_checkin")
        if not r or not c or c.get("energy") is None:
            continue
        if set(r.get("flags", [])) & CONFOUNDING_FLAGS:
            continue
        paired.append(m)

    raw_corrs: list[dict[str, Any]] = []
    for metric in _SLUGGISHNESS_METRICS:
        xs: list[float] = []
        ys: list[float] = []
        for m in paired:
            val = m.get(metric) if metric == "carbs_g" else m["response"].get(metric)
            if val is not None:
                xs.append(float(val))
                ys.append(float(m["post_meal_checkin"]["energy"]))
        r_val, p_val, n = _spearman_r_p(xs, ys)
        if r_val is not None:
            raw_corrs.append({
                "metric": metric,
                "r": round(r_val, 3),
                "p": p_val,
                "n": n,
            })

    flags = benjamini_hochberg([c["p"] for c in raw_corrs])
    correlations = [
        {
            "metric": c["metric"],
            "r": c["r"],
            "p": round(c["p"], 4) if isinstance(c["p"], (int, float)) else None,
            "n": c["n"],
            "significant": flag,
        }
        for c, flag in zip(raw_corrs, flags)
    ]

    food_groups: dict[str, list[dict[str, Any]]] = {}
    food_names: dict[str, str] = {}
    for m in meals:
        c = m.get("post_meal_checkin")
        if not c or c.get("energy") is None:
            continue
        key = key_of(m)
        food_groups.setdefault(key, []).append(m)
        food_names.setdefault(key, m["description"].strip())

    foods_by_energy: list[dict[str, Any]] = []
    for key, ms in food_groups.items():
        if len(ms) < 2:
            continue
        energies = [float(m["post_meal_checkin"]["energy"]) for m in ms]
        clean_resps = [
            m["response"]
            for m in ms
            if m.get("response") and not (set(m["response"].get("flags", [])) & CONFOUNDING_FLAGS)
        ]
        dips = [r["dip_mmol"] for r in clean_resps if "dip_mmol" in r]
        rises = [r["rise_mmol"] for r in clean_resps if "rise_mmol" in r]
        entry: dict[str, Any] = {
            "description": food_names[key],
            "servings": len(ms),
            "median_energy": round(float(np.median(energies)), 2),
        }
        if dips:
            entry["median_dip_mmol"] = round(float(np.median(dips)), 1)
        if rises:
            entry["median_rise_mmol"] = round(float(np.median(rises)), 1)
        foods_by_energy.append(entry)

    foods_by_energy.sort(key=lambda f: (f["median_energy"], f["description"]))
    return {
        "available": bool(paired) or bool(foods_by_energy),
        "paired_meals": len(paired),
        "correlations": correlations,
        "foods_by_energy": foods_by_energy,
    }


def food_summary(meals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Median response per meal description, ranked by rise.

    Confounded responses (``CONFOUNDING_FLAGS``: overlap / exercise / late_log) are left out. ``reliable`` only
    from RELIABLE_SERVINGS clean servings. When a food appears in ≥2 time-of-day
    buckets with ≥2 clean servings in at least two buckets, attaches
    ``by_time_of_day`` and ``time_of_day_delta``.
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    by_bucket: dict[str, dict[str, list[dict[str, Any]]]] = {}
    said: dict[str, list[str]] = {}
    for m in meals:
        r = m.get("response")
        if not r or set(r.get("flags", [])) & CONFOUNDING_FLAGS:
            continue
        key = key_of(m)
        groups.setdefault(key, []).append(r)
        said.setdefault(key, []).append(m["description"].strip())
        if m.get("eaten_at"):
            bucket = _time_bucket(m["eaten_at"])
            by_bucket.setdefault(key, {}).setdefault(bucket, []).append(r)
    out = []
    for key, rs in groups.items():
        dips = [r["dip_mmol"] for r in rs if "dip_mmol" in r]
        # Named as it is most often logged; the other wordings ride along.
        wordings = sorted(set(said[key]), key=lambda d: (-said[key].count(d), said[key].index(d)))
        item: dict[str, Any] = {
            "description": wordings[0],
            "food_key": key,
            "keys": sorted({food_key(d) for d in wordings}),
            "servings": len(rs),
            "median_rise_mmol": round(float(np.median([r["rise_mmol"] for r in rs])), 1),
            "median_iauc_mmol_h": round(float(np.median([r["iauc_mmol_h"] for r in rs])), 2),
            "median_dip_mmol": round(float(np.median(dips)), 1) if dips else None,
            "rise_range_mmol": [min(r["rise_mmol"] for r in rs), max(r["rise_mmol"] for r in rs)],
            "reliable": len(rs) >= RELIABLE_SERVINGS,
        }
        buckets = by_bucket.get(key, {})
        qualifying = [b for b in _TIME_BUCKETS if len(buckets.get(b, [])) >= 2]
        if len(buckets) >= 2 and len(qualifying) >= 2:
            tod: dict[str, dict[str, Any]] = {}
            for b in _TIME_BUCKETS:
                b_rs = buckets.get(b)
                if not b_rs:
                    continue
                b_dips = [r["dip_mmol"] for r in b_rs if "dip_mmol" in r]
                tod[b] = {
                    "servings": len(b_rs),
                    "median_rise_mmol": round(float(np.median([r["rise_mmol"] for r in b_rs])), 1),
                    "median_dip_mmol": round(float(np.median(b_dips)), 1) if b_dips else None,
                }
            b1, b2 = qualifying[0], qualifying[-1]
            item["by_time_of_day"] = tod
            item["time_of_day_delta"] = {
                "earlier": b1,
                "later": b2,
                "rise_diff_mmol": round(
                    tod[b2]["median_rise_mmol"] - tod[b1]["median_rise_mmol"], 1
                ),
            }
        # A sitting's rows in another order is not another wording.
        parts = lambda d: sorted(d.split(" + "))  # noqa: E731
        others = [d for d in wordings[1:] if parts(d) != parts(wordings[0])]
        if others:
            item["also_logged_as"] = others
        out.append(item)
    out.sort(key=lambda f: (-f["median_rise_mmol"], f["description"]))
    return out


def time_of_day_summary(meals: list[dict[str, Any]]) -> dict[str, Any]:
    """Per-bucket response summary across all clean meals + evening vs morning delta."""
    buckets: dict[str, list[dict[str, Any]]] = {b: [] for b in _TIME_BUCKETS}
    for m in meals:
        r = m.get("response")
        if not r or set(r.get("flags", [])) & CONFOUNDING_FLAGS:
            continue
        if not m.get("eaten_at"):
            continue
        buckets[_time_bucket(m["eaten_at"])].append(r)

    out: dict[str, Any] = {}
    for b in _TIME_BUCKETS:
        rs = buckets[b]
        if rs:
            dips = [r["dip_mmol"] for r in rs if "dip_mmol" in r]
            out[b] = {
                "servings": len(rs),
                "median_rise_mmol": round(float(np.median([r["rise_mmol"] for r in rs])), 1),
                "median_iauc_mmol_h": round(float(np.median([r["iauc_mmol_h"] for r in rs])), 2),
                "median_dip_mmol": round(float(np.median(dips)), 1) if dips else None,
            }
        else:
            out[b] = {
                "servings": 0,
                "median_rise_mmol": None,
                "median_iauc_mmol_h": None,
                "median_dip_mmol": None,
            }

    b_stat = out["breakfast"]
    d_stat = out["dinner"]
    if b_stat["servings"] >= 2 and d_stat["servings"] >= 2:
        out["evening_vs_morning_rise_mmol"] = round(
            d_stat["median_rise_mmol"] - b_stat["median_rise_mmol"], 1
        )
    else:
        out["evening_vs_morning_rise_mmol"] = None
    return out


def _parse_sleep_start_local(value: Any, *, is_utc: bool = False) -> datetime | None:
    """Parse an ISO timestamp or epoch (s/ms) into a local naive datetime."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        if not np.isfinite(value):
            return None
        secs = float(value) / 1000.0 if abs(value) > 1e11 else float(value)
        if is_utc:
            ts = pd.Timestamp(secs, unit="s", tz="UTC")
            return glucose._to_local_naive(pd.DatetimeIndex([ts]))[0].to_pydatetime()
        return datetime.fromtimestamp(secs, tz=timezone.utc).replace(tzinfo=None)
    s = str(value).strip()
    if not s or s.lower() in ("none", "nan"):
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        ts = pd.Timestamp(dt).tz_convert("UTC")
        return glucose._to_local_naive(pd.DatetimeIndex([ts]))[0].to_pydatetime()
    if is_utc:
        ts = pd.Timestamp(dt, tz="UTC")
        return glucose._to_local_naive(pd.DatetimeIndex([ts]))[0].to_pydatetime()
    return dt


def late_meal_sleep_analysis(db_path: str, start: str, end: str) -> dict[str, Any]:
    """Join day D ``last_meal_hour`` against next-night (D+1) sleep & overnight metrics."""
    meal_days = daily_meal_metrics(db_path, start, end)
    empty_split = {
        "cutoff_hour": _LATE_MEAL_CUTOFF_HOUR,
        "early_n": 0,
        "late_n": 0,
        "early": {},
        "late": {},
    }
    if not meal_days:
        return {
            "available": False,
            "pairs_count": 0,
            "pairs": [],
            "correlations": [],
            "early_vs_late": empty_split,
        }

    day_to_next = {
        d: (datetime.fromisoformat(d) + timedelta(days=1)).strftime("%Y-%m-%d")
        for d in sorted(meal_days)
    }
    next_start = min(day_to_next.values())
    next_end = max(day_to_next.values())

    summaries: dict[str, dict[str, Any]] = {}
    sleep_rows: dict[str, dict[str, Any]] = {}
    overnight_rows: dict[str, dict[str, Any]] = {}

    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        try:
            for r in conn.execute(
                "SELECT date, metric_json FROM daily_summaries WHERE date >= ? AND date <= ?",
                (next_start, next_end),
            ).fetchall():
                try:
                    summaries[r["date"]] = json.loads(r["metric_json"]) if r["metric_json"] else {}
                except (TypeError, ValueError):
                    continue
        except sqlite3.OperationalError:
            pass

        try:
            cols = {
                row[1] for row in conn.execute("PRAGMA table_info(sleep_summary)").fetchall()
            }
            wanted = [
                c for c in (
                    "date", "time", "sleep_start", "sleep_time_seconds",
                    "sleep_score", "deep_sleep_seconds", "avg_overnight_hrv",
                )
                if c in cols
            ]
            if "date" in wanted:
                sql = (
                    f"SELECT {', '.join(wanted)} FROM sleep_summary "
                    "WHERE date >= ? AND date <= ?"
                )
                for r in conn.execute(sql, (next_start, next_end)).fetchall():
                    sleep_rows[r["date"]] = {k: r[k] for k in wanted}
        except sqlite3.OperationalError:
            pass

        try:
            for r in conn.execute(
                "SELECT night_of, metrics_json FROM overnight_cache "
                "WHERE night_of >= ? AND night_of <= ?",
                (next_start, next_end),
            ).fetchall():
                try:
                    overnight_rows[r["night_of"]] = (
                        json.loads(r["metrics_json"]) if r["metrics_json"] else {}
                    )
                except (TypeError, ValueError):
                    continue
        except sqlite3.OperationalError:
            pass
    finally:
        conn.close()

    def _num(v: Any) -> float | None:
        if v is None or isinstance(v, bool):
            return None
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return f if np.isfinite(f) else None

    pairs: list[dict[str, Any]] = []
    for d, next_d in day_to_next.items():
        last_meal_hour = meal_days[d].get("last_meal_hour")
        if last_meal_hour is None:
            continue
        ds = summaries.get(next_d, {})
        ss = sleep_rows.get(next_d, {})
        ov = overnight_rows.get(next_d, {})
        if not ds and not ss and not ov:
            continue

        sleep_score = _num(ds.get("sleepScore", ss.get("sleep_score")))
        deep_sec = _num(ds.get("deepSleepSeconds", ss.get("deep_sleep_seconds")))
        deep_min = round(deep_sec / 60.0, 1) if deep_sec is not None else None
        hrv = _num(ds.get("avgOvernightHrv", ss.get("avg_overnight_hrv")))
        glu_ov = _num(ds.get("glucose_overnight_mmol"))
        hr_dip = _num(ov.get("hr_dip_pct"))
        hr_nadir = _num(ov.get("hr_nadir_pct_of_night"))
        waso = _num(ov.get("waso_minutes"))

        outcomes = {
            "sleepScore": sleep_score,
            "deepSleepMinutes": deep_min,
            "avgOvernightHrv": hrv,
            "glucose_overnight_mmol": glu_ov,
            "hr_dip_pct": hr_dip,
            "hr_nadir_pct_of_night": hr_nadir,
            "waso_minutes": waso,
        }
        if all(v is None for v in outcomes.values()):
            continue

        sleep_start_dt = (
            _parse_sleep_start_local(ss.get("sleep_start"))
            or _parse_sleep_start_local(ds.get("sleepStartTimestampLocal"), is_utc=False)
            or _parse_sleep_start_local(ds.get("sleepStartTimestampGMT"), is_utc=True)
            or _parse_sleep_start_local(ov.get("span_start"))
        )
        if sleep_start_dt is None and ss.get("time") and ss.get("sleep_time_seconds"):
            wake_dt = _parse_sleep_start_local(ss.get("time"))
            secs = _num(ss.get("sleep_time_seconds"))
            if wake_dt is not None and secs:
                sleep_start_dt = wake_dt - timedelta(seconds=secs)

        pair: dict[str, Any] = {
            "date": d,
            "night_of": next_d,
            "last_meal_hour": last_meal_hour,
        }
        if sleep_start_dt is not None:
            last_meal_dt = datetime.fromisoformat(d) + timedelta(hours=last_meal_hour)
            gap_h = (sleep_start_dt - last_meal_dt).total_seconds() / 3600.0
            if -2.0 <= gap_h <= 18.0:
                pair["meal_to_sleep_hours"] = round(gap_h, 2)

        for k, v in outcomes.items():
            if v is not None:
                pair[k] = round(v, 2)
        pairs.append(pair)

    if not pairs:
        return {
            "available": False,
            "pairs_count": 0,
            "pairs": [],
            "correlations": [],
            "early_vs_late": empty_split,
        }

    driver_s = pd.Series([p["last_meal_hour"] for p in pairs], dtype=float)
    corrs = []
    for metric in _LATE_MEAL_CORR_METRICS:
        target_s = pd.Series(
            [p[metric] if p.get(metric) is not None else np.nan for p in pairs],
            dtype=float,
        )
        corrs.append(
            correlate_pair(driver_s, target_s, driver="last_meal_hour", metric=metric)
        )
    finalize_correlations(corrs)

    early_pairs = [p for p in pairs if p["last_meal_hour"] < _LATE_MEAL_CUTOFF_HOUR]
    late_pairs = [p for p in pairs if p["last_meal_hour"] >= _LATE_MEAL_CUTOFF_HOUR]

    def _arm_medians(rows: list[dict[str, Any]]) -> dict[str, float]:
        meds: dict[str, float] = {}
        for k in _LATE_MEAL_SPLIT_METRICS:
            vals = [r[k] for r in rows if r.get(k) is not None]
            if vals:
                meds[k] = round(float(np.median(vals)), 2)
        return meds

    split = {
        "cutoff_hour": _LATE_MEAL_CUTOFF_HOUR,
        "early_n": len(early_pairs),
        "late_n": len(late_pairs),
        "early": _arm_medians(early_pairs),
        "late": _arm_medians(late_pairs),
    }
    return {
        "available": True,
        "pairs_count": len(pairs),
        "pairs": pairs,
        "correlations": corrs,
        "early_vs_late": split,
    }


def _answered_rises(db_path: str, rises: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Join the unlogged rises to what the user already said about them in
    "How was my day?". A rise explained by something other than food or drink
    is dropped (asking "did you eat?" again was the complaint); one answered
    "ate something" stays, marked ``said`` so the page can offer to log it."""
    if not rises:
        return rises
    from garmin_insights.insights import day_tags

    answers = [r for r in day_tags._rows(db_path, rises[0]["start"][:10], rises[-1]["peak_at"][:10])
               if r["kind"] == "glucose_rise"]
    if not answers:
        return rises
    out = []
    for u in rises:
        lo = pd.Timestamp(u["start"]) - pd.Timedelta(minutes=30)
        hi = pd.Timestamp(u["peak_at"]) + pd.Timedelta(minutes=15)
        hit = next((a for a in answers
                    if lo <= pd.Timestamp(f"{a['date']}T{a['moment_time']}") <= hi), None)
        if hit is None:
            out.append(u)
            continue
        if hit["tag"] in day_tags.INGESTED_TAGS:
            said = " — ".join(x for x in (hit.get("choice"), hit.get("note")) if x)
            out.append(u | {"said": said})
        elif hit["tag"] == day_tags.UNKNOWN:
            out.append(u)
    return out


def unlogged_rises(curve: pd.Series, meal_times: list[pd.Timestamp],
                   activities: list[tuple[pd.Timestamp, pd.Timestamp]],
                   start: str, end: str) -> list[dict[str, Any]]:
    """Daytime rises ≥2 mmol/L within an hour with no meal or activity nearby."""
    if curve.empty:
        return []
    c = curve[(curve.index >= pd.Timestamp(start)) &
              (curve.index < pd.Timestamp(end) + pd.Timedelta(days=1))]
    # 5-minute means keep the forward scan cheap on 1-minute Juggluco data.
    c = c.resample("5min").mean().dropna()
    out: list[dict[str, Any]] = []
    last_flag: pd.Timestamp | None = None
    idx = c.index
    vals = c.to_numpy()
    ends = idx.searchsorted(idx + pd.Timedelta(minutes=_UNLOGGED_WITHIN_MIN), side="right")
    for i in range(len(c)):
        t = idx[i]
        if not (_UNLOGGED_HOURS[0] <= t.hour < _UNLOGGED_HOURS[1]):
            continue
        if last_flag is not None and t - last_flag < pd.Timedelta(hours=3):
            continue
        ahead = vals[i + 1:ends[i]]
        if ahead.size == 0 or ahead.max() - vals[i] < _UNLOGGED_RISE_MMOL:
            continue
        if any(abs((t - mt).total_seconds()) / 60 <= _UNLOGGED_MEAL_GAP_MIN for mt in meal_times):
            continue
        k = int(np.argmax(ahead))
        peak_t = idx[i + 1 + k]
        # A meal logged while this was climbing (or a few minutes after the
        # peak — people log once they have eaten) is the cause, not a miss.
        if any(t <= mt <= peak_t + pd.Timedelta(minutes=_UNLOGGED_LATE_LOG_MIN) for mt in meal_times):
            continue
        ahead = pd.Series(ahead)
        if any(a <= peak_t and b >= t - pd.Timedelta(minutes=30) for a, b in activities):
            continue  # hard training raises glucose too
        out.append({
            "start": t.strftime("%Y-%m-%dT%H:%M"),
            "peak_at": peak_t.strftime("%Y-%m-%dT%H:%M"),
            "rise_mmol": round(float(ahead.max() - vals[i]), 1),
        })
        last_flag = t
    return out
