""""How was my day?" — the day's notable moments, with a question on each one
the data can't explain, plus a short recap.

Moments come from the intraday series the fetcher already stores:

* ``stress``     — a run of Garmin stress ≥ 60 lasting ≥ 15 min that peaks
                   ≥ 75, outside recorded activities (exercise raises "stress");
* ``hr``         — heart rate ≥ resting + 40 bpm for ≥ 15 min with little
                   movement, outside activities (folded into a stress moment
                   it overlaps rather than asked twice);
* ``glucose_rise`` — CGM up ≥ 2 mmol/L within an hour. Explained when a meal
                   was logged from 30 min before the climb to its peak (it is
                   then attached to that meal), otherwise asked about;
* ``glucose_low`` — CGM under 3.9 mmol/L for ≥ 10 min (compression lows are
                   dropped; first-day sensor readings carry a caveat);
* ``moving``     — ≥ 30 min of brisk steps outside a recorded activity;
* ``activity`` / ``meal`` / ``sleep`` — context rows that need no question.

Answers are stored per (date, moment key) in ``day_answers`` and merged into
that day's summary as the text key ``day_answers`` so the AI sees them. A
moment's key is ``<kind>-<HHMM>``; when later data shifts a moment slightly,
an answer re-attaches to the nearest moment of the same kind within 30 min,
and an answer that matches nothing is still shown.

Times are local wall-clock (intraday rows are UTC and converted).
"""

from __future__ import annotations

import sqlite3
from datetime import date as _date
from datetime import datetime, timedelta
from typing import Any

import pandas as pd

from garmin_insights.insights import day_tags, glucose, meals
from garmin_insights.insights.overnight import _to_local_naive

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS day_answers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    date TEXT NOT NULL,
    moment_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    moment_time TEXT NOT NULL,
    label TEXT,
    choice TEXT,
    note TEXT,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (date, moment_key)
);
CREATE INDEX IF NOT EXISTS idx_day_answers_date ON day_answers (date);
"""

STRESS_ON = 60
STRESS_PEAK = 75
STRESS_MIN_MIN = 15
HR_ABOVE_REST = 40
HR_MIN_MIN = 15
RISE_MMOL = 2.0
LOW_MMOL = 3.9
LOW_MIN_MIN = 10
MOVING_STEPS_15 = 1000
WAKE_MIN = 20          # an awake spell in the night worth asking about
WAKE_MERGE_MIN = 10    # awake segments this close count as one spell
NIGHT_STRESS_UP = 8    # sleep stress above the usual (median of the last 28 nights)
NIGHT_RHR_UP = 5       # resting HR above the usual
STRAIN_RHR_UP = 4      # morning check: resting HR up by this...
STRAIN_HRV_DROP = 0.12 # ...and overnight HRV down by this fraction, together
BASELINE_NIGHTS = 28
MAX_NOTE = 500
MEAL_BEFORE_RISE_MIN = 10   # prefilled eating time for a rise with no meal logged
WAKE_TOLERANCE_MIN = 15     # a glucose moment this soon after waking still counts as "asleep"
SECOND_WAVE_MIN = 120       # a rise this long after a logged sitting is that meal's second wave
REBOUND_FROM_MMOL = 4.2     # a rise starting below this, straight after a low, is the recovery
REBOUND_WITHIN_MIN = 60
LOW_BRIDGE_MIN = 45         # dips this close together are shown as one low
LATE_MEAL_MIN_KCAL = 150    # below both of these a late "meal" is a herbal tea,
LATE_MEAL_MIN_CARBS = 15    # not a reason for a rough night
# A low during sleep cannot be answered with "how did you feel": the useful
# question is whether the arm was lain on (7 of the first 10 such answers were).
ASLEEP_LOW_QUESTION = "Were you lying on that arm?"
ASLEEP_LOW_CHOICES = ["Lying on the sensor", "Felt shaky / hungry", "Not sure"]

CHOICES = {
    "stress": ["Work", "Family", "Commute / driving", "Caffeine", "Social", "Worry", "Not sure"],
    "hr": ["Stress or anxiety", "Caffeine", "Hot shower / bath", "Unrecorded exercise", "Feeling ill", "Not sure"],
    "glucose_rise": ["Ate something", "Sugary drink", "Stress", "Exercise", "Not sure"],
    "glucose_low": ["Felt fine", "Shaky / hungry", "Tired / foggy", "Lying on the sensor"],
    "moving": ["Walk", "Housework", "Shopping", "With the kids", "Other"],
    "wake": ["Kids", "Toilet", "Too hot / cold", "Noise", "Mind racing", "Not sure"],
    "night": ["Alcohol", "Late / heavy meal", "Feeling ill", "Stress / worry", "Too warm", "Late workout", "Not sure"],
    "recovery": ["Fine", "Run down", "Getting ill", "Hungover", "Sore from training"],
}
QUESTIONS = {
    "stress": "What was going on?",
    "hr": "What was happening?",
    "glucose_rise": "Did you eat or drink something?",
    "glucose_low": "How did you feel?",
    "moving": "What were you doing?",
    "wake": "What woke you?",
    "night": "What might explain it?",
    "recovery": "How are you feeling?",
}
# Garmin lifestyle-log behaviours that explain a rough night (logged the day before).
LIFESTYLE_CAUSES = {
    "Alcohol": "alcohol", "Late Meals": "late meal", "Heavy Meals": "heavy meal",
    "Late Caffeine": "late caffeine", "Illness": "illness",
}


# ------------------------------------------------------------------ storage

def _conn(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_SQL)
    return conn


def save_answer(db_path: str, day: str, moment_key: str, *, kind: str, moment_time: str,
                label: str = "", choice: str = "", note: str = "") -> bool:
    """Upsert one answer. Both ``choice`` and ``note`` empty deletes it.
    Returns True when an answer is stored afterwards."""
    _date.fromisoformat(day)
    datetime.strptime(moment_time, "%H:%M")
    if not moment_key or len(moment_key) > 40:
        raise ValueError("moment_key is required")
    choice = " ".join(str(choice or "").split())[:60]
    note = str(note or "").strip()[:MAX_NOTE]
    label = " ".join(str(label or "").split())[:120]
    conn = _conn(db_path)
    try:
        if not choice and not note:
            conn.execute("DELETE FROM day_answers WHERE date = ? AND moment_key = ?", (day, moment_key))
            conn.commit()
            return False
        conn.execute(
            "INSERT INTO day_answers (date, moment_key, kind, moment_time, label, choice, note) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(date, moment_key) DO UPDATE SET "
            "kind = excluded.kind, moment_time = excluded.moment_time, label = excluded.label, "
            "choice = excluded.choice, note = excluded.note, updated_at = CURRENT_TIMESTAMP",
            (day, moment_key, kind, moment_time, label, choice, note),
        )
        conn.commit()
        return True
    finally:
        conn.close()


def get_answers(db_path: str, start: str, end: str) -> list[dict[str, Any]]:
    conn = _conn(db_path)
    try:
        rows = conn.execute(
            "SELECT date, moment_key, kind, moment_time, label, choice, note FROM day_answers "
            "WHERE date >= ? AND date <= ? ORDER BY date, moment_time",
            (start, end),
        ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def _answer_text(a: dict[str, Any]) -> str:
    what = " — ".join(x for x in (a.get("choice"), a.get("note")) if x)
    return f"{a['moment_time']} {a.get('label') or a['kind']}: {what}"


def daily_answers(db_path: str, start: str, end: str) -> dict[str, str]:
    """``{date: "08:36 Stress peak 89: Work — school run; …"}`` for the daily summary."""
    out: dict[str, list[str]] = {}
    for a in get_answers(db_path, start, end):
        out.setdefault(a["date"], []).append(_answer_text(a))
    return {d: "; ".join(v) for d, v in out.items()}


# ------------------------------------------------------------------ loading

def _utc_bounds(start: str, end: str) -> tuple[str, str]:
    lo = (datetime.fromisoformat(start) - timedelta(days=1)).strftime("%Y-%m-%d")
    hi = (datetime.fromisoformat(end) + timedelta(days=2)).strftime("%Y-%m-%d")
    return lo, hi


def _intraday(db_path: str, table: str, col: str, start: str, end: str) -> pd.Series:
    lo, hi = _utc_bounds(start, end)
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            df = pd.read_sql_query(
                f"SELECT time, {col} AS v FROM {table} WHERE time >= ? AND time < ? AND {col} IS NOT NULL",
                conn, params=(lo, hi),
            )
        finally:
            conn.close()
    except Exception:
        return pd.Series(dtype=float)
    if df.empty:
        return pd.Series(dtype=float)
    ts = pd.to_datetime(df["time"], format="ISO8601", utc=True, errors="coerce")
    ok = ts.notna()
    s = pd.Series(pd.to_numeric(df.loc[ok, "v"], errors="coerce").to_numpy(),
                  index=_to_local_naive(pd.DatetimeIndex(ts[ok])))
    return s.groupby(level=0).max().sort_index().dropna()


def _activities(db_path: str, start: str, end: str) -> list[dict[str, Any]]:
    lo, hi = _utc_bounds(start, end)
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            df = pd.read_sql_query(
                "SELECT time, activity_name, activity_type, elapsed_duration, average_hr, distance, calories "
                "FROM activity_summary WHERE time >= ? AND time < ? ORDER BY time",
                conn, params=(lo, hi),
            )
        finally:
            conn.close()
    except Exception:
        return []
    if df.empty:
        return []
    starts = _to_local_naive(pd.DatetimeIndex(pd.to_datetime(df["time"], format="ISO8601", utc=True)))
    out = []
    for st, (_, r) in zip(starts, df.iterrows()):
        dur = float(r["elapsed_duration"] or 0)
        out.append({
            "start": st, "end": st + pd.Timedelta(seconds=dur),
            "name": r["activity_name"] or str(r["activity_type"] or "Activity").replace("_", " ").title(),
            "type": r["activity_type"] or "",
            "minutes": round(dur / 60),
            "avg_hr": None if pd.isna(r["average_hr"]) else int(r["average_hr"]),
            "km": None if pd.isna(r["distance"]) or not r["distance"] else round(float(r["distance"]) / 1000, 1),
        })
    return out


def _glucose_frame(db_path: str, start: str, end: str) -> pd.DataFrame:
    # Two days of lead-in so the sensor-session start (first-day caveat) is known.
    s = datetime.fromisoformat(start) - timedelta(days=2)
    e = datetime.fromisoformat(end) + timedelta(days=2)
    df = glucose.load_readings(db_path, s, e)
    if df.empty:
        return df
    df = glucose.flag_quality(df)
    return glucose.apply_user_artefacts(
        df, day_tags.artefact_anchors(db_path, s.strftime("%Y-%m-%d"), e.strftime("%Y-%m-%d")))


def _sleep_nights(db_path: str, start: str, end: str) -> pd.DataFrame:
    """One row per night (keyed by wake-up date) with the usual values from
    the previous ``BASELINE_NIGHTS`` nights, for [start, end]."""
    lo = (datetime.fromisoformat(start) - timedelta(days=BASELINE_NIGHTS + 14)).strftime("%Y-%m-%d")
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            df = pd.read_sql_query(
                "SELECT date, sleep_time_seconds AS secs, sleep_score AS score, avg_sleep_stress AS st, "
                "resting_heart_rate AS rhr, avg_overnight_hrv AS hrv, sleep_start, sleep_end "
                "FROM sleep_summary WHERE date >= ? AND date <= ? ORDER BY date",
                conn, params=(lo, end),
            )
        finally:
            conn.close()
    except Exception:
        return pd.DataFrame()
    if df.empty:
        return df
    df = df.drop_duplicates("date", keep="last").set_index("date")
    for col in ("secs", "score", "st", "rhr", "hrv"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
        df["usual_" + col] = df[col].shift(1).rolling(BASELINE_NIGHTS, min_periods=7).median()
    for col in ("sleep_start", "sleep_end"):
        ts = pd.to_datetime(df[col], format="ISO8601", utc=True, errors="coerce")
        df[col] = _to_local_naive(pd.DatetimeIndex(ts)) if ts.notna().any() else pd.NaT
    return df


def _awake_segments(db_path: str, start: str, end: str) -> list[tuple[pd.Timestamp, float]]:
    lo, hi = _utc_bounds(start, end)
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            df = pd.read_sql_query(
                "SELECT time, stage_seconds FROM sleep_intraday WHERE stage_level = 3 AND time >= ? AND time < ?",
                conn, params=(lo, hi),
            )
        finally:
            conn.close()
    except Exception:
        return []
    if df.empty:
        return []
    ts = _to_local_naive(pd.DatetimeIndex(pd.to_datetime(df["time"], format="ISO8601", utc=True)))
    return sorted(zip(ts, pd.to_numeric(df["stage_seconds"], errors="coerce").fillna(0) / 60))


def _lifestyle(db_path: str, start: str, end: str) -> dict[str, set[str]]:
    lo = (datetime.fromisoformat(start) - timedelta(days=1)).strftime("%Y-%m-%d")
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            rows = conn.execute(
                "SELECT date, behavior FROM lifestyle_journal WHERE status = 1 AND date >= ? AND date <= ?",
                (lo, end),
            ).fetchall()
        finally:
            conn.close()
    except Exception:
        return {}
    out: dict[str, set[str]] = {}
    for d, b in rows:
        out.setdefault(d, set()).add(str(b).strip())
    return out


def load_range(db_path: str, start: str, end: str) -> dict[str, Any]:
    """Every series the detector needs for [start, end], loaded once."""
    return {
        "stress": _intraday(db_path, "stress_intraday", "stress_level", start, end),
        "hr": _intraday(db_path, "heart_rate_intraday", "heart_rate", start, end),
        "bb": _intraday(db_path, "body_battery_intraday", "body_battery_level", start, end),
        "steps": meals._steps_series(db_path, start, end),
        "glucose": _glucose_frame(db_path, start, end),
        "activities": _activities(db_path, start, end),
        # One day of lead-in: last night's dinner belongs to the day before,
        # and the "late meal" check for a rough night needs to see it.
        "meals": meals.get_meals(
            db_path, (datetime.fromisoformat(start) - timedelta(days=1)).strftime("%Y-%m-%d"), end),
        "sleep": _sleep_nights(db_path, start, end),
        "awake": _awake_segments(db_path, start, end),
        "lifestyle": _lifestyle(db_path, start, end),
        # Chip order learned from the user's own past answers (their most-used
        # cause first, recurring notes promoted to chips of their own).
        "choices": day_tags.learned_choices(db_path, CHOICES),
    }


# ------------------------------------------------------------------ detection

def _day_slice(s: pd.Series, day: str) -> pd.Series:
    if s is None or s.empty:
        return pd.Series(dtype=float)
    t0 = pd.Timestamp(day)
    return s[(s.index >= t0) & (s.index < t0 + pd.Timedelta(days=1))]


def _in_activity(t: pd.Timestamp, acts: list[dict[str, Any]], pad_after_min: int = 15) -> bool:
    return any(a["start"] - pd.Timedelta(minutes=5) <= t <= a["end"] + pd.Timedelta(minutes=pad_after_min)
               for a in acts)


def _activity_mask(index: pd.Index, acts: list[dict[str, Any]], pad_after_min: int = 15):
    """Vectorised ``_in_activity`` for a whole DatetimeIndex (a month of
    readings × every activity was the calendar's hot loop)."""
    import numpy as np

    hit = np.zeros(len(index), dtype=bool)
    if len(index) == 0:
        return hit
    for a in acts:
        lo, hi = a["start"] - pd.Timedelta(minutes=5), a["end"] + pd.Timedelta(minutes=pad_after_min)
        if hi < index[0] or lo > index[-1]:
            continue
        hit |= np.asarray((index >= lo) & (index <= hi))
    return hit


def _asleep_mask(index: pd.Index, day: str, data: dict[str, Any], pad_end_min: int = 0):
    """True while asleep — last night and tonight. Night-time stress and HR are
    judged as a whole by the restless-night check instead. ``pad_end_min``
    stretches each night past the recorded wake time (the watch and the
    glucose curve do not agree to the minute)."""
    import numpy as np

    hit = np.zeros(len(index), dtype=bool)
    sl = data.get("sleep")
    if sl is None or sl.empty or len(index) == 0:
        return hit
    nxt = (datetime.fromisoformat(day) + timedelta(days=1)).strftime("%Y-%m-%d")
    for d in (day, nxt):
        if d in sl.index and pd.notna(sl.loc[d, "sleep_start"]) and pd.notna(sl.loc[d, "sleep_end"]):
            hit |= np.asarray((index >= sl.loc[d, "sleep_start"])
                              & (index <= sl.loc[d, "sleep_end"] + pd.Timedelta(minutes=pad_end_min)))
    return hit


def _runs(mask: pd.Series, max_gap_min: float) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
    """Contiguous True runs in a time-indexed boolean Series, bridging gaps."""
    idx = mask.index[mask.to_numpy()]
    if len(idx) == 0:
        return []
    runs = []
    a = b = idx[0]
    for t in idx[1:]:
        if (t - b) <= pd.Timedelta(minutes=max_gap_min):
            b = t
        else:
            runs.append((a, b))
            a = b = t
    runs.append((a, b))
    return runs


def _hm(t: pd.Timestamp) -> str:
    return t.strftime("%H:%M")


def _duration_text(minutes: float) -> str:
    m = int(round(minutes))
    return f"{m} min" if m < 60 else f"{m // 60} h {m % 60:02d} min"


def _bb_at(bb: pd.Series, t: pd.Timestamp) -> float | None:
    if bb.empty:
        return None
    before = bb[bb.index <= t + pd.Timedelta(minutes=3)]
    return None if before.empty else float(before.iloc[-1])


def _recent_meal(meal_list: list[dict[str, Any]], t: pd.Timestamp, before_min: int) -> dict[str, Any] | None:
    best = None
    for m in meal_list:
        mt = pd.Timestamp(m["eaten_at"])
        if t - pd.Timedelta(minutes=before_min) <= mt <= t:
            best = m
    return best


def _short(desc: str, n: int = 48) -> str:
    desc = " ".join(str(desc or "").split())
    return desc if len(desc) <= n else desc[: n - 1].rstrip(" ,") + "…"


def _stress_moments(day: str, data: dict[str, Any]) -> list[dict[str, Any]]:
    s = _day_slice(data["stress"], day)
    s = s[s >= 0]  # -1 / -2 = no reading / too much motion
    if s.empty:
        return []
    acts = data["activities"]
    s = s[~_activity_mask(s.index, acts) & ~_asleep_mask(s.index, day, data)]
    out = []
    for a, b in _runs(s >= STRESS_ON, max_gap_min=9):
        seg = s[(s.index >= a) & (s.index <= b)]
        dur = (b - a).total_seconds() / 60 + 3
        peak = float(seg.max())
        if dur < STRESS_MIN_MIN or peak < STRESS_PEAK:
            continue
        bb0, bb1 = _bb_at(data["bb"], a - pd.Timedelta(minutes=3)), _bb_at(data["bb"], b)
        ctx = []
        meal = _recent_meal(data["meals"], a, 60)
        if meal:
            ctx.append(f"{int((a - pd.Timestamp(meal['eaten_at'])).total_seconds() // 60)} min after {_short(meal['description'], 32)}")
        steps = _day_slice(data["steps"], day)
        win = steps[(steps.index >= a.floor("15min")) & (steps.index <= b)] if not steps.empty else steps
        if not win.empty:
            ctx.append("sitting still" if win.sum() < 150 * max(1, len(win)) else f"{int(win.sum()):,} steps")
        if bb0 is not None and bb1 is not None and bb0 - bb1 >= 3:
            ctx.append(f"Body Battery {int(bb0)} → {int(bb1)}")
        out.append({
            "kind": "stress", "start": a, "end": b, "icon": "bolt", "tone": "bad",
            "title": f"Stress {int(peak)} for {_duration_text(dur)}",
            "label": f"Stress peak {int(peak)}",
            "detail": " · ".join(ctx) or "No activity recorded",
            "peak": peak, "minutes": round(dur),
            "series": [[_hm(t), int(v)] for t, v in s[(s.index >= a - pd.Timedelta(minutes=30)) & (s.index <= b + pd.Timedelta(minutes=30))].items()],
        })
    return out


def _hr_moments(day: str, data: dict[str, Any], resting_hr: float | None) -> list[dict[str, Any]]:
    hr = _day_slice(data["hr"], day)
    if hr.empty or not resting_hr:
        return []
    acts = data["activities"]
    steps = data["steps"]
    hr = hr[~_activity_mask(hr.index, acts) & ~_asleep_mask(hr.index, day, data)]
    out = []
    for a, b in _runs(hr >= resting_hr + HR_ABOVE_REST, max_gap_min=6):
        dur = (b - a).total_seconds() / 60 + 2
        if dur < HR_MIN_MIN:
            continue
        win = steps[(steps.index >= a.floor("15min")) & (steps.index <= b)] if not steps.empty else steps
        per15 = float(win.mean()) if not win.empty else 0.0
        if per15 >= 500:  # walking explains it
            continue
        seg = hr[(hr.index >= a) & (hr.index <= b)]
        out.append({
            "kind": "hr", "start": a, "end": b, "icon": "heartbeat", "tone": "bad",
            "title": f"Heart rate {int(seg.max())} bpm while still",
            "label": f"Heart rate {int(seg.max())}",
            "detail": f"{_duration_text(dur)} at ≥ {int(resting_hr + HR_ABOVE_REST)} bpm (resting {int(resting_hr)}) · little movement",
            "minutes": round(dur),
        })
    return out


def _glucose_curve(day: str, data: dict[str, Any], keep_artefacts: bool = False,
                   ) -> tuple[pd.Series, pd.Series]:
    """5-min median curve for the day (sensor-pressure lows dropped, detected
    or user-flagged) and a matching ``early`` flag (first sensor day).
    ``keep_artefacts`` leaves those lows in — the curve as the sensor drew it,
    used to keep them on the timeline as explained moments."""
    g = data["glucose"]
    if g is None or g.empty:
        return pd.Series(dtype=float), pd.Series(dtype=bool)
    if not keep_artefacts:
        g = g[~g["compression_low"].astype(bool)]
        if "user_artefact" in g:
            g = g[~g["user_artefact"].astype(bool)]
    t0 = pd.Timestamp(day)
    g = g[(g["local"] >= t0 - pd.Timedelta(hours=1)) & (g["local"] < t0 + pd.Timedelta(days=1))]
    if g.empty:
        return pd.Series(dtype=float), pd.Series(dtype=bool)
    idx = pd.DatetimeIndex(g["local"])
    curve = pd.Series(g["mmol"].to_numpy(), index=idx).resample("5min").median().dropna()
    early = pd.Series(g["early_sensor"].astype(bool).to_numpy(), index=idx).resample("5min").max()
    return curve, early.reindex(curve.index).fillna(False).astype(bool)


def _artefact_buckets(day: str, data: dict[str, Any], col: str) -> pd.DatetimeIndex:
    """The 5-minute buckets of ``day`` holding a reading flagged in ``col``
    (``user_artefact`` or ``compression_low``)."""
    g = data["glucose"]
    if g is None or g.empty or col not in g:
        return pd.DatetimeIndex([])
    t0 = pd.Timestamp(day)
    g = g[g[col].astype(bool) & (g["local"] >= t0 - pd.Timedelta(hours=1))
          & (g["local"] < t0 + pd.Timedelta(days=1))]
    return pd.DatetimeIndex(g["local"].dt.floor("5min").unique())


def _rises(curve: pd.Series) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
    """(lowest point before the climb, peak) for every rise of RISE_MMOL or more."""
    out = []
    roll_min = curve.rolling("60min").min()
    for a, b in _runs((curve - roll_min) >= RISE_MMOL, max_gap_min=15):
        seg = curve[(curve.index >= a) & (curve.index <= b + pd.Timedelta(minutes=30))]
        base_win = curve[(curve.index >= a - pd.Timedelta(minutes=60)) & (curve.index <= a)]
        # The last low point before the climb (a flat baseline has many).
        out.append((base_win[base_win <= base_win.min() + 1e-9].index[-1], seg.idxmax()))
    return out


def _sitting_before(meal_list: list[dict[str, Any]], t: pd.Timestamp, within_min: int) -> dict[str, Any] | None:
    """The latest logged row eaten in the ``within_min`` before ``t``."""
    best = None
    for m in meal_list:
        mt = pd.Timestamp(m["eaten_at"])
        if t - pd.Timedelta(minutes=within_min) <= mt <= t and (best is None or mt > pd.Timestamp(best["eaten_at"])):
            best = m
    return best


def _glucose_moments(day: str, data: dict[str, Any]) -> list[dict[str, Any]]:
    curve, early = _glucose_curve(day, data)
    if curve.empty:
        return []
    t0 = pd.Timestamp(day)
    out = []
    acts, meal_list = data["activities"], data["meals"]
    said = _artefact_buckets(day, data, "user_artefact")
    auto = _artefact_buckets(day, data, "compression_low")
    art = said.union(auto)
    raw = _glucose_curve(day, data, keep_artefacts=True)[0] if len(art) else curve

    def rise_item(base_t, peak_t, lo, hi):
        return {
            "kind": "glucose_rise", "start": base_t, "end": peak_t, "icon": "droplet", "tone": "warn",
            "title": f"Glucose {lo:.1f} → {hi:.1f}",
            "label": f"Glucose rise to {hi:.1f}",
            "detail": f"Up {hi - lo:.1f} mmol/L in {_duration_text((peak_t - base_t).total_seconds() / 60)}",
            "rise": round(hi - lo, 1), "peak": round(hi, 1),
            "early_sensor": bool(early.get(peak_t, False)),
        }

    # Rises: value minus the lowest point in the hour before.
    clean_peaks = []
    for base_t, peak_t in _rises(curve):
        if peak_t < t0:
            continue
        clean_peaks.append(peak_t)
        lo, hi = float(curve[base_t]), float(curve[peak_t])
        meal = next((m for m in meal_list
                     if base_t - pd.Timedelta(minutes=30) <= pd.Timestamp(m["eaten_at"]) <= peak_t), None)
        item = rise_item(base_t, peak_t, lo, hi)
        before = curve[(curve.index >= base_t - pd.Timedelta(minutes=REBOUND_WITHIN_MIN)) & (curve.index <= base_t)]
        if _asleep_mask(pd.DatetimeIndex([base_t, peak_t]), day, data, WAKE_TOLERANCE_MIN).all():
            # Asleep for the whole climb: there is no answer to give, and
            # overnight rises were the biggest source of "Not sure".
            item["explained_by"] = "asleep"
            item["tone"] = "neutral"
            item["detail"] += " · while asleep"
        elif meal:
            item["meal_id"] = meal["id"]
        elif lo < REBOUND_FROM_MMOL and float(before.min()) < LOW_MMOL:
            # Climbing back out of a low is the low ending, not a new event.
            item["explained_by"] = "rebound"
            item["tone"] = "neutral"
            item["detail"] += " · coming back up from a low"
        else:
            # Nothing logged for this rise: offer to log one, timed just
            # before the climb started (where the detector looks for it).
            eaten = max(base_t - pd.Timedelta(minutes=MEAL_BEFORE_RISE_MIN), t0)
            item["meal_at"] = eaten.strftime("%Y-%m-%dT%H:%M")
            if _in_activity(peak_t, acts, pad_after_min=0):
                item["explained_by"] = "activity"
            else:
                # A meal in the two hours before may still be arriving (fat
                # and protein slow it down). Said, not assumed: two of the
                # first three such rises turned out to be something eaten.
                earlier = _sitting_before(meal_list, base_t, SECOND_WAVE_MIN)
                if earlier:
                    mins = (base_t - pd.Timestamp(earlier["eaten_at"])).total_seconds() / 60
                    item["second_wave_of"] = earlier["id"]
                    item["detail"] += (f" · {_duration_text(mins)} after {_short(earlier['description'], 32)}"
                                       " — may be that meal still arriving")
        out.append(item)

    # Lows are found on the curve as the sensor drew it, so a moment keeps its
    # time (and its answer) whatever is later excluded from the numbers. A low
    # whose readings are ALL flagged as sensor pressure — by the user or by the
    # detector — is shown as explained; without this an answered low vanished
    # from the day along with its answer and the way to undo it.
    pressure: list[tuple[pd.Timestamp, pd.Timestamp]] = []
    for a, b in _runs(raw < LOW_MMOL, max_gap_min=LOW_BRIDGE_MIN):
        if b < t0:
            continue
        seg = raw[(raw.index >= a) & (raw.index <= b)]
        dur = (b - a).total_seconds() / 60 + 5
        if dur < LOW_MIN_MIN:
            continue
        low_idx = seg.index[seg.to_numpy() < LOW_MMOL]
        flagged = low_idx.isin(art)
        if len(low_idx) and flagged.all():
            pressure.append((a, b))
            item = {
                "kind": "glucose_low", "start": a, "end": b, "icon": "arrow-down", "tone": "neutral",
                "title": f"Glucose down to {float(seg.min()):.1f} — sensor pressure",
                "label": f"Glucose low {float(seg.min()):.1f}",
                "low": round(float(seg.min()), 1), "early_sensor": False, "sensor_pressure": True,
            }
            if low_idx.isin(said).any():
                # Still asked, so the answer shows and can be changed.
                item["detail"] = "Left out of the day's glucose numbers because you said the sensor was lain on"
            else:
                item["explained_by"] = "compression"
                item["detail"] = ("A fast overnight drop and recovery — the sensor being lain on. "
                                  "Left out of the day's glucose numbers")
            out.append(item)
            continue
        # What still counts: the part no flag covers.
        if flagged.any():
            pressure.append((a, b))
        counted = seg[~seg.index.isin(art)] if flagged.any() else seg
        low = float(counted.min())
        ctx = []
        if _in_activity(a, acts, pad_after_min=30):
            ctx.append("during or just after activity")
        meal = _recent_meal(meal_list, a, 240)
        if meal:
            mins = (a - pd.Timestamp(meal["eaten_at"])).total_seconds() / 60
            ctx.append(f"{_duration_text(mins)} after {_short(meal['description'], 32)}"
                       + (" (post-meal dip)" if 90 <= mins <= 240 else ""))
        is_early = bool(early[(early.index >= a) & (early.index <= b)].any())
        if is_early:
            ctx.append("sensor's first day — readings can run low")
        asleep = bool(_asleep_mask(pd.DatetimeIndex([a]), day, data, WAKE_TOLERANCE_MIN).all())
        if asleep:
            ctx.append("while asleep")
        if flagged.any():
            ctx.append(f"the sharpest part ({_duration_text(int(flagged.sum()) * 5)}) looks like "
                       "sensor pressure and is already left out")
        out.append({
            "kind": "glucose_low", "start": a, "end": b, "icon": "arrow-down", "tone": "bad",
            "title": f"Glucose down to {low:.1f}",
            "label": f"Glucose low {low:.1f}",
            "detail": " · ".join(ctx) or f"{_duration_text(dur)} under {LOW_MMOL}",
            "low": round(low, 1), "early_sensor": is_early,
            **({"explained_by": "activity"} if _in_activity(a, acts, pad_after_min=30) and not is_early else {}),
            **({"question": ASLEEP_LOW_QUESTION, "choices": ASLEEP_LOW_CHOICES} if asleep else {}),
            **({"pressure_part": True} if flagged.any() else {}),
        })

    # The climb back out of a pressure low is not a rise either: one entry
    # per low (the biggest), not one per wobble.
    if pressure:
        rebounds: dict[int, tuple[pd.Timestamp, pd.Timestamp]] = {}
        for base_t, peak_t in _rises(raw):
            if peak_t < t0 or any(abs((peak_t - p).total_seconds()) <= 30 * 60 for p in clean_peaks):
                continue
            k = next((i for i, (a, b) in enumerate(pressure)
                      if a - pd.Timedelta(minutes=10) <= base_t <= b + pd.Timedelta(minutes=10)), None)
            if k is None:
                continue
            if k not in rebounds or raw[peak_t] - raw[base_t] > raw[rebounds[k][1]] - raw[rebounds[k][0]]:
                rebounds[k] = (base_t, peak_t)
        for base_t, peak_t in rebounds.values():
            item = rise_item(base_t, peak_t, float(raw[base_t]), float(raw[peak_t]))
            item["explained_by"] = "sensor"
            item["tone"] = "neutral"
            item["detail"] += " · the reading recovering after sensor pressure"
            out.append(item)
    return out


def _moving_moments(day: str, data: dict[str, Any]) -> list[dict[str, Any]]:
    steps = _day_slice(data["steps"], day)
    if steps.empty:
        return []
    acts = data["activities"]
    busy = pd.Series((steps.to_numpy() >= MOVING_STEPS_15) & ~_activity_mask(steps.index, acts, 0),
                     index=steps.index)
    out = []
    for a, b in _runs(busy, max_gap_min=15):
        mins = (b - a).total_seconds() / 60 + 15
        if mins < 30:
            continue
        total = int(steps[(steps.index >= a) & (steps.index <= b)].sum())
        out.append({
            "kind": "moving", "start": a, "end": b + pd.Timedelta(minutes=15), "icon": "walk", "tone": "good",
            "title": f"On your feet for {_duration_text(mins)}",
            "label": "Unrecorded movement",
            "detail": f"{total:,} steps, not recorded as an activity",
        })
    return out


def _night(day: str, data: dict[str, Any]) -> dict[str, Any] | None:
    sl = data.get("sleep")
    if sl is None or sl.empty or day not in sl.index:
        return None
    row = sl.loc[day]
    if pd.isna(row["sleep_start"]) or pd.isna(row["sleep_end"]):
        return None
    return row


def _usual_text(name: str, v: float, usual: float) -> str:
    return f"{name} {int(round(v))} (usually {int(round(usual))})"


def _night_causes(day: str, data: dict[str, Any], row) -> list[str]:
    """What the logs say about the evening before: Garmin lifestyle logging,
    a meal or a workout close to bedtime."""
    prev = (datetime.fromisoformat(day) - timedelta(days=1)).strftime("%Y-%m-%d")
    logged = data.get("lifestyle", {}).get(prev, set())
    causes = [c for b, c in LIFESTYLE_CAUSES.items() if b in logged]
    if "Illness" in data.get("lifestyle", {}).get(day, set()) and "illness" not in causes:
        causes.append("illness")
    bed = row["sleep_start"]
    def substantial(m):
        kcal, carbs = m.get("kcal"), m.get("carbs_g")
        if kcal is None and carbs is None:
            return True  # nothing known about it: assume a meal
        return (kcal or 0) >= LATE_MEAL_MIN_KCAL or (carbs or 0) >= LATE_MEAL_MIN_CARBS

    if "late meal" not in causes and any(
            bed - pd.Timedelta(hours=2.5) <= pd.Timestamp(m["eaten_at"]) <= bed and substantial(m)
            for m in data["meals"]):
        causes.append("late meal")
    if any(bed - pd.Timedelta(hours=3) <= a["end"] <= bed for a in data["activities"]):
        causes.append("late workout")
    return causes


def _night_moments(day: str, data: dict[str, Any]) -> list[dict[str, Any]]:
    row = _night(day, data)
    if row is None:
        return []
    out = []
    start, end = row["sleep_start"], row["sleep_end"]

    # 1. Awake spells in the night (not the final wake-up).
    spells: list[list] = []
    for t, mins in data.get("awake", []):
        if not (start <= t < end - pd.Timedelta(minutes=WAKE_MIN)) or mins <= 0:
            continue
        t_end = t + pd.Timedelta(minutes=mins)
        if spells and t - spells[-1][1] <= pd.Timedelta(minutes=WAKE_MERGE_MIN):
            spells[-1][1] = t_end
            spells[-1][2] += mins
        else:
            spells.append([t, t_end, mins])
    for a, b, mins in sorted([sp for sp in spells if sp[2] >= WAKE_MIN], key=lambda sp: -sp[2])[:2]:
        out.append({
            "kind": "wake", "start": a, "end": b, "icon": "alarm", "tone": "warn",
            "title": f"Awake for {_duration_text(mins)}", "label": "Awake in the night",
            "detail": f"{_duration_text((a - start).total_seconds() / 60)} after falling asleep",
            "minutes": round(mins),
        })

    # 2 + 8. A restless night, or the morning strain check (resting HR up and HRV down).
    def up(col, by):
        return pd.notna(row[col]) and pd.notna(row["usual_" + col]) and row[col] >= row["usual_" + col] + by
    st_hot, rhr_hot = up("st", NIGHT_STRESS_UP), up("rhr", NIGHT_RHR_UP)
    strain = (up("rhr", STRAIN_RHR_UP) and pd.notna(row["hrv"]) and pd.notna(row["usual_hrv"])
              and row["hrv"] <= row["usual_hrv"] * (1 - STRAIN_HRV_DROP))
    if st_hot or rhr_hot or strain:
        evidence = []
        if pd.notna(row["st"]) and pd.notna(row["usual_st"]):
            evidence.append(_usual_text("sleep stress", row["st"], row["usual_st"]))
        if pd.notna(row["rhr"]) and pd.notna(row["usual_rhr"]):
            evidence.append(_usual_text("resting HR", row["rhr"], row["usual_rhr"]))
        if pd.notna(row["hrv"]) and pd.notna(row["usual_hrv"]):
            evidence.append(_usual_text("HRV", row["hrv"], row["usual_hrv"]))
        kind = "night" if (st_hot or rhr_hot) else "recovery"
        item = {
            "kind": kind, "start": end + pd.Timedelta(seconds=1), "icon": "temperature", "tone": "warn",
            "title": "Restless night" if kind == "night" else "Body under strain",
            "label": "Restless night" if kind == "night" else "Morning strain",
            "evidence": evidence, "detail": " · ".join(evidence),
        }
        causes = _night_causes(day, data, row)
        if causes:
            item["causes"] = causes
            item["explained_by"] = "logs"
            item["detail"] += " · likely: " + ", ".join(causes)
        out.append(item)
    return out


def _context_moments(day: str, data: dict[str, Any], summary: dict[str, Any] | None,
                     glucose_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    t0 = pd.Timestamp(day)
    out = []
    s = summary or {}
    if s.get("sleepTimeSeconds"):
        bits = [f"{_duration_text(s['sleepTimeSeconds'] / 60)} asleep"]
        if s.get("sleepScore"):
            bits.append(f"score {int(s['sleepScore'])}")
        if s.get("bodyBatteryAtWakeTime"):
            bits.append(f"woke on Body Battery {int(s['bodyBatteryAtWakeTime'])}")
        bb = _day_slice(data["bb"], day)
        wake = None
        if not bb.empty:
            morning = bb[bb.index < t0 + pd.Timedelta(hours=12)]
            if not morning.empty:
                wake = morning.idxmax()
        night = _night(day, data)
        if night is not None:
            wake = night["sleep_end"]
        out.append({"kind": "sleep", "start": wake if wake is not None else t0 + pd.Timedelta(hours=7),
                    "icon": "moon", "tone": "neutral", "title": "Sleep", "detail": " · ".join(bits)})
    for a in data["activities"]:
        if not (t0 <= a["start"] < t0 + pd.Timedelta(days=1)):
            continue
        bits = [_duration_text(a["minutes"])]
        if a["km"]:
            bits.append(f"{a['km']} km")
        if a["avg_hr"]:
            bits.append(f"avg {a['avg_hr']} bpm")
        out.append({"kind": "activity", "start": a["start"], "end": a["end"], "icon": "run", "tone": "good",
                    "title": a["name"], "detail": " · ".join(bits)})
    rises_by_meal = {g["meal_id"]: g for g in glucose_items if g.get("meal_id")}
    for m in data["meals"]:
        if m["date"] != day:
            continue
        bits = []
        if m.get("kcal") is not None:
            bits.append(f"{int(m['kcal'])} kcal")
        if m.get("carbs_g") is not None:
            bits.append(f"{m['carbs_g']:g} g carbs")
        g = rises_by_meal.get(m["id"])
        if g:
            bits.append(f"glucose {g['title'].removeprefix('Glucose ')}")
        out.append({"kind": "meal", "start": pd.Timestamp(m["eaten_at"]), "icon": "tools-kitchen-2",
                    "tone": "warn" if g and g["rise"] >= 3 else "neutral",
                    "title": _short(m["description"], 70), "detail": " · ".join(bits)})
    return out


def detect(day: str, data: dict[str, Any], summary: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """All moments for ``day``, in time order, as JSON-ready dicts."""
    resting = (summary or {}).get("restingHeartRate")
    g = _glucose_moments(day, data)
    stress = _stress_moments(day, data)
    hr_items = []
    for h in _hr_moments(day, data, resting):
        hit = next((st for st in stress if h["start"] <= st["end"] + pd.Timedelta(minutes=10)
                    and st["start"] - pd.Timedelta(minutes=10) <= h["end"]), None)
        if hit:
            hit["detail"] += f" · heart rate up to {h['title'].split()[2]} bpm"
        else:
            hr_items.append(h)
    items = (stress + hr_items + _moving_moments(day, data) + _night_moments(day, data)
             + [x for x in g if not x.get("meal_id")]
             + _context_moments(day, data, summary, g))
    items.sort(key=lambda m: m["start"])
    out = []
    for m in items:
        start = m["start"]
        m = {k: v for k, v in m.items() if k not in ("start", "end")} | {
            "time": _hm(start),
            **({"end_time": _hm(m["end"])} if m.get("end") is not None else {}),
        }
        m["key"] = f"{m['kind']}-{m['time'].replace(':', '')}"
        if m["kind"] in QUESTIONS and not m.get("explained_by"):
            # A moment may bring its own question (a low during sleep).
            m["question"] = m.get("question") or QUESTIONS[m["kind"]]
            m["choices"] = m.get("choices") or (data.get("choices") or CHOICES).get(m["kind"], CHOICES[m["kind"]])
        else:
            m.pop("question", None)
            m.pop("choices", None)
        out.append(m)
    return out


def _attach_answers(moments: list[dict[str, Any]], answers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Put each answer on its moment (exact key, else nearest same-kind moment
    within 30 min, else the same-kind moment whose span holds it). An answer
    inside a moment that already has one is a second answer about the same
    episode and is dropped quietly. Returns the answers that matched nothing."""
    def mins(hm: str) -> int:
        h, m = hm.split(":")
        return int(h) * 60 + int(m)

    by_key = {m["key"]: m for m in moments}
    orphans = []
    for a in answers:
        target = by_key.get(a["moment_key"])
        if target is None:
            near = [m for m in moments if m["kind"] == a["kind"] and "answer" not in m
                    and abs(mins(m["time"]) - mins(a["moment_time"])) <= 30]
            target = min(near, key=lambda m: abs(mins(m["time"]) - mins(a["moment_time"])), default=None)
        if target is None:
            holder = next((m for m in moments if m["kind"] == a["kind"] and m.get("end_time")
                           and mins(m["time"]) <= mins(a["moment_time"]) <= mins(m["end_time"])), None)
            if holder is not None and "answer" in holder:
                continue
            target = holder
        if target is None:
            orphans.append(a)
        else:
            target["answer"] = {"choice": a.get("choice") or "", "note": a.get("note") or "",
                                "key": a["moment_key"]}
    return orphans


# ------------------------------------------------------------------ recap

def _part(t: str) -> str:
    h = int(t[:2])
    return "morning" if h < 12 else "afternoon" if h < 18 else "evening"


def recap(day: str, moments: list[dict[str, Any]], data: dict[str, Any],
          summary: dict[str, Any] | None) -> dict[str, Any]:
    s = summary or {}
    parts: dict[str, str] = {}
    rank = {"busy": 3, "active": 2, "steady": 1}
    for m in moments:
        p = _part(m["time"])
        mood = "busy" if m["kind"] in ("stress", "hr") else "active" if m["kind"] in ("activity", "moving") else None
        if mood and rank[mood] > rank.get(parts.get(p, ""), 0):
            parts[p] = mood
    now = datetime.now()
    is_today = day == now.strftime("%Y-%m-%d")
    order = ["morning", "afternoon", "evening"]
    if is_today:
        order = order[: 1 + (now.hour >= 12) + (now.hour >= 18)]
    words = [(p, parts.get(p, "steady")) for p in order]
    adj = {"busy": "busy", "active": "active", "steady": "steady"}
    if all(m == "steady" for _, m in words):
        headline = "A steady day so far" if is_today else "A steady day"
    elif len(words) == 3 and len({m for _, m in words}) == 1:
        headline = f"{adj[words[0][1]]} all day"
    else:
        groups: list[tuple[str, list[str]]] = []
        for p, m in words:
            if groups and groups[-1][0] == m:
                groups[-1][1].append(p)
            else:
                groups.append((m, [p]))
        headline = ", ".join(f"{adj[m]} {' and '.join(ps)}" for m, ps in groups)
    headline = headline[0].upper() + headline[1:]

    lines = []
    bb = _day_slice(data["bb"], day)
    if not bb.empty:
        hi_t = bb[bb.index < pd.Timestamp(day) + pd.Timedelta(hours=12)].idxmax() if (bb.index < pd.Timestamp(day) + pd.Timedelta(hours=12)).any() else bb.index[0]
        lines.append(f"Body Battery {int(bb[hi_t])} → {int(bb.iloc[-1])}{' so far' if is_today else ''}.")
    stress = [m for m in moments if m["kind"] == "stress"]
    if stress:
        top = max(stress, key=lambda m: m.get("peak", 0))
        said = f" (you said: {top['answer']['choice'] or top['answer']['note']})" if top.get("answer") else ""
        lines.append(f"Stress peaked at {int(top['peak'])} around {top['time']}{said}.")
    stats = _glucose_day_stats(day, data)
    if stats:
        lows = _real_lows(moments)
        g = f"Glucose {stats[1]:.1f}–{stats[2]:.1f} mmol/L, {stats[0]}% in range"
        if lows:
            g += f", {len(lows)} low{'s' if len(lows) > 1 else ''}"
        lines.append(g + ".")
    acts = [m for m in moments if m["kind"] == "activity"]
    if acts:
        lines.append(", ".join(f"{m['title']} {m['detail'].split(' · ')[0]}" for m in acts) + ".")
    steps = _day_slice(data["steps"], day)
    total_steps = int(steps.sum()) if not steps.empty else int(s.get("totalSteps") or 0)
    if total_steps:
        lines.append(f"{total_steps:,} steps.")
    asked = [m for m in moments if m.get("question")]
    return {
        "headline": headline,
        "lines": lines,
        "questions": len(asked),
        "answered": sum(1 for m in asked if m.get("answer")),
    }


def _glucose_day_stats(day: str, data: dict[str, Any]) -> tuple[int, float, float] | None:
    """(time in range %, lowest, highest) for ``day`` — the dashboard's own
    numbers (``glucose.day_metrics``), so My Day and the glucose card agree.
    Falls back to the 5-minute curve on a day too thin for those (today,
    before noon)."""
    g = data.get("glucose")
    if g is not None and not getattr(g, "empty", True):
        rows = g[g["local"].dt.strftime("%Y-%m-%d") == day]
        if not rows.empty:
            dm = glucose.day_metrics(rows)
            if dm.get("glucose_tir_pct") is not None:
                return int(round(dm["glucose_tir_pct"])), dm["glucose_min_mmol"], dm["glucose_max_mmol"]
    curve, _ = _glucose_curve(day, data)
    curve = curve[curve.index >= pd.Timestamp(day)] if not curve.empty else curve
    if curve.empty:
        return None
    tir = int(round(((curve >= LOW_MMOL) & (curve <= glucose.TIGHT_HIGH_MMOL)).mean() * 100))
    return tir, float(curve.min()), float(curve.max())


def _real_lows(moments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [m for m in moments if m["kind"] == "glucose_low" and not m.get("sensor_pressure")]


def _and(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _said(m: dict[str, Any]) -> str:
    a = m.get("answer") or {}
    return " — ".join(x for x in (a.get("choice"), a.get("note")) if x)


def _artefact_minutes(day: str, data: dict[str, Any]) -> int:
    """Minutes of ``day`` excluded because the user said the sensor was lain on.

    Counted as distinct 5-minute buckets, so 1-minute Nightscout data and
    15-minute CSV history give the same answer for the same stretch of time.
    """
    g = data.get("glucose")
    if g is None or getattr(g, "empty", True) or "user_artefact" not in g:
        return 0
    same_day = g["local"].dt.strftime("%Y-%m-%d") == day
    flagged = g.loc[same_day & g["user_artefact"].astype(bool), "local"]
    return int(flagged.dt.floor("5min").nunique() * 5)


def day_summary(day: str, moments: list[dict[str, Any]], data: dict[str, Any],
                summary: dict[str, Any] | None) -> list[dict[str, Any]]:
    """A short written summary built from fixed sentences — no AI. Each entry
    is ``{id, p, text}``: ``text`` is the English sentence, ``id`` + ``p``
    (params) let the page render it in another language."""
    s = summary or {}
    is_today = day == datetime.now().strftime("%Y-%m-%d")
    out: list[dict[str, Any]] = []

    def say(sid: str, text: str, **p):
        out.append({"id": sid, "p": p, "text": text})

    # Sleep
    row = _night(day, data)
    secs = (row["secs"] if row is not None and pd.notna(row["secs"]) else None) or s.get("sleepTimeSeconds")
    score = (row["score"] if row is not None and pd.notna(row["score"]) else None) or s.get("sleepScore")
    if secs:
        dur = _duration_text(secs / 60)
        sc = int(score) if score else None
        tail = f" (sleep score {sc})" if sc else ""
        if secs < 6 * 3600:
            say("sleep_short", f"Short night: {dur} asleep{tail}.", dur=dur, score=sc)
        else:
            say("sleep", f"Slept {dur}{tail}.", dur=dur, score=sc)
    wakes = sorted((m for m in moments if m["kind"] == "wake"), key=lambda m: m["time"])
    if wakes:
        times = [m["time"] for m in wakes]
        say("sleep_wakes", f"Awake in the night around {_and(times)}.", times=times)

    # Night / recovery
    rough = next((m for m in moments if m["kind"] in ("night", "recovery")), None)
    if rough:
        ev = rough.get("evidence", [])
        if rough["kind"] == "night":
            say("night_restless", f"Restless night — {', '.join(ev)}.", evidence=ev)
        else:
            say("recovery_strain", f"Strain this morning — {', '.join(ev)}.", evidence=ev)
        if rough.get("causes"):
            say("night_causes", f"Likely: {_and(rough['causes'])}.", causes=rough["causes"])
        what = _said(rough)
        if what:
            say("you_said", f"You said: {what}.", what=what)
    elif row is not None and pd.notna(row["rhr"]) and pd.notna(row["hrv"]) and pd.notna(row["usual_rhr"]):
        rhr, hrv = int(row["rhr"]), int(row["hrv"])
        say("recovery_ok", f"Recovery normal (resting HR {rhr}, HRV {hrv}).", rhr=rhr, hrv=hrv)

    # Energy
    bb = _day_slice(data["bb"], day)
    if not bb.empty:
        morning = bb[bb.index < pd.Timestamp(day) + pd.Timedelta(hours=12)]
        hi = int(morning.max() if not morning.empty else bb.max())
        lo = int(bb.iloc[-1])
        if is_today:
            say("bb_now", f"Body Battery peaked {hi}, now {lo}.", hi=hi, lo=lo)
        else:
            say("bb", f"Body Battery {hi} → {lo}.", hi=hi, lo=lo)

    # Stress
    stress = [m for m in moments if m["kind"] in ("stress", "hr")]
    peaks = [m for m in stress if m["kind"] == "stress"]
    if peaks:
        top = max(peaks, key=lambda m: m.get("peak", 0))
        n = len(peaks)
        say("stress_peaks", f"Stress ran high {'once' if n == 1 else f'{n}×'} — "
            f"biggest {int(top['peak'])} at {top['time']}.",
            n=n, peak=int(top["peak"]), time=top["time"])
        what = _said(top)
        if what:
            say("you_said", f"You said: {what}.", what=what)
    elif not stress and not _day_slice(data["stress"], day).empty:
        say("stress_calm", "No big stress spikes.")

    # Movement
    acts = [m for m in moments if m["kind"] == "activity"]
    if acts:
        names = [f"{m['title']} ({m['detail'].split(' · ')[0]})" for m in acts]
        say("acts", f"Did {_and(names)}.", acts=names)
    else:
        say("acts_none", "No workouts recorded.")
    steps = _day_slice(data["steps"], day)
    total = int(steps.sum()) if not steps.empty else int(s.get("totalSteps") or 0)
    if total:
        say("steps", f"{total:,} steps{' so far' if is_today else ''}.", steps=f"{total:,}", today=is_today)

    # Glucose
    stats = _glucose_day_stats(day, data)
    if stats:
        tir, g_lo, g_hi = stats
        say("glucose", f"Glucose in range {tir}% ({g_lo:.1f}–{g_hi:.1f} mmol/L).",
            tir=tir, lo=f"{g_lo:.1f}", hi=f"{g_hi:.1f}")
        rises = [g for g in _glucose_moments(day, data)
                 if g["kind"] == "glucose_rise" and g.get("explained_by") not in ("sensor", "rebound")]
        if rises:
            big = max(rises, key=lambda g: g["rise"])
            meal = next((m for m in data["meals"] if m["id"] == big.get("meal_id")), None)
            after = _short(meal["description"], 36) if meal else ""
            if meal:
                # Name the whole sitting, not just its first row.
                t_meal = pd.Timestamp(meal["eaten_at"])
                others = sum(
                    1 for m in data["meals"] if m["id"] != meal["id"]
                    and abs((pd.Timestamp(m["eaten_at"]) - t_meal).total_seconds()) <= 30 * 60)
                if others:
                    after += f" + {others} more"
            say("glucose_rise", f"Biggest rise +{big['rise']:.1f} at {_hm(big['start'])}"
                + (f" after {after}" if after else "") + ".",
                rise=f"{big['rise']:.1f}", time=_hm(big["start"]), after=after)
        lows = _real_lows(moments)
        if lows:
            say("glucose_lows", f"{_plural(len(lows), 'low')} under {LOW_MMOL}.", n=len(lows))
        # What answering changed: lows the user put down to sensor pressure are
        # out of the day's numbers above.
        art_min = _artefact_minutes(day, data)
        if art_min:
            say("glucose_artefact",
                f"{_duration_text(art_min)} you flagged as sensor pressure left out.",
                mins=art_min, dur=_duration_text(art_min))

    asked = [m for m in moments if m.get("question")]
    left = sum(1 for m in asked if not m.get("answer"))
    if left:
        say("q_left", f"{_plural(left, 'moment')} still to explain.", n=left)
    elif asked:
        say("q_done", "Everything's explained.")
    return out


# ------------------------------------------------------------------ public

def review_day(db_path: str, day: str, summary: dict[str, Any] | None = None,
               data: dict[str, Any] | None = None) -> dict[str, Any]:
    """Moments (with any answers) and the recap for one local day."""
    data = data if data is not None else load_range(db_path, day, day)
    moments = detect(day, data, summary)
    orphans = _attach_answers(moments, get_answers(db_path, day, day))
    # An answer about a stretch now known to be sensor pressure has nothing
    # left to hang on (the moment it was given for is gone or merged). It is
    # not a loose note worth showing: drop it from the timeline.
    def _mins(hm: str) -> int:
        return int(hm[:2]) * 60 + int(hm[3:5])
    spans = [(_mins(m["time"]) - 10, _mins(m.get("end_time") or m["time"]) + 60)
             for m in moments if m.get("sensor_pressure") or m.get("pressure_part")]
    orphans = [o for o in orphans
               if not (o["kind"] in ("glucose_low", "glucose_rise")
                       and any(lo <= _mins(o["moment_time"]) <= hi for lo, hi in spans))]
    for m in moments:
        a = m.get("answer")
        if a:
            tag = day_tags.tag_for(a.get("choice", ""), a.get("note", ""))
            a["tag"] = tag
            a["tag_label"] = day_tags.tag_label(tag)
            # "Ate something" on an unexplained rise → one tap to log it.
            if m["kind"] == "glucose_rise" and m.get("meal_at") and tag in day_tags.INGESTED_TAGS:
                m["can_log_meal"] = True
    return {
        "date": day,
        "moments": moments,
        "orphan_answers": orphans,
        "patterns": day_tags.patterns(db_path),
        "recap": recap(day, moments, data, summary) | {"summary": day_summary(day, moments, data, summary)},
        "has_data": bool(moments) or not _day_slice(data["stress"], day).empty,
    }


def month_overview(db_path: str, month: str, summaries: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """``{date: {questions, answered, moments}}`` for every day of ``month``
    (``YYYY-MM``) up to today that has intraday data."""
    first = datetime.strptime(month + "-01", "%Y-%m-%d").date()
    nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    last = min(nxt - timedelta(days=1), datetime.now().date())
    if last < first:
        return {"month": month, "days": {}}
    data = load_range(db_path, first.isoformat(), last.isoformat())
    answers = get_answers(db_path, first.isoformat(), last.isoformat())
    out = {}
    d = first
    while d <= last:
        day = d.isoformat()
        if not _day_slice(data["stress"], day).empty or not _day_slice(data["hr"], day).empty:
            moments = detect(day, data, (summaries or {}).get(day))
            _attach_answers(moments, [a for a in answers if a["date"] == day])
            asked = [m for m in moments if m.get("question")]
            out[day] = {"moments": len(moments), "questions": len(asked),
                        "answered": sum(1 for m in asked if m.get("answer"))}
        d += timedelta(days=1)
    return {"month": month, "days": out}
