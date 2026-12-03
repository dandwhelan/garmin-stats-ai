""""How was my day?": moment detection, answers, recap, cache merge, API."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

import pandas as pd

from garmin_insights.insights import day_review as dr
from garmin_insights.insights import meals

DAY = "2026-01-15"  # winter: UK local time == UTC, so fixtures read naturally


def _db(tmp_path):
    db = str(tmp_path / "d.db")
    con = sqlite3.connect(db)
    con.executescript("""
        CREATE TABLE stress_intraday (time TEXT, device TEXT, stress_level INTEGER);
        CREATE TABLE heart_rate_intraday (time TEXT, device TEXT, heart_rate INTEGER);
        CREATE TABLE body_battery_intraday (time TEXT, device TEXT, body_battery_level INTEGER);
        CREATE TABLE steps_intraday (time TEXT, device TEXT, steps_count INTEGER);
        CREATE TABLE activity_summary (activity_id INTEGER, time TEXT, activity_name TEXT, activity_type TEXT,
            elapsed_duration REAL, average_hr REAL, distance REAL, calories REAL);
        CREATE TABLE glucose_readings (time TEXT, source TEXT, mg_dl REAL, trend TEXT, device TEXT,
            sensor_id TEXT, record_type TEXT);
    """)
    con.commit()
    con.close()
    return db


def _series(db, table, col, day, values_by_hm, step_min=3, default=None, start="06:00", end="22:00"):
    con = sqlite3.connect(db)
    t = pd.Timestamp(f"{day}T{start}")
    stop = pd.Timestamp(f"{day}T{end}")
    rows = []
    while t <= stop:
        hm = t.strftime("%H:%M")
        v = next((val for (a, b), val in values_by_hm.items() if a <= hm <= b), default)
        if v is not None:
            rows.append((t.strftime("%Y-%m-%dT%H:%M:00+00:00"), "watch", v))
        t += pd.Timedelta(minutes=step_min)
    con.executemany(f"INSERT INTO {table} (time, device, {col}) VALUES (?, ?, ?)", rows)
    con.commit()
    con.close()


def _glucose(db, day, mmol_by_hm, default=5.5):
    con = sqlite3.connect(db)
    # Readings from the previous day too, so this isn't the sensor's first day.
    t = pd.Timestamp(day) - pd.Timedelta(days=2)
    stop = pd.Timestamp(day) + pd.Timedelta(hours=23)
    rows = []
    while t <= stop:
        hm = t.strftime("%H:%M")
        v = default
        if t.date() == pd.Timestamp(day).date():
            v = next((val for (a, b), val in mmol_by_hm.items() if a <= hm <= b), default)
        rows.append((t.strftime("%Y-%m-%dT%H:%M:00Z"), "nightscout", v * 18.016, None, None, "S1", "cgm"))
        t += pd.Timedelta(minutes=5)
    con.executemany("INSERT INTO glucose_readings VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    con.commit()
    con.close()


def _activity(db, day, hm, minutes, name="Run"):
    con = sqlite3.connect(db)
    con.execute("INSERT INTO activity_summary VALUES (1, ?, ?, 'running', ?, 140, 5000, 300)",
                (f"{day}T{hm}:00", name, minutes * 60))
    con.commit()
    con.close()


def _kinds(moments, kind):
    return [m for m in moments if m["kind"] == kind]


def test_stress_run_is_asked_but_exercise_stress_is_not(tmp_path):
    db = _db(tmp_path)
    _series(db, "stress_intraday", "stress_level", DAY,
            {("09:00", "09:40"): 85, ("17:00", "17:40"): 90}, default=25)
    _activity(db, DAY, "17:00", 40)
    stress = _kinds(dr.review_day(db, DAY)["moments"], "stress")
    assert [m["time"] for m in stress] == ["09:00"]
    assert stress[0]["question"] and "Work" in stress[0]["choices"]
    assert stress[0]["key"] == "stress-0900" and stress[0]["end_time"] == "09:39"


def test_short_or_mild_stress_is_ignored(tmp_path):
    db = _db(tmp_path)
    _series(db, "stress_intraday", "stress_level", DAY,
            {("09:00", "09:09"): 95, ("12:00", "13:00"): 65}, default=25)
    assert _kinds(dr.review_day(db, DAY)["moments"], "stress") == []


def test_hr_spike_while_still_folds_into_overlapping_stress(tmp_path):
    db = _db(tmp_path)
    _series(db, "stress_intraday", "stress_level", DAY, {("09:00", "09:40"): 85}, default=25)
    _series(db, "heart_rate_intraday", "heart_rate", DAY,
            {("09:00", "09:30"): 110, ("15:00", "15:30"): 112}, step_min=2, default=60)
    _series(db, "steps_intraday", "steps_count", DAY, {}, step_min=15, default=20)
    moments = dr.review_day(db, DAY, {"restingHeartRate": 55})["moments"]
    hr = _kinds(moments, "hr")
    assert [m["time"] for m in hr] == ["15:00"]
    assert "heart rate up to 110" in _kinds(moments, "stress")[0]["detail"]


def test_glucose_rise_after_meal_attaches_to_the_meal(tmp_path):
    db = _db(tmp_path)
    _glucose(db, DAY, {("12:30", "13:15"): 9.0, ("16:00", "16:40"): 8.5})
    meals.save_meal(db, {"eaten_at": f"{DAY}T12:10", "description": "Pasta", "kcal": 600, "carbs_g": 80})
    moments = dr.review_day(db, DAY)["moments"]
    rises = _kinds(moments, "glucose_rise")
    assert [m["time"] for m in rises] == ["15:55"]  # the 16:00 rise, asked
    assert rises[0]["question"].startswith("Did you eat")
    meal = _kinds(moments, "meal")[0]
    assert "glucose 5.5 → 9.0" in meal["detail"] and "question" not in meal


def test_glucose_low_is_asked_unless_during_activity(tmp_path):
    db = _db(tmp_path)
    _glucose(db, DAY, {("10:00", "10:20"): 3.4, ("15:10", "15:30"): 3.5})
    _activity(db, DAY, "15:00", 45)
    lows = _kinds(dr.review_day(db, DAY)["moments"], "glucose_low")
    assert [(m["time"], bool(m.get("question"))) for m in lows] == [("10:00", True), ("15:10", False)]


def test_answers_attach_survive_shifts_and_reach_the_summary(tmp_path):
    db = _db(tmp_path)
    _series(db, "stress_intraday", "stress_level", DAY, {("09:00", "09:40"): 85}, default=25)
    # Saved against a key a few minutes off (the run later started earlier).
    assert dr.save_answer(db, DAY, "stress-0906", kind="stress", moment_time="09:06",
                          label="Stress peak 85", choice="Work", note="Board meeting")
    dr.save_answer(db, DAY, "glucose_low-0300", kind="glucose_low", moment_time="03:00", choice="Felt fine")
    r = dr.review_day(db, DAY)
    stress = _kinds(r["moments"], "stress")[0]
    assert stress["answer"] == {"choice": "Work", "note": "Board meeting", "key": "stress-0906",
                                "tag": "work", "tag_label": "Work"}
    assert [o["moment_key"] for o in r["orphan_answers"]] == ["glucose_low-0300"]
    assert r["recap"]["answered"] == 1 and r["recap"]["questions"] == 1
    assert "(you said: Work)" in " ".join(r["recap"]["lines"])
    assert dr.daily_answers(db, DAY, DAY)[DAY].startswith("03:00 glucose_low: Felt fine; 09:06 Stress peak 85: Work — Board meeting")
    assert dr.save_answer(db, DAY, "stress-0906", kind="stress", moment_time="09:06") is False
    assert len(dr.get_answers(db, DAY, DAY)) == 1


def test_recap_headline_names_the_busy_parts(tmp_path):
    db = _db(tmp_path)
    _series(db, "stress_intraday", "stress_level", DAY,
            {("09:00", "09:40"): 85, ("19:00", "19:40"): 85}, default=25)
    _activity(db, DAY, "14:00", 40)
    assert dr.review_day(db, DAY)["recap"]["headline"] == "Busy morning, active afternoon, busy evening"
    (tmp_path / "quiet").mkdir()
    db2 = _db(tmp_path / "quiet")
    _series(db2, "stress_intraday", "stress_level", DAY, {}, default=25)
    assert dr.review_day(db2, DAY)["recap"]["headline"] == "A steady day"


def test_month_overview_counts_questions(tmp_path):
    db = _db(tmp_path)
    _series(db, "stress_intraday", "stress_level", DAY, {("09:00", "09:40"): 85}, default=25)
    nxt = (datetime.fromisoformat(DAY) + timedelta(days=1)).strftime("%Y-%m-%d")
    _series(db, "stress_intraday", "stress_level", nxt, {}, default=25)
    dr.save_answer(db, nxt, "x-0000", kind="stress", moment_time="00:00", choice="Work")
    days = dr.month_overview(db, DAY[:7])["days"]
    assert days[DAY] == {"moments": 1, "questions": 1, "answered": 0}
    assert days[nxt]["questions"] == 0
    assert "2026-01-01" not in days


def test_answers_merge_into_daily_summary(sample_db, sample_settings):
    from garmin_insights.db.cache import CacheBuilder
    from garmin_insights.db.memory import MemoryStore
    from garmin_insights.db.sqlite_repo import SqliteRepo

    day = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d")
    dr.save_answer(sample_db, day, "stress-0900", kind="stress", moment_time="09:00",
                   label="Stress peak 85", choice="Commute / driving")
    memory = MemoryStore(sample_settings)
    CacheBuilder(SqliteRepo(sample_settings), memory).build_range(day, day, force=True)
    assert memory.get_daily_summary(day)["day_answers"] == "09:00 Stress peak 85: Commute / driving"


def test_day_review_api(api_client):
    today = datetime.now().strftime("%Y-%m-%d")
    r = api_client.get(f"/api/day-review?user=default&date={today}")
    assert r.status_code == 200, r.text
    assert {"moments", "recap", "orphan_answers", "has_data"} <= set(r.json())
    save = api_client.post("/api/day-review/answer", json={
        "user": "default", "date": today, "moment_key": "stress-0900", "kind": "stress",
        "moment_time": "09:00", "choice": "Work"})
    assert save.status_code == 200 and save.json()["stored"] is True
    after = api_client.get(f"/api/day-review?user=default&date={today}").json()
    attached = [m for m in after["moments"] if m.get("answer", {}).get("choice") == "Work"]
    assert attached or [o["choice"] for o in after["orphan_answers"]] == ["Work"]
    cal = api_client.get(f"/api/day-review/calendar?user=default&month={today[:7]}")
    assert cal.status_code == 200 and cal.json()["month"] == today[:7]
    assert api_client.get("/api/day-review?user=default&date=bad").status_code == 400
    assert api_client.get("/api/day-review/calendar?user=default&month=bad").status_code == 400
    assert api_client.post("/api/day-review/answer", json={
        "user": "default", "date": today, "moment_key": "", "kind": "stress",
        "moment_time": "09:00", "choice": "Work"}).status_code == 400


def _fresh_db(tmp_path, name):
    (tmp_path / name).mkdir()
    return _db(tmp_path / name)


def _nights(db, rows, awake=(), lifestyle=()):
    """rows: (date, sleep_start, sleep_end, avg_sleep_stress, rhr, hrv)."""
    con = sqlite3.connect(db)
    con.executescript("""
        CREATE TABLE IF NOT EXISTS sleep_summary (date TEXT, sleep_time_seconds INTEGER, sleep_score INTEGER,
            avg_sleep_stress REAL, resting_heart_rate INTEGER, avg_overnight_hrv REAL, sleep_start TEXT, sleep_end TEXT);
        CREATE TABLE IF NOT EXISTS sleep_intraday (time TEXT, stage_level INTEGER, stage_seconds INTEGER);
        CREATE TABLE IF NOT EXISTS lifestyle_journal (date TEXT, behavior TEXT, category TEXT, status INTEGER,
            value REAL, device TEXT);
    """)
    con.executemany("INSERT INTO sleep_summary VALUES (?, 28000, 80, ?, ?, ?, ?, ?)",
                    [(d, st, rhr, hrv, a, b) for d, a, b, st, rhr, hrv in rows])
    con.executemany("INSERT INTO sleep_intraday VALUES (?, 3, ?)", list(awake))
    con.executemany("INSERT INTO lifestyle_journal VALUES (?, ?, 'LIFESTYLE', 1, 1, 'watch')", list(lifestyle))
    con.commit()
    con.close()


def _usual_nights(until=DAY, n=20, st=20, rhr=50, hrv=50):
    end = pd.Timestamp(until)
    out = []
    for i in range(n, 0, -1):
        d = end - pd.Timedelta(days=i)
        out.append((d.strftime("%Y-%m-%d"), (d - pd.Timedelta(hours=1)).strftime("%Y-%m-%dT23:00:00+00:00"),
                    d.strftime("%Y-%m-%dT07:00:00+00:00"), st, rhr, hrv))
    return out


def _tonight(st, rhr, hrv, day=DAY):
    prev = (pd.Timestamp(day) - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    return (day, f"{prev}T23:00:00+00:00", f"{day}T07:00:00+00:00", st, rhr, hrv)


def test_night_wake_is_asked_but_short_and_final_wakes_are_not(tmp_path):
    db = _db(tmp_path)
    _nights(db, _usual_nights() + [_tonight(20, 50, 50)], awake=[
        (f"{DAY}T03:10:00+00:00", 900), (f"{DAY}T03:28:00+00:00", 600),  # 25 min with a 3-min gap → one spell
        (f"{DAY}T05:00:00+00:00", 300),                                   # 5 min: normal
        (f"{DAY}T06:50:00+00:00", 1800),                                  # the final wake-up
    ])
    wakes = _kinds(dr.detect(DAY, dr.load_range(db, DAY, DAY)), "wake")
    assert [w["time"] for w in wakes] == ["03:10"]
    assert wakes[0]["title"] == "Awake for 25 min" and wakes[0]["question"] == "What woke you?"
    assert wakes[0]["detail"] == "4 h 10 min after falling asleep"


def test_restless_night_vs_usual_and_lifestyle_explains_it(tmp_path):
    db = _db(tmp_path)
    _nights(db, _usual_nights() + [_tonight(32, 52, 48)])
    night = _kinds(dr.detect(DAY, dr.load_range(db, DAY, DAY)), "night")
    assert len(night) == 1 and night[0]["question"] == "What might explain it?"
    assert "sleep stress 32 (usually 20)" in night[0]["evidence"]

    db2 = _fresh_db(tmp_path, "logged")
    prev = (pd.Timestamp(DAY) - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    _nights(db2, _usual_nights() + [_tonight(32, 52, 48)], lifestyle=[(prev, "Alcohol")])
    night = _kinds(dr.detect(DAY, dr.load_range(db2, DAY, DAY)), "night")[0]
    assert "question" not in night and night["causes"] == ["alcohol"]
    assert night["detail"].endswith("likely: alcohol")


def test_morning_strain_needs_hr_up_and_hrv_down(tmp_path):
    db = _db(tmp_path)
    _nights(db, _usual_nights() + [_tonight(22, 54, 42)])  # rhr +4, hrv -16%, stress normal
    moments = dr.detect(DAY, dr.load_range(db, DAY, DAY))
    rec = _kinds(moments, "recovery")
    assert len(rec) == 1 and rec[0]["title"] == "Body under strain" and not _kinds(moments, "night")
    assert rec[0]["choices"][0] == "Fine"

    db2 = _fresh_db(tmp_path, "hrv-normal")
    _nights(db2, _usual_nights() + [_tonight(22, 54, 48)])  # HR up but HRV normal → nothing
    assert not [m for m in dr.detect(DAY, dr.load_range(db2, DAY, DAY)) if m["kind"] in ("night", "recovery")]


def test_day_summary_sentences(tmp_path):
    db = _db(tmp_path)
    _nights(db, _usual_nights() + [_tonight(32, 52, 48)])
    _series(db, "stress_intraday", "stress_level", DAY, {("10:00", "10:30"): 85}, default=25)
    _series(db, "body_battery_intraday", "body_battery_level", DAY, {("06:00", "11:00"): 80}, default=40)
    r = dr.review_day(db, DAY)
    ids = [x["id"] for x in r["recap"]["summary"]]
    assert ids[:2] == ["sleep", "night_restless"]
    assert {"bb", "stress_peaks", "acts_none", "q_left"} <= set(ids)
    text = " ".join(x["text"] for x in r["recap"]["summary"])
    assert "Slept 7 h 47 min (sleep score 80)." in text
    assert "Body Battery 80 → 40." in text
    assert "Stress ran high once — biggest 85 at 10:00." in text
    # An answer folds into the sentence it belongs to.
    stress = _kinds(r["moments"], "stress")[0]
    dr.save_answer(db, DAY, stress["key"], kind="stress", moment_time=stress["time"], choice="Work")
    text = " ".join(x["text"] for x in dr.review_day(db, DAY)["recap"]["summary"])
    assert "You said: Work." in text


def test_a_rise_while_asleep_is_not_asked_about(tmp_path):
    """Overnight rises were the biggest source of "Not sure" answers: the
    user was asleep, so there is nothing for them to tell us."""
    db = _db(tmp_path)
    _nights(db, [_tonight(20, 50, 50)])
    # 02:00-03:00 is inside the 23:00-07:00 sleep window; 16:00 is not.
    _glucose(db, DAY, {("02:00", "03:00"): 9.0, ("16:00", "16:40"): 9.0})
    rises = _kinds(dr.review_day(db, DAY)["moments"], "glucose_rise")
    by_time = {m["time"]: m for m in rises}
    asleep = next(m for t, m in by_time.items() if t < "07:00")
    assert "question" not in asleep and asleep["explained_by"] == "asleep"
    assert "while asleep" in asleep["detail"] and asleep["tone"] == "neutral"
    awake = next(m for t, m in by_time.items() if t > "12:00")
    assert awake["question"] and awake.get("meal_at")


# ------------------------------------------------- lows, pressure and rebounds

def _moment(db, kind, at):
    return next(m for m in _kinds(dr.review_day(db, DAY)["moments"], kind) if m["time"] == at)


def test_a_low_while_asleep_asks_about_the_arm(tmp_path):
    db = _db(tmp_path)
    _nights(db, [_tonight(20, 50, 50)])          # asleep 23:00-07:00
    # From 4.4 these are small drops, so the compression detector stays out of it.
    _glucose(db, DAY, {("03:15", "03:40"): 3.7, ("15:00", "15:30"): 3.6}, default=4.4)
    night = _moment(db, "glucose_low", "03:15")
    assert night["question"] == dr.ASLEEP_LOW_QUESTION
    assert night["choices"] == dr.ASLEEP_LOW_CHOICES and "while asleep" in night["detail"]
    day = _moment(db, "glucose_low", "15:00")
    assert day["question"] == dr.QUESTIONS["glucose_low"]


def test_a_low_put_down_to_the_sensor_stays_on_the_timeline_with_its_answer(tmp_path):
    """It used to vanish once excluded, leaving the answer stranded as a loose
    note with no way to change it."""
    db = _db(tmp_path)
    _glucose(db, DAY, {("14:00", "14:20"): 3.2, ("14:50", "15:05"): 3.3})
    low = _moment(db, "glucose_low", "14:00")
    assert low["end_time"] == "15:05" and low["question"]
    dr.save_answer(db, DAY, low["key"], kind="glucose_low", moment_time="14:00",
                   label=low["label"], choice="Lying on the sensor")
    r = dr.review_day(db, DAY)
    again = next(m for m in _kinds(r["moments"], "glucose_low") if m["time"] == "14:00")
    assert again["sensor_pressure"] and again["answer"]["choice"] == "Lying on the sensor"
    assert again["question"] and again["tone"] == "neutral"       # still changeable
    assert r["orphan_answers"] == []
    assert len(_kinds(r["moments"], "glucose_low")) == 1          # both dips, one moment
    # Out of the day's numbers, and not counted as a low in the summary.
    text = " ".join(x["text"] for x in r["recap"]["summary"])
    assert "in range 100%" in text and "under 3.9" not in text
    assert "left out" in text


def test_a_second_answer_inside_an_answered_low_is_not_a_loose_note(tmp_path):
    db = _db(tmp_path)
    _glucose(db, DAY, {("14:00", "14:20"): 3.2, ("14:50", "15:05"): 3.3})
    for at in ("14:00", "14:50"):
        dr.save_answer(db, DAY, f"glucose_low-{at.replace(':', '')}", kind="glucose_low", moment_time=at,
                       choice="Lying on the sensor")
    assert dr.review_day(db, DAY)["orphan_answers"] == []


def test_the_climb_out_of_a_low_is_not_asked_as_a_rise(tmp_path):
    db = _db(tmp_path)
    _glucose(db, DAY, {("15:00", "15:20"): 3.6, ("15:25", "16:00"): 6.4}, default=4.6)
    rise = _kinds(dr.review_day(db, DAY)["moments"], "glucose_rise")[0]
    assert rise["explained_by"] == "rebound" and "question" not in rise


def test_a_rise_after_a_meal_says_so_but_still_asks(tmp_path):
    db = _db(tmp_path)
    meals.save_meal(db, {"eaten_at": f"{DAY}T12:00", "description": "Lentil soup"})
    _glucose(db, DAY, {("13:40", "14:20"): 8.5})
    rise = _kinds(dr.review_day(db, DAY)["moments"], "glucose_rise")[0]
    assert rise["question"] and rise["meal_at"]
    assert "after Lentil soup" in rise["detail"] and "still arriving" in rise["detail"]


def test_my_day_and_the_dashboard_give_the_same_time_in_range(tmp_path):
    from garmin_insights.insights import glucose

    db = _db(tmp_path)
    _glucose(db, DAY, {("10:00", "11:55"): 9.0, ("15:00", "15:30"): 3.5})
    dash = glucose.daily_metrics(db, DAY, DAY)[DAY]
    line = next(x for x in dr.review_day(db, DAY)["recap"]["summary"] if x["id"] == "glucose")
    assert line["p"]["tir"] == int(round(dash["glucose_tir_pct"]))
    assert line["p"]["lo"] == f"{dash['glucose_min_mmol']:.1f}"


def test_a_herbal_tea_before_bed_is_not_a_late_meal(tmp_path):
    db = _db(tmp_path)
    _nights(db, _usual_nights() + [_tonight(40, 60, 50)])
    prev = (pd.Timestamp(DAY) - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    meals.save_meal(db, {"eaten_at": f"{prev}T21:30", "description": "Herbal tea", "kcal": 2, "carbs_g": 0})
    night = _kinds(dr.review_day(db, DAY)["moments"], "night")[0]
    assert "late meal" not in night.get("causes", [])
    meals.save_meal(db, {"eaten_at": f"{prev}T21:40", "description": "Toast", "kcal": 220, "carbs_g": 30})
    night = _kinds(dr.review_day(db, DAY)["moments"], "night")[0]
    assert "late meal" in night["causes"]
