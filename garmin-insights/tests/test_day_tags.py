"""Tags over "How was my day?" answers: patterns, learned chips, and the
glucose data fix a "lying on the sensor" answer triggers."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

import pandas as pd

from garmin_insights.insights import day_review as dr
from garmin_insights.insights import day_tags, glucose


def _answers(db, rows):
    """rows: (days_ago, kind, time, label, choice, note)"""
    for days_ago, kind, hm, label, choice, note in rows:
        day = (datetime.now().date() - timedelta(days=days_ago)).isoformat()
        dr.save_answer(db, day, f"{kind}-{hm.replace(':', '')}", kind=kind, moment_time=hm,
                       label=label, choice=choice, note=note)


def _db(tmp_path):
    db = str(tmp_path / "t.db")
    sqlite3.connect(db).close()
    return db


def test_tag_for_groups_different_wordings():
    assert day_tags.tag_for("", "On PC") == "screen"
    assert day_tags.tag_for("", "on computer") == "screen"
    assert day_tags.tag_for("", "Playing game") == "screen"
    assert day_tags.tag_for("Work") == "work"
    assert day_tags.tag_for("Commute / driving") == "driving"
    assert day_tags.tag_for("Lying on the sensor") == "sensor_artefact"
    assert day_tags.tag_for("Ate something", "Coffee and milk") == "food"
    # "Not sure" and an empty answer say nothing.
    assert day_tags.tag_for("Not sure") == day_tags.UNKNOWN
    assert day_tags.tag_for("", "") == day_tags.UNKNOWN
    # The chip wins over the note when both say something.
    assert day_tags.tag_for("Caffeine", "at my desk") == "caffeine"
    # A bare note is used when the chip is "Not sure".
    assert day_tags.tag_for("Not sure", "mind racing") == "worry"


def test_patterns_rank_causes_with_magnitude_and_hour(tmp_path):
    db = _db(tmp_path)
    _answers(db, [
        (1, "stress", "09:00", "Stress peak 90", "Work", ""),
        (2, "stress", "09:30", "Stress peak 80", "Work", ""),
        (3, "stress", "14:00", "Stress peak 76", "", "On PC"),
        (4, "stress", "20:00", "Stress peak 78", "Social", ""),
        (5, "stress", "21:00", "Stress peak 77", "Not sure", ""),
    ])
    p = day_tags.patterns(db)
    assert p["answers"] == 5
    stress = p["kinds"]["stress"]
    assert stress["top"]["tag"] == "work"
    assert stress["top"]["n"] == 2 and stress["top"]["share_pct"] == 40
    assert stress["top"]["avg_value"] == 85.0       # from the stored labels
    assert stress["top"]["peak_hour"] == 9
    # A one-off cause is not reported as a pattern.
    assert [t["tag"] for t in stress["tags"]][0] == "work"
    assert p["lines"] and p["lines"][0].startswith("Stress peaks: work 2× (40%)")


def test_patterns_flag_a_mostly_unsure_kind(tmp_path):
    db = _db(tmp_path)
    _answers(db, [(i, "glucose_rise", "09:00", "Glucose rise to 8.0", "Not sure", "")
                  for i in range(1, 5)])
    lines = day_tags.patterns(db)["lines"]
    assert any("still \"not sure\"" in ln for ln in lines)


def test_learned_choices_put_your_own_answers_first(tmp_path):
    db = _db(tmp_path)
    _answers(db, [
        (1, "stress", "09:00", "", "Social", ""),
        (2, "stress", "09:00", "", "Social", ""),
        (3, "stress", "10:00", "", "", "On PC"),
        (4, "stress", "11:00", "", "", "On PC"),
        (5, "stress", "12:00", "", "", "One-off thing"),
    ])
    out = day_tags.learned_choices(db, dr.CHOICES)
    stress = out["stress"]
    assert stress[0] == "Social"           # most-picked chip first
    assert "On PC" in stress               # a twice-typed note becomes a chip
    assert "One-off thing" not in stress   # a single note does not
    assert stress[-1] == "Not sure"        # always last
    assert set(dr.CHOICES["stress"]) <= set(stress)   # nothing is lost
    # Kinds with no history keep their built-in order.
    assert out["wake"] == dr.CHOICES["wake"]


def test_moment_chips_come_from_learned_choices(tmp_path, monkeypatch):
    db = _db(tmp_path)
    monkeypatch.setattr(day_tags, "_MIN_NOTE_USES", 1)
    _answers(db, [(40, "stress", "08:00", "", "", "At Cinema")])
    data = dr.load_range(db, "2026-01-15", "2026-01-15")
    assert "At Cinema" in data["choices"]["stress"]


# ------------------------------------------------- the glucose data fix

def _glucose_rows(db, day, mmol_by_minute, lead_days=2):
    """Write a day's readings, plus ``lead_days`` of flat 6.0 before it so the
    sensor session does not start inside the day under test (which would mark
    every reading ``early_sensor`` and drop the day for low coverage)."""
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE IF NOT EXISTS glucose_readings (time TEXT, source TEXT, mg_dl REAL, "
                "trend TEXT, device TEXT, sensor_id TEXT, record_type TEXT)")

    def put(stamp, mmol):
        con.execute("INSERT INTO glucose_readings VALUES (?,?,?,?,?,?,?)",
                    (stamp, "nightscout", mmol * 18.0182, None, "d", "s1", "cgm"))

    for d in range(lead_days, 0, -1):
        prev = (datetime.fromisoformat(day) - timedelta(days=d)).date().isoformat()
        for h in range(24):
            for m in (0, 15, 30, 45):
                put(f"{prev}T{h:02d}:{m:02d}:00Z", 6.0)
    for hm, mmol in mmol_by_minute:
        put(f"{day}T{hm}:00Z", mmol)
    con.commit()
    con.close()


def test_a_sensor_pressure_answer_excludes_those_readings(tmp_path):
    day = (datetime.now().date() - timedelta(days=2)).isoformat()
    db = _db(tmp_path)
    # A flat day at 6.0 with a 30-min dip to 3.2 in the afternoon (so the
    # overnight compression-low detector does not claim it).
    rows = []
    t = pd.Timestamp(f"{day}T00:00")
    while t < pd.Timestamp(f"{day}T23:55"):
        dip = pd.Timestamp(f"{day}T14:00") <= t <= pd.Timestamp(f"{day}T14:30")
        rows.append((t.strftime("%H:%M"), 3.2 if dip else 6.0))
        t += pd.Timedelta(minutes=5)
    _glucose_rows(db, day, rows)

    before = glucose.daily_metrics(db, day, day)[day]
    assert before["glucose_below_pct"] > 0
    assert before["glucose_user_artefacts"] == 0

    dr.save_answer(db, day, "glucose_low-1400", kind="glucose_low", moment_time="14:00",
                   label="Glucose low 3.2", choice="Lying on the sensor")

    anchors = day_tags.artefact_anchors(db, day, day)
    assert len(anchors) == 1 and anchors[0].strftime("%H:%M") == "14:00"
    after = glucose.daily_metrics(db, day, day)[day]
    assert after["glucose_user_artefacts"] > 0
    assert after["glucose_below_pct"] == 0          # the dip no longer counts
    assert after["glucose_min_mmol"] == 6.0
    # ...and the day's recap says so, so the user can see the answer did work.
    text = " ".join(x["text"] for x in dr.review_day(db, day)["recap"]["summary"])
    assert "sensor pressure left out" in text


def test_the_excluded_stretch_is_the_low_itself_not_a_flat_hour(tmp_path):
    """A 20-minute low must not cost an hour of the day's coverage: six of
    those answers in a day used to push it under the 50% coverage gate."""
    from garmin_insights.insights import glucose as g

    day = (datetime.now().date() - timedelta(days=2)).isoformat()
    db = _db(tmp_path)
    rows = []
    t = pd.Timestamp(f"{day}T00:00")
    while t < pd.Timestamp(f"{day}T23:55"):
        dip = pd.Timestamp(f"{day}T14:00") <= t < pd.Timestamp(f"{day}T14:20")
        rows.append((t.strftime("%H:%M"), 3.2 if dip else 6.0))
        t += pd.Timedelta(minutes=5)
    _glucose_rows(db, day, rows)
    dr.save_answer(db, day, "glucose_low-1400", kind="glucose_low", moment_time="14:00",
                   label="Glucose low 3.2", choice="Lying on the sensor")

    df = g.load_flagged(db, day, day)
    same_day = df["local"].dt.strftime("%Y-%m-%d") == day
    flagged = df.loc[same_day & df["user_artefact"].astype(bool), "local"]
    # The 20-minute low plus a 10-minute shoulder each side, not 60 minutes.
    span = (flagged.max() - flagged.min()).total_seconds() / 60
    assert 20 <= span <= 40, span
    assert flagged.min().strftime("%H:%M") >= "13:50"
    assert flagged.max().strftime("%H:%M") <= "14:30"
    assert g.daily_metrics(db, day, day)[day]["glucose_below_pct"] == 0


def test_a_felt_fine_answer_changes_no_numbers(tmp_path):
    day = (datetime.now().date() - timedelta(days=2)).isoformat()
    db = _db(tmp_path)
    _glucose_rows(db, day, [(f"{h:02d}:{m:02d}", 3.5 if h == 14 else 6.0)
                            for h in range(24) for m in (0, 15, 30, 45)])
    dr.save_answer(db, day, "glucose_low-1400", kind="glucose_low", moment_time="14:00",
                   label="Glucose low 3.5", choice="Felt fine")
    assert day_tags.artefact_anchors(db, day, day) == []
    assert glucose.daily_metrics(db, day, day)[day]["glucose_below_pct"] > 0


def test_a_rise_answered_ate_something_offers_to_log_the_meal(tmp_path):
    """The bridge from My Day into the food log."""
    import pandas as pd
    from garmin_insights.insights import meals as meals_mod

    day = (datetime.now().date() - timedelta(days=2)).isoformat()
    db = _db(tmp_path)
    rows = []
    t = pd.Timestamp(f"{day}T00:00")
    while t < pd.Timestamp(f"{day}T23:55"):
        # Flat 5.0, climbing to 9.0 from 13:00 and back down by 15:30.
        if t < pd.Timestamp(f"{day}T13:00"):
            v = 5.0
        elif t <= pd.Timestamp(f"{day}T14:00"):
            v = 5.0 + 4.0 * (t - pd.Timestamp(f"{day}T13:00")).total_seconds() / 3600
        elif t <= pd.Timestamp(f"{day}T15:30"):
            v = 9.0 - 4.0 * (t - pd.Timestamp(f"{day}T14:00")).total_seconds() / 5400
        else:
            v = 5.0
        rows.append((t.strftime("%H:%M"), round(v, 2)))
        t += pd.Timedelta(minutes=5)
    _glucose_rows(db, day, rows)

    rise = next(m for m in dr.review_day(db, day)["moments"] if m["kind"] == "glucose_rise")
    # A prefill time is offered ten minutes before the climb, but no button
    # until the user says they ate.
    assert rise["meal_at"] == f"{day}T12:50"
    assert "can_log_meal" not in rise

    dr.save_answer(db, day, rise["key"], kind="glucose_rise", moment_time=rise["time"],
                   label=rise["label"], choice="Ate something")
    rise = next(m for m in dr.review_day(db, day)["moments"] if m["kind"] == "glucose_rise")
    assert rise["can_log_meal"] is True and rise["answer"]["tag"] == "food"

    # "Not sure" explains nothing, so nothing to log.
    dr.save_answer(db, day, rise["key"], kind="glucose_rise", moment_time=rise["time"],
                   label=rise["label"], choice="Not sure")
    rise = next(m for m in dr.review_day(db, day)["moments"] if m["kind"] == "glucose_rise")
    assert "can_log_meal" not in rise

    # Once the meal is logged at that time the rise is attached to it: it stops
    # being a question of its own and rides on the meal row instead.
    meals_mod.save_meal(db, {"eaten_at": f"{day}T12:50", "description": "Sandwich", "carbs_g": 60})
    moments = dr.review_day(db, day)["moments"]
    assert not [m for m in moments if m["kind"] == "glucose_rise"]
    meal_row = next(m for m in moments if m["kind"] == "meal")
    assert "glucose 5.0 → 9.0" in meal_row["detail"] and "question" not in meal_row


def test_keywords_match_whole_words_not_fragments():
    # "ill" in chilli, "ate" in chocolate/late, "car" in carbs, "ok" in took
    assert day_tags.tag_for("", "Chilli for dinner") == "food"
    assert day_tags.tag_for("", "Took the bins out") == day_tags.UNKNOWN
    assert day_tags.tag_for("", "Counting carbs") == day_tags.UNKNOWN
    assert day_tags.tag_for("", "Piece of chocolate") == "food"
    assert day_tags.tag_for("", "Steak") == day_tags.UNKNOWN
    # stems and whole short words still work
    assert day_tags.tag_for("", "Walking") == "walk"
    assert day_tags.tag_for("", "Went running") == "exercise"
    assert day_tags.tag_for("", "Feeling ill") == "illness"
    assert day_tags.tag_for("", "In the car") == "driving"


def test_too_hot_or_cold_is_not_an_illness():
    assert day_tags.tag_for("Too hot / cold", "") == "hot_cold"
    assert day_tags.tag_for("", "Got a cold") == "illness"
    assert day_tags.tag_for("", "Lying on my arm") == "sensor_artefact"


def test_small_samples_show_counts_not_percentages(tmp_path):
    db = _db(tmp_path)
    _answers(db, [(0, "wake", f"0{i}:00", "Awake", c, "")
                  for i, c in enumerate(["Too hot / cold", "Too hot / cold", "Noise"], start=1)])
    lines = day_tags.patterns(db)["lines"]
    wake = next(l for l in lines if l.startswith("Night-time wakes"))
    assert "2× of 3" in wake and "%" not in wake


def test_a_rise_after_a_sensor_pressure_low_is_not_a_pattern(tmp_path):
    db = _db(tmp_path)
    _answers(db, [
        (0, "glucose_low", "02:00", "Glucose low 3.0", "Lying on the sensor", ""),
        (0, "glucose_rise", "02:30", "Glucose rise to 6.0", "Not sure", ""),
        (0, "glucose_rise", "13:00", "Glucose rise to 9.0", "Ate something", ""),
    ])
    kinds = day_tags.patterns(db)["kinds"]
    assert kinds["glucose_rise"]["n"] == 1 and kinds["glucose_low"]["n"] == 1
