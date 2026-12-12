"""Meal log: storage, glucose-response maths, flags, food summary,
unlogged rises, Open Food Facts parsing, photo estimate, API + agent tool."""

from __future__ import annotations

import json
import math
import sqlite3
import types
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from garmin_insights.insights import checkins, glucose, meals, overnight


@pytest.fixture(autouse=True)
def _utc_zone(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    overnight._system_zone.cache_clear()
    yield
    overnight._system_zone.cache_clear()


def _seed_curve(db: str, start: datetime, days: int, meal_hours=(), amp=3.0, dip=0.0, step=5):
    """Flat 5.0 with a spike (peak at +45 min) and optional dip at +150 min after each meal."""
    rows = []
    n = days * 24 * 60 // step
    for i in range(n):
        t = start + timedelta(minutes=i * step)
        v = 5.0
        for mh in meal_hours:
            for d in range(days):
                m0 = start + timedelta(days=d, hours=mh)
                x = (t - m0).total_seconds() / 60
                if 0 <= x <= 120:
                    v += amp * math.exp(-((x - 45) ** 2) / (2 * 20 ** 2))
                if 120 < x <= 210 and dip:
                    v -= dip * math.exp(-((x - 160) ** 2) / (2 * 20 ** 2))
        rows.append({"time": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "source": "nightscout",
                     "mg_dl": round(v * glucose.MGDL_PER_MMOL, 1), "sensor_id": "A"})
    glucose.upsert_readings(db, rows)


def _meal(db, when: datetime, desc="Porridge", **kw):
    return meals.save_meal(db, {"eaten_at": when.strftime("%Y-%m-%dT%H:%M"), "description": desc, **kw})


START = datetime(2026, 11, 1, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------
def test_save_get_update_delete(tmp_path):
    db = str(tmp_path / "m.db")
    mid = _meal(db, datetime(2026, 11, 3, 8, 0), carbs_g="45", tags=["Wholegrain", "fruit"])
    got = meals.get_meal(db, mid)
    assert got["carbs_g"] == 45.0 and got["date"] == "2026-11-03"
    assert got["tags"] == ["wholegrain", "fruit"]
    meals.save_meal(db, {"eaten_at": "2026-11-03T08:30", "description": "Porridge + honey"}, mid)
    assert meals.get_meal(db, mid)["description"] == "Porridge + honey"
    assert "carbs_g" not in meals.get_meal(db, mid)
    assert meals.delete_meal(db, mid) is True
    assert meals.get_meal(db, mid) is None


def test_save_validates(tmp_path):
    db = str(tmp_path / "m.db")
    with pytest.raises(ValueError):
        meals.save_meal(db, {"eaten_at": "yesterday", "description": "x"})
    with pytest.raises(ValueError):
        meals.save_meal(db, {"eaten_at": "2026-11-03T08:00", "description": "  "})
    with pytest.raises(KeyError):
        meals.save_meal(db, {"eaten_at": "2026-11-03T08:00", "description": "x"}, 999)


def test_staples_rank_by_count_with_latest_macros(tmp_path, monkeypatch):
    db = str(tmp_path / "m.db")
    today = datetime.now().replace(hour=8, minute=0, second=0, microsecond=0)
    _meal(db, today - timedelta(days=3), "Porridge", carbs_g=40)
    _meal(db, today - timedelta(days=2), "porridge", carbs_g=50)
    _meal(db, today - timedelta(days=1), "Toast", carbs_g=30)
    staples = meals.recent_staples(db)
    assert staples[0]["n"] == 2 and staples[0]["carbs_g"] == 50
    assert staples[1]["description"] == "Toast"


def test_daily_meal_metrics(tmp_path):
    db = str(tmp_path / "m.db")
    _meal(db, datetime(2026, 11, 3, 8, 0), carbs_g=40)
    _meal(db, datetime(2026, 11, 3, 20, 30), "Pasta", carbs_g=80)
    d = meals.daily_meal_metrics(db, "2026-11-03", "2026-11-03")["2026-11-03"]
    assert d == {"meals_logged": 2, "meal_carbs_g": 120.0, "first_meal_hour": 8.0, "last_meal_hour": 20.5}


def test_daily_carbs_omitted_when_a_meal_has_no_carbs(tmp_path):
    db = str(tmp_path / "m.db")
    _meal(db, datetime(2026, 11, 3, 8, 0), carbs_g=40)
    _meal(db, datetime(2026, 11, 3, 13, 0), "Sandwich")  # no carbs entered
    d = meals.daily_meal_metrics(db, "2026-11-03", "2026-11-03")["2026-11-03"]
    assert "meal_carbs_g" not in d
    assert d["meals_logged"] == 2 and d["meals_missing_carbs"] == 1


# ---------------------------------------------------------------------------
# Response maths
# ---------------------------------------------------------------------------
def test_response_rise_peak_iauc_and_dip(tmp_path):
    db = str(tmp_path / "m.db")
    _seed_curve(db, START, days=3, meal_hours=(12,), amp=3.0, dip=1.0)
    _meal(db, datetime(2026, 11, 2, 12, 0), "Pasta")
    out = meals.analyse(db, "2026-11-02", "2026-11-02")
    r = out["meals"][0]["response"]
    assert r["baseline_mmol"] == 5.0
    assert r["rise_mmol"] == pytest.approx(3.0, abs=0.1)
    assert r["time_to_peak_min"] == 45
    # Gaussian area: 3 * 20 * sqrt(2π) mmol·min ≈ 150 → 2.5 mmol/L·h
    assert r["iauc_mmol_h"] == pytest.approx(2.5, abs=0.15)
    assert r["dip_mmol"] == pytest.approx(1.0, abs=0.15)
    assert r["flags"] == []


def test_no_dip_reported_as_zero(tmp_path):
    db = str(tmp_path / "m.db")
    _seed_curve(db, START, days=3, meal_hours=(12,), amp=2.0)
    _meal(db, datetime(2026, 11, 2, 12, 0))
    r = meals.analyse(db, "2026-11-02", "2026-11-02")["meals"][0]["response"]
    assert r["dip_mmol"] == 0.0


def test_overlap_and_exercise_flags_excluded_from_foods(tmp_path):
    db = str(tmp_path / "m.db")
    _seed_curve(db, START, days=3, meal_hours=(12,))
    _meal(db, datetime(2026, 11, 2, 12, 0), "Pasta")
    _meal(db, datetime(2026, 11, 2, 13, 0), "Cake")
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE activity_summary (activity_id INTEGER PRIMARY KEY, time TEXT, elapsed_duration REAL)")
    conn.execute("INSERT INTO activity_summary VALUES (1, '2026-11-02T12:30:00', 1800)")
    conn.commit(); conn.close()
    out = meals.analyse(db, "2026-11-02", "2026-11-02")
    flags = {m["description"]: m["response"]["flags"] for m in out["meals"]}
    # The cake came after the pasta's peak, so it cannot have caused it: the
    # pasta is spoiled by the workout alone, the cake by the pasta before it.
    assert "exercise" in flags["Pasta"] and "overlap" not in flags["Pasta"]
    assert "overlap" in flags["Cake"]
    assert out["foods"] == []


def test_no_response_without_coverage(tmp_path):
    db = str(tmp_path / "m.db")
    _seed_curve(db, START, days=1)
    _meal(db, datetime(2026, 11, 5, 12, 0))
    out = meals.analyse(db, "2026-11-05", "2026-11-05")
    assert "response" not in out["meals"][0]


def test_food_summary_reliable_after_three(tmp_path):
    db = str(tmp_path / "m.db")
    _seed_curve(db, START, days=5, meal_hours=(8,), amp=2.0)
    for d in (1, 2, 3):
        _meal(db, datetime(2026, 11, 1 + d, 8, 0), "Porridge")
    _meal(db, datetime(2026, 11, 5, 8, 0), "Toast")
    foods = {f["description"]: f for f in meals.analyse(db, "2026-11-01", "2026-11-05")["foods"]}
    assert foods["Porridge"]["servings"] == 3 and foods["Porridge"]["reliable"] is True
    assert foods["Toast"]["reliable"] is False
    assert foods["Porridge"]["median_rise_mmol"] == pytest.approx(2.0, abs=0.1)


def test_unlogged_rise_detected_only_without_meal(tmp_path):
    db = str(tmp_path / "m.db")
    _seed_curve(db, START, days=3, meal_hours=(12, 16), amp=3.0)
    _meal(db, datetime(2026, 11, 2, 12, 0))
    rises = meals.analyse(db, "2026-11-02", "2026-11-02")["unlogged_rises"]
    assert len(rises) == 1
    assert rises[0]["start"].startswith("2026-11-02T1")
    assert "T16" in rises[0]["start"] or "T15" in rises[0]["start"] or rises[0]["peak_at"].startswith("2026-11-02T16")


# ---------------------------------------------------------------------------
# Open Food Facts + photo estimate
# ---------------------------------------------------------------------------
class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


def test_lookup_barcode_parses_off(monkeypatch):
    body = {"status": 1, "product": {
        "product_name": "Oat Bar", "brands": "Acme, Other", "serving_quantity": "35",
        "nutriments": {"carbohydrates_100g": 60, "sugars_100g": 20, "proteins_100g": 8,
                       "fat_100g": 15, "fiber_100g": 6, "energy-kcal_100g": 420}}}
    monkeypatch.setattr(meals.requests, "get", lambda *a, **k: _Resp(200, body))
    p = meals.lookup_barcode("5000 1234 5678 9")
    assert p["name"] == "Acme Oat Bar" and p["serving_g"] == 35
    assert p["per_100g"]["carbs_g"] == 60 and p["per_100g"]["kcal"] == 420


def test_lookup_barcode_null_brand_and_kj_only_energy(monkeypatch):
    # Sparse OFF entries send null fields, and many EU ones give energy in kJ only.
    body = {"status": 1, "product": {
        "product_name": "Oat Bar", "brands": None,
        "nutriments": {"carbohydrates_100g": 60, "energy_100g": 1757}}}
    monkeypatch.setattr(meals.requests, "get", lambda *a, **k: _Resp(200, body))
    p = meals.lookup_barcode("50001234")
    assert p["name"] == "Oat Bar"
    assert p["per_100g"]["kcal"] == 419.9


def test_lookup_barcode_not_found_and_invalid(monkeypatch):
    monkeypatch.setattr(meals.requests, "get", lambda *a, **k: _Resp(200, {"status": 0}))
    assert meals.lookup_barcode("12345678") is None
    with pytest.raises(ValueError):
        meals.lookup_barcode("12")


class _FakeClient:
    def __init__(self, est):
        self.est, self.calls = est, []
        self.messages = self

    def create(self, **kw):
        self.calls.append(kw)
        return types.SimpleNamespace(content=[types.SimpleNamespace(type="tool_use", input=self.est)])


def test_estimate_from_photo_forces_tool_and_cleans(tmp_path):
    client = _FakeClient({"description": "Porridge", "carbs_g": 52.345, "protein_g": 10,
                          "fat_g": 7, "kcal": 320, "confidence": "medium", "tags": ["Wholegrain"]})
    est = meals.estimate_from_photo(client, "m", "aGVsbG8=", "image/jpeg", "with honey")
    assert est["carbs_g"] == 52.3 and est["tags"] == ["wholegrain"]
    call = client.calls[0]
    assert call["tool_choice"] == {"type": "tool", "name": "record_meal_estimate"}
    assert call["messages"][0]["content"][0]["type"] == "image"
    assert "with honey" in call["messages"][0]["content"][1]["text"]


def test_servings_keeps_three_helpings_as_one_entry(tmp_path):
    db = str(tmp_path / "m.db")
    mid = meals.save_meal(db, {"eaten_at": "2026-11-30T19:31", "description": "Street taco",
                               "carbs_g": 34.5, "servings": 3})
    assert meals.get_meal(db, mid)["servings"] == 3.0
    # Defaults to one, and nonsense is ignored rather than stored.
    plain = meals.save_meal(db, {"eaten_at": "2026-11-30T08:00", "description": "Toast"})
    assert meals.get_meal(db, plain)["servings"] == 1.0
    for bad in ("x", 0, -2, 999, None):
        mid2 = meals.save_meal(db, {"eaten_at": "2026-11-30T09:00", "description": "X", "servings": bad})
        assert meals.get_meal(db, mid2)["servings"] == 1.0


def test_servings_column_is_added_to_an_existing_table(tmp_path):
    """The meals table shipped without it; opening an old DB must migrate."""
    db = str(tmp_path / "old.db")
    con = sqlite3.connect(db)
    con.executescript("""
        CREATE TABLE meals (
            id INTEGER PRIMARY KEY AUTOINCREMENT, eaten_at TEXT NOT NULL, date TEXT NOT NULL,
            description TEXT NOT NULL, carbs_g REAL, sugar_g REAL, protein_g REAL, fat_g REAL,
            fibre_g REAL, kcal REAL, tags TEXT, source TEXT NOT NULL DEFAULT 'manual',
            estimate_json TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        INSERT INTO meals (eaten_at, date, description) VALUES ('2026-11-01T08:00','2026-11-01','Old');
    """)
    con.commit(); con.close()
    rows = meals.get_meals(db, "2026-11-01", "2026-11-01")
    assert rows[0]["description"] == "Old" and rows[0]["servings"] == 1.0


def test_display_name_takes_the_first_clause():
    d = meals.display_name
    assert d("Cappuccino with whole milk") == "Cappuccino with whole milk"   # already short
    assert d("One small street-style taco with meat, salsa, and a corn tortilla") == \
        "One small street-style taco with meat"
    assert d("Yogurt bowl with granola, chia seeds, raspberries, and blueberries") == \
        "Yogurt bowl with granola"
    # No usable clause break: truncate on a word boundary with an ellipsis.
    long_one = d("Small flat white coffee in a take-away paper cup with lid removed")
    assert long_one.endswith("\u2026") and len(long_one) <= 39


def test_recent_staples_dedupes_helpings_logged_in_the_same_minute(tmp_path):
    db = str(tmp_path / "m.db")
    day = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    for _ in range(3):   # three tacos, one timestamp
        meals.save_meal(db, {"eaten_at": f"{day}T19:31", "description": "Street taco", "carbs_g": 20})
    meals.save_meal(db, {"eaten_at": f"{day}T20:00", "description": "Apple"})
    rows = meals.recent_staples(db)
    assert [r["description"] for r in rows] == ["Street taco", "Apple"]
    assert rows[0]["n"] == 3 and rows[0]["short"] == "Street taco"


def test_estimate_shortens_a_sentence_name_and_keeps_the_detail(tmp_path):
    sentence = ("One small street-style taco with meat, salsa, and a corn tortilla, "
                "served with a lime wedge")
    client = _FakeClient({"description": sentence, "carbs_g": 20, "protein_g": 9,
                          "fat_g": 7, "kcal": 180, "confidence": "medium"})
    est = meals.estimate_from_text(client, "m", "a taco")
    assert est["description"] == "One small street-style taco with meat"
    assert est["detail"] == sentence


def test_estimate_from_text_needs_no_image(tmp_path):
    client = _FakeClient({"description": "Toast and eggs", "carbs_g": 30.44, "protein_g": 18,
                          "fat_g": 12, "kcal": 340, "confidence": "medium", "tags": ["Protein"]})
    est = meals.estimate_from_text(client, "m", "  2 slices wholemeal toast, 2 eggs  ")
    assert est["carbs_g"] == 30.4 and est["tags"] == ["protein"]
    call = client.calls[0]
    assert call["tool_choice"] == {"type": "tool", "name": "record_meal_estimate"}
    # Text-only content: no image block, and the user's words are in the prompt.
    text = call["messages"][0]["content"]
    assert isinstance(text, str) and "2 slices wholemeal toast, 2 eggs" in text


def test_estimate_from_text_rejects_an_empty_description():
    with pytest.raises(ValueError):
        meals.estimate_from_text(_FakeClient({}), "m", "   ")


def test_suggest_meals_matches_words_and_medians_the_macros(tmp_path):
    db = str(tmp_path / "m.db")
    for day, carbs in (("2026-11-01", 50), ("2026-11-05", 60), ("2026-11-09", 52)):
        meals.save_meal(db, {"eaten_at": f"{day}T08:00", "description": "Porridge with banana",
                             "carbs_g": carbs, "kcal": 400})
    meals.save_meal(db, {"eaten_at": "2026-11-10T13:00", "description": "Chicken salad", "carbs_g": 12})
    meals.save_meal(db, {"eaten_at": "2026-11-11T13:00", "description": "Banana bread"})

    out = meals.suggest_meals(db, "porr ban")        # prefixes of separate words
    assert [m["description"] for m in out] == ["Porridge with banana"]
    assert out[0]["n"] == 3 and out[0]["carbs_g"] == 52 and out[0]["has_macros"] is True

    # Filler words and order are ignored, and a non-matching word excludes a meal.
    assert meals.suggest_meals(db, "banana with porridge")[0]["n"] == 3
    assert meals.suggest_meals(db, "porridge kippers") == []
    assert meals.suggest_meals(db, "") == []

    # Meals with macros rank above one without.
    banana = meals.suggest_meals(db, "banana")
    assert [m["has_macros"] for m in banana] == [True, False]


def test_estimate_rejects_bad_input():
    with pytest.raises(ValueError):
        meals.estimate_from_photo(_FakeClient({}), "m", "aGVsbG8=", "image/tiff")
    with pytest.raises(ValueError):
        meals.estimate_from_photo(_FakeClient({}), "m", "not base64!!", "image/jpeg")


# ---------------------------------------------------------------------------
# API + agent tool + cache
# ---------------------------------------------------------------------------
def test_api_meal_crud_and_summary_merge(api_client):
    day = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d")
    r = api_client.post("/api/meals", json={"user": "default", "eaten_at": f"{day}T19:45",
                                            "description": "Curry", "carbs_g": 90})
    assert r.status_code == 200, r.text
    mid = r.json()["id"]
    listing = api_client.get(f"/api/meals?user=default&start={day}&end={day}").json()
    assert listing["meals"][0]["description"] == "Curry"
    assert listing["staples"][0]["description"] == "Curry"
    dash = api_client.get(f"/api/dashboard?user=default&start={day}&end={day}").json()
    s = next(x for x in dash["summaries"] if x["date"] == day)
    assert s["last_meal_hour"] == 19.75 and s["meal_carbs_g"] == 90

    r = api_client.post("/api/meals", json={"user": "default", "id": mid, "eaten_at": f"{day}T20:00",
                                            "description": "Curry"})
    assert r.json()["meal"]["eaten_at"].endswith("20:00")
    assert api_client.delete(f"/api/meals/{mid}?user=default").json()["deleted"] is True
    assert api_client.delete(f"/api/meals/{mid}?user=default").status_code == 404


def test_api_suggest_and_text_estimate(api_client, monkeypatch):
    from garmin_insights.web import app as app_module

    day = (datetime.now() - timedelta(days=3)).strftime("%Y-%m-%d")
    api_client.post("/api/meals", json={"user": "default", "eaten_at": f"{day}T08:00",
                                        "description": "Skyr and granola", "carbs_g": 44, "kcal": 410})
    r = api_client.get("/api/meals/suggest?user=default&q=skyr")
    assert r.status_code == 200, r.text
    rows = r.json()["suggestions"]
    assert rows[0]["description"] == "Skyr and granola" and rows[0]["carbs_g"] == 44
    assert api_client.get("/api/meals/suggest?user=default&q=").json()["suggestions"] == []

    bundle = app_module._users.get("default")
    bundle.agent._client = _FakeClient({"description": "Toast and eggs", "carbs_g": 30,
                                        "protein_g": 18, "fat_g": 12, "kcal": 340,
                                        "confidence": "medium"})
    bundle.agent._settings.claude_model = "test-model"
    bundle.agent._settings.gemini_api_key = ""
    r = api_client.post("/api/meals/estimate-text",
                        json={"user": "default", "description": "2 slices toast, 2 eggs"})
    assert r.status_code == 200, r.text
    assert r.json()["estimate"]["kcal"] == 340
    assert "2 slices toast, 2 eggs" in bundle.agent._client.calls[0]["messages"][0]["content"]
    # A blank description never reaches the model.
    assert api_client.post("/api/meals/estimate-text",
                           json={"user": "default", "description": "  "}).status_code == 400


def test_api_meal_validation(api_client):
    assert api_client.post("/api/meals", json={"user": "default", "eaten_at": "nope",
                                               "description": "x"}).status_code == 400
    assert api_client.post("/api/meals", json={"user": "default", "id": 12345, "eaten_at": "2026-11-01T08:00",
                                               "description": "x"}).status_code == 404


def test_api_estimate_uses_agent_client(api_client, monkeypatch):
    from garmin_insights.web import app as app_module

    bundle = app_module._users.get("default")
    bundle.agent._client = _FakeClient({"description": "Toast", "carbs_g": 30, "protein_g": 5,
                                        "fat_g": 3, "kcal": 170, "confidence": "high"})
    bundle.agent._settings.claude_model = "test-model"
    r = api_client.post("/api/meals/estimate", json={"user": "default", "image_b64": "aGVsbG8="})
    assert r.status_code == 200, r.text
    assert r.json()["estimate"]["description"] == "Toast"
    assert bundle.agent._client.calls[0]["model"] == "test-model"

    # Multi-photo payload sends every image block in one request and enforces MAX_PHOTOS.
    r2 = api_client.post("/api/meals/estimate", json={
        "user": "default",
        "images": [
            {"image_b64": "aGVsbG8=", "media_type": "image/jpeg"},
            {"image_b64": "d29ybGQ=", "media_type": "image/png"},
        ],
        "note": "plate + packet",
    })
    assert r2.status_code == 200, r2.text
    content = bundle.agent._client.calls[1]["messages"][0]["content"]
    img_blocks = [b for b in content if b["type"] == "image"]
    assert len(img_blocks) == 2
    assert img_blocks[1]["source"]["media_type"] == "image/png"
    assert "Multiple photos" in content[-1]["text"]

    # Validation: empty and > MAX_PHOTOS rejected cleanly.
    assert api_client.post("/api/meals/estimate", json={"user": "default"}).status_code == 400
    too_many = [{"image_b64": "aGVsbG8="} for _ in range(meals.MAX_PHOTOS + 1)]
    assert api_client.post("/api/meals/estimate", json={"user": "default", "images": too_many}).status_code == 400


def test_api_estimate_prefers_gemini_when_configured(api_client, monkeypatch):
    from garmin_insights.web import app as app_module

    captured = {}

    class _FakeResp:
        ok = True
        status_code = 200
        text = ""

        def json(self):
            return {
                "candidates": [{
                    "content": {
                        "parts": [{
                            "text": json.dumps({
                                "description": "Skyr bowl with berries and granola",
                                "items": [{"name": "skyr", "grams": 150}],
                                "carbs_g": 42, "sugar_g": 18, "protein_g": 20,
                                "fat_g": 8, "fibre_g": 6, "kcal": 325,
                                "tags": ["Dairy", "Fruit"], "confidence": "medium",
                                "notes": "estimated granola portion",
                            })
                        }]
                    }
                }]
            }

    def _fake_post(url, headers=None, json=None, timeout=None):
        captured["url"] = url
        captured["headers"] = headers
        captured["json"] = json
        return _FakeResp()

    monkeypatch.setattr(meals.requests, "post", _fake_post)
    bundle = app_module._users.get("default")
    monkeypatch.setattr(bundle.agent._settings, "gemini_api_key", "test-gem-key", raising=False)
    monkeypatch.setattr(bundle.agent._settings, "gemini_model", "gemini-2.5-flash", raising=False)

    r = api_client.post("/api/meals/estimate", json={
        "user": "default",
        "images": [
            {"image_b64": "aGVsbG8=", "media_type": "image/jpeg"},
            {"image_b64": "d29ybGQ=", "media_type": "image/png"},
        ],
        "note": "with coffee",
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["provider"] == "gemini"
    assert body["estimate"]["description"] == "Skyr bowl with berries and granola"
    assert body["estimate"]["tags"] == ["dairy", "fruit"]
    assert captured["headers"]["x-goog-api-key"] == "test-gem-key"
    assert "gemini-2.5-flash:generateContent" in captured["url"]
    parts = captured["json"]["contents"][0]["parts"]
    assert sum(1 for p in parts if "inline_data" in p) == 2


def test_agent_tool_get_meal_responses(sample_settings):
    from garmin_insights.db.memory import MemoryStore
    from garmin_insights.db.sqlite_repo import SqliteRepo
    from garmin_insights.tools.query_tools import QueryToolHandler, get_all_tools_anthropic

    db = sample_settings.sqlite_db_path
    handler = QueryToolHandler(SqliteRepo(sample_settings), MemoryStore(sample_settings), None)
    assert "get_meal_responses" in [t["name"] for t in get_all_tools_anthropic(handler)]
    assert "No meals" in handler.get_meal_responses()
    day0 = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=4)
    _seed_curve(db, day0, days=3, meal_hours=(12,))
    _meal(db, (day0 + timedelta(days=2, hours=12)).replace(tzinfo=None), "Pasta")
    out = json.loads(handler.get_meal_responses())
    assert out["meals"][0]["response"]["rise_mmol"] == pytest.approx(3.0, abs=0.1)
    assert "id" not in out["meals"][0]


# ---------------------------------------------------------------------------
# Phase 3: T-2 late_log, P3-2 sluggishness, P3-4 time of day, P3-5 late meals
# ---------------------------------------------------------------------------
def _seed_events_curve(db: str, start: datetime, days: int, events: list[dict], step: int = 5):
    """Flat 5.0 curve with custom per-meal Gaussian peaks (time_to_peak, amp) and dips."""
    rows = []
    n = days * 24 * 60 // step
    for i in range(n):
        t = start + timedelta(minutes=i * step)
        v = 5.0
        for ev in events:
            m0 = ev["at"]
            x = (t - m0).total_seconds() / 60
            peak_at = ev.get("peak_at", 45)
            amp = ev.get("amp", 2.0)
            dip = ev.get("dip", 0.0)
            if -5 <= x <= 120:
                v += amp * math.exp(-((x - peak_at) ** 2) / (2 * 18 ** 2))
            if 120 < x <= 210 and dip:
                v -= dip * math.exp(-((x - 160) ** 2) / (2 * 20 ** 2))
        rows.append({
            "time": t.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": "nightscout",
            "mg_dl": round(v * glucose.MGDL_PER_MMOL, 1),
            "sensor_id": "A",
        })
    glucose.upsert_readings(db, rows)


def test_late_log_flag_when_peak_within_10_min(tmp_path):
    db = str(tmp_path / "late.db")
    # Meal actually started at 11:20 (peak at 12:05), logged late at 12:00 -> peak at +5 min
    meal_time = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)
    events = [
        {"at": meal_time, "peak_at": 5, "amp": 2.5},
        {"at": datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc), "peak_at": 45, "amp": 2.5},
    ]
    _seed_events_curve(db, START, days=4, events=events)
    _meal(db, datetime(2026, 11, 2, 12, 0), "Late logged pasta")
    _meal(db, datetime(2026, 11, 3, 12, 0), "On time pasta")

    out = meals.analyse(db, "2026-11-02", "2026-11-03")
    by_desc = {m["description"]: m["response"] for m in out["meals"]}
    assert by_desc["Late logged pasta"]["time_to_peak_min"] <= 10
    assert "late_log" in by_desc["Late logged pasta"]["flags"]
    assert "late_log" not in by_desc["On time pasta"]["flags"]
    # late_log understates the rise, so it is kept out of the food ranking
    food_names = {f["description"] for f in out["foods"]}
    assert "Late logged pasta" not in food_names
    assert "On time pasta" in food_names


def test_late_logged_servings_do_not_count_towards_reliable(tmp_path):
    db = str(tmp_path / "late_reliable.db")
    days = [datetime(2026, 11, d, 12, 0, tzinfo=timezone.utc) for d in (2, 3, 4)]
    # Two on-time servings, one logged after the rise had started.
    events = [{"at": days[0], "peak_at": 45, "amp": 2.5},
              {"at": days[1], "peak_at": 45, "amp": 2.5},
              {"at": days[2], "peak_at": 5, "amp": 2.5}]
    _seed_events_curve(db, START, days=5, events=events)
    for d in days:
        _meal(db, d.replace(tzinfo=None), "Pasta")
    food = next(f for f in meals.analyse(db, "2026-11-02", "2026-11-04")["foods"]
                if f["description"] == "Pasta")
    assert food["servings"] == 2 and food["reliable"] is False


def test_snack_in_dip_window_drops_the_dip_but_keeps_the_rise(tmp_path):
    db = str(tmp_path / "dip_overlap.db")
    lunch = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)
    _seed_events_curve(db, START, days=4, events=[{"at": lunch, "amp": 2.5, "dip": 1.0}])
    _meal(db, lunch.replace(tzinfo=None), "Lunch")
    _meal(db, (lunch + timedelta(minutes=150)).replace(tzinfo=None), "Biscuit")
    out = meals.analyse(db, "2026-11-02", "2026-11-02")
    resp = next(m["response"] for m in out["meals"] if m["description"] == "Lunch")
    assert "dip_mmol" not in resp and "dip_overlap" in resp["flags"]
    assert resp["rise_mmol"] >= 2.0
    assert "overlap" not in resp["flags"]  # snack is outside the 2 h rise window


def test_meal_in_csv_only_stretch_gets_a_response_when_live_data_exists(tmp_path):
    """Window-wide 1-min spacing must not reject a meal in 15-min CSV history."""
    db = str(tmp_path / "mixed.db")
    rows = []
    t = START
    meal_t = datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc)
    while t < datetime(2026, 11, 7, tzinfo=timezone.utc):
        csv_era = t < datetime(2026, 11, 5, tzinfo=timezone.utc)
        x = (t - meal_t).total_seconds() / 60
        v = 5.0 + (2.5 * math.exp(-((x - 45) ** 2) / (2 * 20 ** 2)) if 0 <= x <= 120 else 0)
        rows.append({"time": t.strftime("%Y-%m-%dT%H:%M:%SZ"),
                     "source": "libreview_csv" if csv_era else "nightscout",
                     "mg_dl": round(v * glucose.MGDL_PER_MMOL, 1), "sensor_id": "A",
                     "record_type": "historic" if csv_era else "cgm"})
        t += timedelta(minutes=15 if csv_era else 1)
    glucose.upsert_readings(db, rows)
    _meal(db, meal_t.replace(tzinfo=None), "Toast")
    out = meals.analyse(db, "2026-11-01", "2026-11-06")
    resp = out["meals"][0].get("response")
    assert resp is not None and resp["rise_mmol"] >= 1.5


def test_sluggishness_link_correlation_and_ranking(tmp_path, monkeypatch):
    db = str(tmp_path / "slug.db")
    # 8 meals across 8 days (days 2..9; day 1 is sensor warm-up):
    # Big dips precede low energy; small/zero dips precede high energy.
    plan = [
        (2, "Pastry", 90, 3.2, 1.8, 1),
        (3, "Pastry", 85, 3.0, 1.6, 1),
        (4, "White rice", 80, 2.8, 1.3, 2),
        (5, "White rice", 75, 2.5, 1.1, 2),
        (6, "Oats", 50, 1.8, 0.7, 3),
        (7, "Oats", 45, 1.6, 0.5, 4),
        (8, "Salmon salad", 20, 0.8, 0.0, 5),
        (9, "Salmon salad", 15, 0.7, 0.0, 5),
    ]
    events = [
        {"at": datetime(2026, 11, d, 12, 0, tzinfo=timezone.utc), "amp": amp, "dip": dip}
        for d, _, _, amp, dip, _ in plan
    ]
    _seed_events_curve(db, START, days=11, events=events)

    for d, desc, carbs, _, _, energy in plan:
        _meal(db, datetime(2026, 11, d, 12, 0), desc, carbs_g=carbs)
        # Check-in 150 min after meal (inside [90, 240])
        checkins.save_checkin(
            db,
            {
                "checked_at": f"2026-11-{d:02d}T14:30",
                "energy": energy,
                "focus": energy,
                "hunger": 6 - energy,
            },
        )
        # A second check-in later at +220 min should NOT override the nearer +150 min one
        checkins.save_checkin(
            db, {"checked_at": f"2026-11-{d:02d}T15:40", "energy": 3}
        )

    out = meals.analyse(db, "2026-11-02", "2026-11-09")
    assert all("post_meal_checkin" in m for m in out["meals"])
    assert out["meals"][0]["post_meal_checkin"]["minutes_after"] == 150
    assert out["meals"][0]["post_meal_checkin"]["energy"] == 1
    assert out["meals"][0]["post_meal_checkin"]["focus"] == 1

    slug = out["sluggishness"]
    assert slug["available"] is True
    assert slug["paired_meals"] == 8
    corrs = {c["metric"]: c for c in slug["correlations"]}
    assert corrs["dip_mmol"]["n"] == 8
    assert corrs["dip_mmol"]["r"] < -0.9
    assert corrs["dip_mmol"]["p"] is not None and corrs["dip_mmol"]["p"] < 0.01
    assert corrs["dip_mmol"]["significant"] is True
    assert corrs["carbs_g"]["r"] < -0.9 and corrs["carbs_g"]["significant"] is True

    # Ranked ascending by median_energy (most sluggish first)
    ranked = [f["description"] for f in slug["foods_by_energy"]]
    assert ranked == ["Pastry", "White rice", "Oats", "Salmon salad"]
    assert slug["foods_by_energy"][0]["median_energy"] == 1.0
    assert slug["foods_by_energy"][0]["median_dip_mmol"] >= 1.5
    assert slug["foods_by_energy"][-1]["median_energy"] == 5.0

    # Verify graceful pure-NumPy fallback when scipy is unavailable
    monkeypatch.setattr(meals, "scipy_stats", lambda: None)
    fallback = meals.sluggishness_analysis(out["meals"])
    fb_corrs = {c["metric"]: c for c in fallback["correlations"]}
    assert fb_corrs["dip_mmol"]["r"] < -0.9
    assert fb_corrs["dip_mmol"]["p"] is None
    assert fb_corrs["dip_mmol"]["significant"] is False


def test_time_of_day_same_food_and_overall_summary(tmp_path):
    db = str(tmp_path / "tod.db")
    # Same food "Porridge" at breakfast (08:00, rise ~1.5) and dinner (19:00, rise ~3.5)
    # plus a lunch-only food "Soup" (13:00, rise ~2.0).
    events = [
        {"at": datetime(2026, 11, 2, 8, 0, tzinfo=timezone.utc), "amp": 1.5, "dip": 0.0},
        {"at": datetime(2026, 11, 3, 8, 0, tzinfo=timezone.utc), "amp": 1.7, "dip": 0.0},
        {"at": datetime(2026, 11, 2, 13, 0, tzinfo=timezone.utc), "amp": 2.0, "dip": 0.4},
        {"at": datetime(2026, 11, 3, 13, 0, tzinfo=timezone.utc), "amp": 2.2, "dip": 0.5},
        {"at": datetime(2026, 11, 2, 19, 0, tzinfo=timezone.utc), "amp": 3.5, "dip": 0.8},
        {"at": datetime(2026, 11, 3, 19, 0, tzinfo=timezone.utc), "amp": 3.7, "dip": 1.0},
    ]
    _seed_events_curve(db, START, days=5, events=events)

    for d in (2, 3):
        _meal(db, datetime(2026, 11, d, 8, 0), "Porridge")
        _meal(db, datetime(2026, 11, d, 13, 0), "Soup")
        _meal(db, datetime(2026, 11, d, 19, 0), "Porridge")

    out = meals.analyse(db, "2026-11-02", "2026-11-03")
    foods = {f["description"]: f for f in out["foods"]}
    porridge = foods["Porridge"]
    assert "by_time_of_day" in porridge
    assert porridge["by_time_of_day"]["breakfast"]["servings"] == 2
    assert porridge["by_time_of_day"]["dinner"]["servings"] == 2
    assert porridge["by_time_of_day"]["breakfast"]["median_rise_mmol"] == pytest.approx(1.6, abs=0.2)
    assert porridge["by_time_of_day"]["dinner"]["median_rise_mmol"] == pytest.approx(3.6, abs=0.2)
    assert porridge["time_of_day_delta"]["earlier"] == "breakfast"
    assert porridge["time_of_day_delta"]["later"] == "dinner"
    assert porridge["time_of_day_delta"]["rise_diff_mmol"] == pytest.approx(2.0, abs=0.2)

    # Single-bucket food has no time_of_day comparison attached
    assert "by_time_of_day" not in foods["Soup"]
    assert "time_of_day_delta" not in foods["Soup"]

    tod = out["time_of_day"]
    assert tod["breakfast"]["servings"] == 2
    assert tod["lunch"]["servings"] == 2
    assert tod["dinner"]["servings"] == 2
    assert tod["evening_vs_morning_rise_mmol"] == pytest.approx(2.0, abs=0.2)


def test_late_meal_sleep_analysis(tmp_path):
    db = str(tmp_path / "late_sleep.db")
    # Empty DB returns available=False gracefully
    empty = meals.late_meal_sleep_analysis(db, "2026-11-01", "2026-11-10")
    assert empty["available"] is False and empty["pairs_count"] == 0

    # 10 days (Nov 1..10): 5 early dinners (<19:30), 5 late dinners (>=19:30)
    # Later dinner -> smaller HR dip, later HR nadir, lower HRV, less deep sleep, higher overnight glucose
    dinner_hours = [17.5, 18.0, 18.25, 18.5, 19.0, 20.0, 20.5, 21.0, 21.5, 22.0]
    for idx, lh in enumerate(dinner_hours):
        day = datetime(2026, 11, 1) + timedelta(days=idx)
        h = int(lh)
        m = int(round((lh - h) * 60))
        _meal(db, day.replace(hour=8, minute=0), "Breakfast")
        _meal(db, day.replace(hour=h, minute=m), "Dinner")

    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE daily_summaries (
            date TEXT PRIMARY KEY, metric_json TEXT NOT NULL, lifestyle_json TEXT
        );
        CREATE TABLE sleep_summary (
            date TEXT PRIMARY KEY, sleep_start TEXT
        );
        CREATE TABLE overnight_cache (
            night_of TEXT PRIMARY KEY, samples INTEGER NOT NULL, metrics_json TEXT NOT NULL
        );
        """
    )
    for idx, lh in enumerate(dinner_hours):
        day = datetime(2026, 11, 1) + timedelta(days=idx)
        next_day = day + timedelta(days=1)
        d_str = day.strftime("%Y-%m-%d")
        nd_str = next_day.strftime("%Y-%m-%d")

        # Sleep onset at 23:00 on day D (except last day 00:30 on D+1 to test midnight crossing)
        if idx == 9:
            sleep_start = f"{nd_str}T00:30:00"
        else:
            sleep_start = f"{d_str}T23:00:00"

        shift = lh - 17.5  # 0.0 .. 4.5
        metric_json = json.dumps({
            "sleepScore": round(88 - 3.5 * shift, 1),
            "deepSleepSeconds": int((95 - 8 * shift) * 60),
            "avgOvernightHrv": round(65 - 4.0 * shift, 1),
            "glucose_overnight_mmol": round(4.8 + 0.25 * shift, 2),
        })
        ov_json = json.dumps({
            "hr_dip_pct": round(16.0 - 1.8 * shift, 2),
            "hr_nadir_pct_of_night": round(35.0 + 7.5 * shift, 2),
            "waso_minutes": round(12.0 + 3.0 * shift, 1),
        })
        conn.execute("INSERT INTO daily_summaries VALUES (?, ?, NULL)", (nd_str, metric_json))
        conn.execute("INSERT INTO sleep_summary VALUES (?, ?)", (nd_str, sleep_start))
        conn.execute("INSERT INTO overnight_cache VALUES (?, 400, ?)", (nd_str, ov_json))
    conn.commit()
    conn.close()

    res = meals.late_meal_sleep_analysis(db, "2026-11-01", "2026-11-10")
    assert res["available"] is True
    assert res["pairs_count"] == 10
    # First day: dinner 17:30, sleep 23:00 -> 5.5 h gap
    assert res["pairs"][0]["date"] == "2026-11-01"
    assert res["pairs"][0]["night_of"] == "2026-11-02"
    assert res["pairs"][0]["meal_to_sleep_hours"] == 5.5
    # Last day: dinner 22:00 on Nov 10, sleep 00:30 on Nov 11 -> 2.5 h gap
    assert res["pairs"][-1]["meal_to_sleep_hours"] == 2.5

    corrs = {c["metric"]: c for c in res["correlations"]}
    assert corrs["hr_dip_pct"]["r"] < -0.9 and corrs["hr_dip_pct"]["significant"] is True
    assert corrs["hr_nadir_pct_of_night"]["r"] > 0.9 and corrs["hr_nadir_pct_of_night"]["significant"] is True
    assert corrs["avgOvernightHrv"]["r"] < -0.9 and corrs["avgOvernightHrv"]["significant"] is True
    assert corrs["deepSleepMinutes"]["r"] < -0.9 and corrs["deepSleepMinutes"]["significant"] is True
    assert corrs["glucose_overnight_mmol"]["r"] > 0.9 and corrs["glucose_overnight_mmol"]["significant"] is True

    split = res["early_vs_late"]
    assert split["early_n"] == 5 and split["late_n"] == 5
    assert split["early"]["hr_dip_pct"] > split["late"]["hr_dip_pct"]
    assert split["early"]["hr_nadir_pct_of_night"] < split["late"]["hr_nadir_pct_of_night"]
    assert split["early"]["avgOvernightHrv"] > split["late"]["avgOvernightHrv"]
    assert split["early"]["deepSleepMinutes"] > split["late"]["deepSleepMinutes"]
    assert split["early"]["glucose_overnight_mmol"] < split["late"]["glucose_overnight_mmol"]



# ---------------------------------------------------------------------------
# Improvements: food grouping, post-meal steps
# ---------------------------------------------------------------------------
def test_food_key_ignores_case_punctuation_filler_and_order():
    k = meals.food_key("Skyr, kefir & granola")
    assert k == meals.food_key("skyr with kefir and granola")
    assert k == meals.food_key("Granola + Skyr + Kefir")
    assert k != meals.food_key("Skyr and granola")
    assert meals.food_key("and") == "and"  # nothing but filler → falls back


def test_food_summary_groups_description_variants(tmp_path):
    db = str(tmp_path / "variants.db")
    _seed_curve(db, START, days=5, meal_hours=(12,))
    for d, desc in ((1, "Skyr, kefir & granola"), (2, "skyr with kefir and granola"), (3, "Kefir, Skyr, Granola")):
        _meal(db, datetime(2026, 11, 1 + d, 12, 0), desc)
    foods = meals.analyse(db, "2026-11-02", "2026-11-04")["foods"]
    assert len(foods) == 1 and foods[0]["servings"] == 3 and foods[0]["reliable"] is True


def _seed_steps(db: str, rows: list[tuple[datetime, int]]):
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE IF NOT EXISTS steps_intraday (time TEXT, device TEXT, steps_count INTEGER, PRIMARY KEY (time, device))")
    conn.executemany("INSERT INTO steps_intraday VALUES (?,?,?)",
                     [(t.strftime("%Y-%m-%dT%H:%M:%S+00:00"), "Watch", n) for t, n in rows])
    conn.commit()
    conn.close()


def test_post_meal_steps_detect_a_walk(tmp_path):
    db = str(tmp_path / "steps.db")
    _meal(db, datetime(2026, 11, 3, 12, 10), "Lunch")
    _meal(db, datetime(2026, 11, 3, 19, 0), "Dinner")
    _seed_steps(db, [
        (datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc), 200),   # bucket the meal is in
        (datetime(2026, 11, 3, 12, 15, tzinfo=timezone.utc), 900),
        (datetime(2026, 11, 3, 12, 30, tzinfo=timezone.utc), 400),
        (datetime(2026, 11, 3, 13, 15, tzinfo=timezone.utc), 5000),  # after the hour — ignored
        (datetime(2026, 11, 3, 19, 0, tzinfo=timezone.utc), 120),
    ])
    by = {m["description"]: m for m in meals.analyse(db, "2026-11-03", "2026-11-03")["meals"]}
    assert by["Lunch"]["steps_after"] == 1500 and by["Lunch"]["walked_after"] is True
    assert by["Dinner"]["steps_after"] == 120 and by["Dinner"]["walked_after"] is False


def test_post_meal_steps_absent_without_step_data(tmp_path):
    db = str(tmp_path / "nosteps.db")
    _meal(db, datetime(2026, 11, 3, 12, 0), "Lunch")
    m = meals.analyse(db, "2026-11-03", "2026-11-03")["meals"][0]
    assert "steps_after" not in m and "walked_after" not in m


# ---------------------------------------------------------------------------
# Eating occasions: rows logged together are one sitting, not an overlap
# ---------------------------------------------------------------------------
def test_rows_logged_together_share_one_clean_response(tmp_path):
    db = str(tmp_path / "occ.db")
    _seed_curve(db, START, days=4, meal_hours=(8,))
    for d in (2, 3):
        _meal(db, datetime(2026, 11, d, 8, 0), "Yogurt and granola", carbs_g=40, kcal=300)
        _meal(db, datetime(2026, 11, d, 8, 0), "Latte", carbs_g=8, kcal=120)
    out = meals.analyse(db, "2026-11-02", "2026-11-03")
    assert len(out["meals"]) == 4 and len(out["occasions"]) == 2
    occ = out["occasions"][0]
    assert occ["description"] == "Yogurt and granola + Latte"
    assert occ["carbs_g"] == 48 and occ["kcal"] == 420
    assert "overlap" not in occ["response"]["flags"]
    # every row shows the shared response and says it was part of a sitting
    assert all(m["response"]["rise_mmol"] == occ["response"]["rise_mmol"] for m in out["meals"][:2])
    assert out["meals"][1]["occasion"]["items"] == 2
    # the repeat is recognised as one food eaten twice
    assert [(f["description"], f["servings"]) for f in out["foods"]] == [("Yogurt and granola + Latte", 2)]


def test_same_item_logged_three_times_is_one_occasion(tmp_path):
    db = str(tmp_path / "occ3.db")
    _seed_curve(db, START, days=3, meal_hours=(19,))
    for _ in range(3):
        _meal(db, datetime(2026, 11, 2, 19, 0), "Taco", carbs_g=11.5)
    out = meals.analyse(db, "2026-11-02", "2026-11-02")
    (occ,) = out["occasions"]
    assert occ["description"] == "Taco ×3" and occ["carbs_g"] == 34.5
    assert occ["response"]["flags"] == []


def test_a_missing_macro_leaves_the_sitting_total_unknown(tmp_path):
    db = str(tmp_path / "occm.db")
    _meal(db, datetime(2026, 11, 2, 12, 0), "Soup", carbs_g=20)
    _meal(db, datetime(2026, 11, 2, 12, 10), "Roll")
    (occ,) = meals.analyse(db, "2026-11-02", "2026-11-02")["occasions"]
    assert "carbs_g" not in occ and len(occ["items"]) == 2


def test_editing_a_meal_keeps_its_photo_estimate(tmp_path):
    db = str(tmp_path / "est.db")
    mid = meals.save_meal(db, {"eaten_at": "2026-11-02T12:00", "description": "Curry", "carbs_g": 60,
                               "source": "photo", "estimate": {"items": [{"name": "rice"}]}})
    meals.save_meal(db, {"eaten_at": "2026-11-02T12:00", "description": "Curry", "carbs_g": 30,
                         "servings": 0.5, "source": "photo"}, meal_id=mid)
    row = sqlite3.connect(db).execute("SELECT carbs_g, estimate_json FROM meals WHERE id=?", (mid,)).fetchone()
    assert row[0] == 30 and json.loads(row[1]) == {"items": [{"name": "rice"}]}


def test_staples_and_suggestions_know_the_portion(tmp_path):
    db = str(tmp_path / "srv.db")
    now = datetime.now().replace(microsecond=0)
    _meal(db, now - timedelta(days=2), "Sourdough with butter", carbs_g=50, servings=1)
    _meal(db, now - timedelta(days=1), "Sourdough with butter", carbs_g=25, servings=0.5)
    (staple,) = meals.recent_staples(db)
    assert staple["carbs_g"] == 25 and staple["servings"] == 0.5
    (sug,) = meals.suggest_meals(db, "sourdough")
    assert sug["carbs_g"] == 50 and sug["servings"] == 1


# ---------------------------------------------------------------------------
# Nutrition from a pasted link
# ---------------------------------------------------------------------------
_PRODUCT_PAGE = """<html><head><title>Oat Bar 40g | Shop</title>
<script>var tracking = {"calories": "not this"};</script>
<script type="application/ld+json">{"@type":"Product","name":"Oat Bar",
 "nutrition":{"@type":"NutritionInformation","calories":"180 kcal","carbohydrateContent":"22 g"}}</script>
</head><body><nav>Home Offers</nav><h1>Oat Bar</h1>
<table><tr><th>Typical values</th><th>Per 100g</th><th>Per bar</th></tr>
<tr><td>Energy</td><td>450 kcal</td><td>180 kcal</td></tr>
<tr><td>Carbohydrate</td><td>55 g</td><td>22 g</td></tr>
<tr><td>of which sugars</td><td>20 g</td><td>8 g</td></tr></table></body></html>"""


def test_link_detection():
    assert meals.looks_like_url(" https://example.com/p/123?x=1 ")
    assert not meals.looks_like_url("toast from https://example.com")
    assert not meals.looks_like_url("2 eggs on toast")


def test_page_nutrition_keeps_the_table_and_structured_data():
    text = meals.extract_page_nutrition(_PRODUCT_PAGE)
    assert "Oat Bar 40g" in text and "carbohydrateContent" in text
    assert "Per bar" in text and "22 g" in text
    assert "tracking" not in text  # ordinary scripts are dropped


def test_page_without_nutrition_says_so():
    with pytest.raises(ValueError, match="screenshot"):
        meals.extract_page_nutrition("<html><title>Blog</title><body>Nothing here</body></html>")


@pytest.mark.parametrize("url", ["http://127.0.0.1:8123/", "http://192.168.1.1/", "ftp://example.com/x",
                                 "http://localhost/"])
def test_links_to_private_addresses_are_refused(url):
    with pytest.raises(ValueError):
        meals.page_nutrition_text(url)


def test_page_prompt_replaces_the_description_prompt():
    client = _FakeClient({"description": "Oat bar", "carbs_g": 22, "protein_g": 3, "fat_g": 7,
                          "kcal": 180, "confidence": "high"})
    est = meals.estimate_from_text(client, "m", "https://example.com/p", prompt=meals.page_estimate_prompt("Page text: 22 g"))
    assert est["carbs_g"] == 22
    sent = client.messages.calls[-1]["messages"][0]["content"]
    assert "Page text: 22 g" in sent and "do not" in sent


# ---------------------------------------------------------------------------
# Flags that decide whether a response is trusted
# ---------------------------------------------------------------------------
def _activities(db, rows):
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE IF NOT EXISTS activity_summary (activity_id INTEGER PRIMARY KEY, time TEXT, "
                 "elapsed_duration REAL, activity_type TEXT)")
    conn.executemany("INSERT INTO activity_summary (time, elapsed_duration, activity_type) VALUES (?, ?, ?)", rows)
    conn.commit(); conn.close()


def _flags(db, day="2026-11-02"):
    out = meals.analyse(db, day, day)
    return out["occasions"][0]["response"]["flags"], out


def test_a_workout_after_the_peak_does_not_spoil_the_meal(tmp_path):
    db = str(tmp_path / "m.db")
    _seed_curve(db, START, days=3, meal_hours=(12,))   # peak 45 min after eating
    _meal(db, datetime(2026, 11, 2, 12, 0), "Banana")
    _activities(db, [("2026-11-02T13:30:00", 1800, "strength_training")])
    flags, out = _flags(db)
    assert "exercise" not in flags
    assert [f["description"] for f in out["foods"]] == ["Banana"]


def test_a_workout_during_the_rise_still_flags_it(tmp_path):
    db = str(tmp_path / "m.db")
    _seed_curve(db, START, days=3, meal_hours=(12,))
    _meal(db, datetime(2026, 11, 2, 12, 0), "Banana")
    _activities(db, [("2026-11-02T12:20:00", 1800, "running")])
    assert "exercise" in _flags(db)[0]


def test_a_walk_is_a_covariate_not_an_exclusion(tmp_path):
    db = str(tmp_path / "m.db")
    _seed_curve(db, START, days=3, meal_hours=(12,))
    _meal(db, datetime(2026, 11, 2, 12, 0), "Banana")
    _activities(db, [("2026-11-02T12:10:00", 1800, "walking")])
    flags, out = _flags(db)
    assert "exercise" not in flags and out["foods"]


def test_eating_straight_after_a_workout_is_a_low_baseline(tmp_path):
    db = str(tmp_path / "m.db")
    _seed_curve(db, START, days=3, meal_hours=(12,))
    _meal(db, datetime(2026, 11, 2, 12, 0), "Snack mix")
    _activities(db, [("2026-11-02T11:00:00", 1800, "running")])   # ended 11:30
    flags, out = _flags(db)
    assert "low_baseline" in flags and "exercise" not in flags
    assert out["foods"] == []


def test_a_baseline_under_four_is_flagged(tmp_path):
    db = str(tmp_path / "m.db")
    rows = []
    for i in range(3 * 24 * 12):
        t = START + timedelta(minutes=5 * i)
        x = (t - datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)).total_seconds() / 60
        v = 3.6 + (3.4 * math.exp(-((x - 45) ** 2) / 800) if 0 <= x <= 120 else 0)
        rows.append({"time": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "source": "nightscout",
                     "mg_dl": round(v * glucose.MGDL_PER_MMOL, 1), "sensor_id": "A"})
    glucose.upsert_readings(db, rows)
    _meal(db, datetime(2026, 11, 2, 12, 0), "Snack mix")
    assert "low_baseline" in _flags(db)[0]
    assert "low_baseline" in meals.CONFOUNDING_FLAGS


def test_unlogged_rises_follow_the_my_day_answers(tmp_path):
    from garmin_insights.insights import day_review

    db = str(tmp_path / "m.db")
    _seed_curve(db, START, days=4, meal_hours=(9, 15))   # nothing logged: both are unlogged rises
    before = meals.analyse(db, "2026-11-02", "2026-11-03")["unlogged_rises"]
    assert len(before) == 4 and all("said" not in u for u in before)
    day_review.save_answer(db, "2026-11-02", "glucose_rise-0900", kind="glucose_rise", moment_time="09:00",
                           choice="Ate something", note="toast")
    day_review.save_answer(db, "2026-11-02", "glucose_rise-1500", kind="glucose_rise", moment_time="15:00",
                           choice="Stress")
    after = meals.analyse(db, "2026-11-02", "2026-11-03")["unlogged_rises"]
    day2 = [u for u in after if u["start"].startswith("2026-11-02")]
    # The one put down to stress is no longer asked about; the one that was
    # food stays, carrying what was said, so it can be logged.
    assert len(day2) == 1 and day2[0]["said"] == "Ate something — toast"
    assert len([u for u in after if u["start"].startswith("2026-11-03")]) == 2
