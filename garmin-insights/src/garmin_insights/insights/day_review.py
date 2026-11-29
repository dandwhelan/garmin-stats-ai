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

from garmin_insights.insights import glucose, meals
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
MAX_NOTE = 500

CHOICES = {
    "stress": ["Work", "Family", "Commute / driving", "Caffeine", "Social", "Worry", "Not sure"],
    "hr": ["Stress or anxiety", "Caffeine", "Hot shower / bath", "Unrecorded exercise", "Feeling ill", "Not sure"],
    "glucose_rise": ["Ate something", "Sugary drink", "Stress", "Exercise", "Not sure"],
    "glucose_low": ["Felt fine", "Shaky / hungry", "Tired / foggy", "Lying on the sensor"],
    "moving": ["Walk", "Housework", "Shopping", "With the kids", "Other"],
}
QUESTIONS = {
    "stress": "What was going on?",
    "hr": "What was happening?",
    "glucose_rise": "Did you eat or drink something?",
    "glucose_low": "How did you feel?",
    "moving": "What were you doing?",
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
    return glucose.flag_quality(df)


def load_range(db_path: str, start: str, end: str) -> dict[str, Any]:
    """Every series the detector needs for [start, end], loaded once."""
    return {
        "stress": _intraday(db_path, "stress_intraday", "stress_level", start, end),
        "hr": _intraday(db_path, "heart_rate_intraday", "heart_rate", start, end),
        "bb": _intraday(db_path, "body_battery_intraday", "body_battery_level", start, end),
        "steps": meals._steps_series(db_path, start, end),
        "glucose": _glucose_frame(db_path, start, end),
        "activities": _activities(db_path, start, end),
        "meals": meals.get_meals(db_path, start, end),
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
    s = s[~_activity_mask(s.index, acts)]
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
    hr = hr[~_activity_mask(hr.index, acts)]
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


def _glucose_curve(day: str, data: dict[str, Any]) -> tuple[pd.Series, pd.Series]:
    """5-min median curve for the day (compression lows dropped) and a matching
    ``early`` flag (first sensor day)."""
    g = data["glucose"]
    if g is None or g.empty:
        return pd.Series(dtype=float), pd.Series(dtype=bool)
    g = g[~g["compression_low"].astype(bool)]
    t0 = pd.Timestamp(day)
    g = g[(g["local"] >= t0 - pd.Timedelta(hours=1)) & (g["local"] < t0 + pd.Timedelta(days=1))]
    if g.empty:
        return pd.Series(dtype=float), pd.Series(dtype=bool)
    idx = pd.DatetimeIndex(g["local"])
    curve = pd.Series(g["mmol"].to_numpy(), index=idx).resample("5min").median().dropna()
    early = pd.Series(g["early_sensor"].astype(bool).to_numpy(), index=idx).resample("5min").max()
    return curve, early.reindex(curve.index).fillna(False).astype(bool)


def _glucose_moments(day: str, data: dict[str, Any]) -> list[dict[str, Any]]:
    curve, early = _glucose_curve(day, data)
    if curve.empty:
        return []
    t0 = pd.Timestamp(day)
    out = []
    acts, meal_list = data["activities"], data["meals"]

    # Rises: value minus the lowest point in the hour before.
    roll_min = curve.rolling("60min").min()
    rising = (curve - roll_min) >= RISE_MMOL
    for a, b in _runs(rising, max_gap_min=15):
        seg = curve[(curve.index >= a) & (curve.index <= b + pd.Timedelta(minutes=30))]
        peak_t = seg.idxmax()
        base_win = curve[(curve.index >= a - pd.Timedelta(minutes=60)) & (curve.index <= a)]
        # The last low point before the climb (a flat baseline has many).
        base_t = base_win[base_win <= base_win.min() + 1e-9].index[-1]
        if peak_t < t0:
            continue
        lo, hi = float(curve[base_t]), float(curve[peak_t])
        meal = next((m for m in meal_list
                     if base_t - pd.Timedelta(minutes=30) <= pd.Timestamp(m["eaten_at"]) <= peak_t), None)
        item = {
            "kind": "glucose_rise", "start": base_t, "end": peak_t, "icon": "droplet", "tone": "warn",
            "title": f"Glucose {lo:.1f} → {hi:.1f}",
            "label": f"Glucose rise to {hi:.1f}",
            "detail": f"Up {hi - lo:.1f} mmol/L in {_duration_text((peak_t - base_t).total_seconds() / 60)}",
            "rise": round(hi - lo, 1), "peak": round(hi, 1),
            "early_sensor": bool(early.get(peak_t, False)),
        }
        if meal:
            item["meal_id"] = meal["id"]
        elif _in_activity(peak_t, acts, pad_after_min=0):
            item["explained_by"] = "activity"
        out.append(item)

    # Lows.
    for a, b in _runs(curve < LOW_MMOL, max_gap_min=45):
        if b < t0:
            continue
        seg = curve[(curve.index >= a) & (curve.index <= b)]
        dur = (b - a).total_seconds() / 60 + 5
        if dur < LOW_MIN_MIN:
            continue
        low = float(seg.min())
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
        out.append({
            "kind": "glucose_low", "start": a, "end": b, "icon": "arrow-down", "tone": "bad",
            "title": f"Glucose down to {low:.1f}",
            "label": f"Glucose low {low:.1f}",
            "detail": " · ".join(ctx) or f"{_duration_text(dur)} under {LOW_MMOL}",
            "low": round(low, 1), "early_sensor": is_early,
            **({"explained_by": "activity"} if _in_activity(a, acts, pad_after_min=30) and not is_early else {}),
        })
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
    items = (stress + hr_items + _moving_moments(day, data)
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
            m["question"] = QUESTIONS[m["kind"]]
            m["choices"] = CHOICES[m["kind"]]
        out.append(m)
    return out


def _attach_answers(moments: list[dict[str, Any]], answers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Put each answer on its moment (exact key, else nearest same-kind moment
    within 30 min). Returns the answers that matched nothing."""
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
    curve, _ = _glucose_curve(day, data)
    curve = curve[curve.index >= pd.Timestamp(day)] if not curve.empty else curve
    if not curve.empty:
        lows = [m for m in moments if m["kind"] == "glucose_low"]
        g = f"Glucose {curve.min():.1f}–{curve.max():.1f} mmol/L, {int(round(((curve >= 3.9) & (curve <= 7.8)).mean() * 100))}% in range"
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


# ------------------------------------------------------------------ public

def review_day(db_path: str, day: str, summary: dict[str, Any] | None = None,
               data: dict[str, Any] | None = None) -> dict[str, Any]:
    """Moments (with any answers) and the recap for one local day."""
    data = data if data is not None else load_range(db_path, day, day)
    moments = detect(day, data, summary)
    orphans = _attach_answers(moments, get_answers(db_path, day, day))
    return {
        "date": day,
        "moments": moments,
        "orphan_answers": orphans,
        "recap": recap(day, moments, data, summary),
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
