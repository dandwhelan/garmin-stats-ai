"""Phase 4 personal metabolic insight & experiment engine.

Provides five pure-Python / NumPy / Pandas components with zero new third-party
dependencies:

* **P4-1** ``generate_suggestions`` — ranks concrete, testable N-of-1
  hypotheses from the user's own meal, CGM, sleep, overnight-HR, activity, and
  check-in history, complete with runnable experiment protocols.
* **P4-2** ``resolve_meal_behavior_dates`` — maps structured meal-based
  experiment specs (e.g. ``last_meal_before:19:30``, ``tag:walked after``,
  ``breakfast_high_protein``, ``carbs_under:50``, ``fibre_at_least:8``,
  ``swap:<food>``) to ``(on_dates, eligible_dates)`` so unlogged days never
  contaminate an experiment's off-arm.
* **P4-3** ``sensor_plan`` — tracks a 14-day Libre CGM sensor lifecycle, flags
  24h warm-up, identifies staple foods needing more clean servings to reach
  reliable status (3), and emits day-tailored actions.
* **P4-4** ``fit_and_predict_meal_response`` — fits a per-user standardised
  Ridge regression (NumPy only, ≥30 clean meals) for post-meal glucose rise and
  dip with honest 5-fold cross-validated MAE.
* **P4-5** ``cycle_glucose_context`` — strictly female-gated menstrual-cycle
  phase stratification of daily glucose and post-meal responses, framed
  neutrally as normal physiological context.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import warnings
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd

from garmin_insights.insights import glucose, meals

from garmin_insights.stats_utils import scipy_stats

logger = logging.getLogger(__name__)

MIN_MODEL_MEALS = 30
_SPIKE_FOOD_MARGIN_MMOL = 0.5   # above the median of the user's other clean meals
SENSOR_LIFETIME_DAYS = 14
_WALK_ACTIVITY_KEYWORDS = (
    "walk", "stroll", "hiking", "hike", "yoga", "stretch", "pilates", "mobility", "light",
)
_FEATURE_NAMES = (
    "carbs_g",
    "sugar_g",
    "fibre_g",
    "protein_g",
    "fat_g",
    "hour_of_day",
    "prev_sleep_score",
    "walked_after",
)
_CANONICAL_PHASES = ("menstrual", "follicular", "ovulatory", "luteal")
_PHASE_ALIASES = {
    "menstrual": "menstrual",
    "menstruation": "menstrual",
    "period": "menstrual",
    "follicular": "follicular",
    "ovulatory": "ovulatory",
    "ovulation": "ovulatory",
    "fertile": "ovulatory",
    "luteal": "luteal",
}


# ---------------------------------------------------------------------------
# Statistical & formatting helpers
# ---------------------------------------------------------------------------
def _welch_p(a: list[float], b: list[float]) -> float | None:
    """Two-sided Welch's t-test p-value, or None when unavailable/degenerate."""
    if scipy_stats() is None or len(a) < 2 or len(b) < 2:
        return None
    if float(np.ptp(a)) == 0.0 and float(np.ptp(b)) == 0.0:
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            _, p = scipy_stats().ttest_ind(a, b, equal_var=False)
        p = float(p)
        return p if np.isfinite(p) else None
    except Exception:
        return None


def _cohens_d(a: list[float], b: list[float]) -> float | None:
    """Pooled-SD standardised mean difference (a - b)."""
    if len(a) < 2 or len(b) < 2:
        return None
    va = float(np.var(a, ddof=1))
    vb = float(np.var(b, ddof=1))
    na, nb = len(a), len(b)
    pooled = ((na - 1) * va + (nb - 1) * vb) / (na + nb - 2)
    if pooled <= 0:
        return None
    d = (float(np.mean(a)) - float(np.mean(b))) / float(np.sqrt(pooled))
    return d if np.isfinite(d) else None


_MIN_ARM_FOR_RANK = 3
_THIN_ARM_PENALTY = 0.4


def _how_often(food: dict[str, Any], use_dip: bool) -> str:
    """"consistently" only when every serving did it; a food that ranged from
    +0.2 to +4.5 did not."""
    rng = food.get("rise_range_mmol")
    if use_dip or not rng:
        return "typically"
    return "consistently" if float(rng[0]) >= 2.5 else "typically"


def _range_note(food: dict[str, Any], use_dip: bool) -> str:
    rng = food.get("rise_range_mmol")
    if use_dip or not rng or float(rng[0]) >= 2.5:
        return ""
    return f" (it ranged from +{float(rng[0]):.1f} to +{float(rng[1]):.1f})"


def _confidence_factor(n_a: int, n_b: int, p_value: float | None) -> float:
    """Combine sample size and Welch p-value into a [0.2, 1.0] confidence factor."""
    n_total = n_a + n_b
    n_factor = min(1.0, max(0.25, n_total / 14.0))
    if p_value is None:
        p_factor = 0.65
    elif p_value < 0.05:
        p_factor = 1.0
    elif p_value < 0.15:
        p_factor = 0.8
    else:
        p_factor = max(0.35, 1.0 - 0.5 * min(1.0, p_value))
    return max(0.2, min(1.0, 0.5 * n_factor + 0.5 * p_factor))


def _urgency_multiplier(sensor_info: dict[str, Any]) -> float:
    """Boost score (1.0–1.3) when an active sensor has ≤7 days left."""
    if not sensor_info.get("active"):
        return 1.0
    days_left = sensor_info.get("days_left")
    if days_left is None or days_left > 7:
        return 1.0
    # 7 days left -> ~1.04, 0-1 days left -> 1.30
    return round(1.0 + 0.3 * (8 - max(1, int(days_left))) / 7.0, 3)


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")
    return s[:32] or "food"


def _meal_hour(meal: dict[str, Any]) -> float | None:
    eaten_at = meal.get("eaten_at")
    if not eaten_at or len(str(eaten_at)) < 16:
        return None
    try:
        s = str(eaten_at)
        return int(s[11:13]) + int(s[14:16]) / 60.0
    except ValueError:
        return None


def _meal_tags_lower(meal: dict[str, Any]) -> set[str]:
    tags = meal.get("tags") or []
    if isinstance(tags, str):
        tags = [t for t in tags.split(",") if t.strip()]
    return {str(t).strip().lower() for t in tags if str(t).strip()}


def _is_clean_response(meal: dict[str, Any]) -> bool:
    resp = meal.get("response")
    if not resp:
        return False
    return not (set(resp.get("flags", [])) & meals.CONFOUNDING_FLAGS)


def _parse_today(today: str | None) -> tuple[date, datetime | None, str]:
    """Return (today_date, explicit_dt_or_None, YYYY-MM-DD)."""
    if today is None:
        now = datetime.now()
        return now.date(), now, now.strftime("%Y-%m-%d")
    s = str(today).strip()
    if len(s) > 10:
        dt = datetime.fromisoformat(s.replace("Z", "")).replace(tzinfo=None)
        return dt.date(), dt, dt.strftime("%Y-%m-%d")
    d = datetime.strptime(s[:10], "%Y-%m-%d").date()
    return d, None, d.strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# Safe SQLite loaders
# ---------------------------------------------------------------------------
def _load_daily_summaries(db_path: str, start: str, end: str) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            rows = conn.execute(
                "SELECT date, metric_json FROM daily_summaries "
                "WHERE date >= ? AND date <= ? ORDER BY date",
                (start, end),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return out
    for d, raw in rows:
        try:
            parsed = json.loads(raw) if raw else {}
            if isinstance(parsed, dict):
                out[str(d)] = parsed
        except (TypeError, ValueError):
            continue
    return out


def _load_overnight_cache(db_path: str, start: str, end: str) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            rows = conn.execute(
                "SELECT night_of, metrics_json FROM overnight_cache "
                "WHERE night_of >= ? AND night_of <= ? ORDER BY night_of",
                (start, end),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return out
    for night, raw in rows:
        try:
            parsed = json.loads(raw) if raw else {}
            if isinstance(parsed, dict):
                out[str(night)] = parsed
        except (TypeError, ValueError):
            continue
    return out


def _load_checkins(db_path: str, start: str, end: str) -> list[dict[str, Any]]:
    """Load check-in rows if a ``checkins`` table exists; gracefully return [] otherwise."""
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(checkins)").fetchall()}
            if not cols:
                return []
            if "date" in cols:
                rows = conn.execute(
                    "SELECT * FROM checkins WHERE date >= ? AND date <= ?",
                    (start, end),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM checkins").fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    out: list[dict[str, Any]] = []
    for r in rows:
        d = {k: r[k] for k in r.keys()}
        day = d.get("date")
        if not day:
            for ts_col in ("checked_at", "logged_at", "timestamp", "time", "created_at"):
                if d.get(ts_col):
                    day = str(d[ts_col])[:10]
                    break
        if day and not (start <= str(day) <= end):
            continue
        out.append(d)
    return out


def _load_activities(db_path: str, start: str, end: str) -> list[dict[str, Any]]:
    """Activities with local-naive start/end timestamps and lower-case activity_type."""
    try:
        s = (datetime.fromisoformat(start) - timedelta(days=1)).strftime("%Y-%m-%d")
        e = (datetime.fromisoformat(end) + timedelta(days=2)).strftime("%Y-%m-%d")
    except ValueError:
        s, e = start, end
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(activity_summary)").fetchall()}
            if not cols or "time" not in cols:
                return []
            has_type = "activity_type" in cols
            has_dur = "elapsed_duration" in cols
            sel = (
                f"SELECT time, "
                f"{'activity_type' if has_type else 'NULL AS activity_type'}, "
                f"{'elapsed_duration' if has_dur else '0 AS elapsed_duration'} "
                f"FROM activity_summary WHERE time >= ? AND time < ?"
            )
            df = pd.read_sql_query(sel, conn, params=(s, e))
        finally:
            conn.close()
    except Exception:
        return []
    if df.empty:
        return []
    starts = pd.to_datetime(df["time"], format="ISO8601", utc=True, errors="coerce")
    valid = starts.notna()
    if not valid.any():
        return []
    df = df[valid].reset_index(drop=True)
    local = glucose._to_local_naive(pd.DatetimeIndex(starts[valid]))
    durs = pd.to_timedelta(pd.to_numeric(df["elapsed_duration"], errors="coerce").fillna(0), unit="s")
    out: list[dict[str, Any]] = []
    for st, d, atype in zip(local, durs, df["activity_type"]):
        out.append({
            "start": st,
            "end": st + d,
            "activity_type": str(atype or "").strip().lower(),
        })
    return out


# ---------------------------------------------------------------------------
# P4-3: 14-day sensor planner
# ---------------------------------------------------------------------------
def _is_clean(resp: dict[str, Any]) -> bool:
    """A response with none of the flags that make its numbers untrustworthy."""
    return not (set(resp.get("flags", [])) & meals.CONFOUNDING_FLAGS)


_ANCHOR_BEFORE_HOUR = 11     # a sitting before this is a breakfast
_ANCHOR_MIN_REPEATS = 2      # eaten this often it is the anchor, whatever was planned
_ANCHOR_TARGET_DAYS = 3


def _anchor_breakfast(occasions: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The breakfast actually being repeated: the most-eaten morning sitting.

    The plan used to wait for a "standard test breakfast" on fixed days and
    never checked whether one happened. The repeat the user is already doing
    serves the same purpose, so it is found in the log instead.
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    for o in occasions:
        try:
            hour = int(str(o.get("eaten_at", ""))[11:13])
        except ValueError:
            continue
        if hour < _ANCHOR_BEFORE_HOUR:
            groups.setdefault(meals.key_of(o), []).append(o)
    best = max(groups.values(), key=lambda g: (len({o["eaten_at"][:10] for o in g}), g[-1]["eaten_at"]),
               default=None)
    if not best or len({o["eaten_at"][:10] for o in best}) < _ANCHOR_MIN_REPEATS:
        return None
    servings = []
    for o in best:
        r = o.get("response") or {}
        servings.append({
            "date": o["eaten_at"][:10],
            "rise_mmol": r.get("rise_mmol"),
            "clean": bool(r) and _is_clean(r),
        })
    rises = [x["rise_mmol"] for x in servings if x["rise_mmol"] is not None]
    return {
        "description": best[-1]["description"],
        "days": len({x["date"] for x in servings}),
        "clean_days": len({x["date"] for x in servings if x["clean"]}),
        "servings": servings,
        "rise_range_mmol": [min(rises), max(rises)] if rises else None,
    }


def _test_so_far(db_path: str, sess: pd.DataFrame, start_local: datetime, today_str: str,
                 occasions: list[dict[str, Any]]) -> dict[str, Any]:
    """What the sensor has shown so far: a row per day, the biggest rises, the
    meals eaten more than once side by side, how many lows were real, and why
    a logged meal has no response. Everything is in mmol/L."""
    start_day = start_local.strftime("%Y-%m-%d")
    since = [o for o in occasions if o["eaten_at"] >= start_local.strftime("%Y-%m-%dT%H:%M")]
    sittings_by_day: dict[str, int] = {}
    for o in since:
        sittings_by_day[o["eaten_at"][:10]] = sittings_by_day.get(o["eaten_at"][:10], 0) + 1

    days = []
    by_day = sess.assign(_day=sess["local"].dt.strftime("%Y-%m-%d")).groupby("_day")
    for day, g in by_day:
        dm = glucose.day_metrics(g)
        n = (datetime.strptime(day, "%Y-%m-%d").date() - start_local.date()).days + 1
        art = g.loc[g["user_artefact"].astype(bool) | g["compression_low"].astype(bool), "local"]
        days.append({
            "date": day, "day": n,
            "tir_pct": dm.get("glucose_tir_pct"),
            "mean_mmol": dm.get("glucose_mean_mmol"),
            "cv_pct": dm.get("glucose_cv_pct"),
            "fasting_mmol": dm.get("glucose_fasting_mmol"),
            "below_pct": dm.get("glucose_below_pct"),
            "status": dm.get("glucose_status") or ("ok" if dm.get("glucose_tir_pct") is not None else "low_coverage"),
            "sittings": sittings_by_day.get(day, 0),
            "pressure_min": int(art.dt.floor("5min").nunique() * 5),
        })

    def row(o):
        r = o["response"]
        return {
            "eaten_at": o["eaten_at"], "description": o["description"],
            "rise_mmol": r.get("rise_mmol"), "peak_mmol": r.get("peak_mmol"),
            "time_to_peak_min": r.get("time_to_peak_min"), "iauc_mmol_h": r.get("iauc_mmol_h"),
            "clean": _is_clean(r),
            "flags": [f for f in r.get("flags", []) if f in meals.CONFOUNDING_FLAGS],
        }

    measured = [o for o in since if o.get("response")]
    top = sorted((row(o) for o in measured), key=lambda x: -(x["rise_mmol"] or 0))[:5]

    groups: dict[str, list[dict[str, Any]]] = {}
    for o in measured:
        groups.setdefault(meals.key_of(o), []).append(o)
    repeats = [{"description": g[-1]["description"], "servings": [row(o) for o in g]}
               for g in groups.values() if len(g) >= 2]
    repeats.sort(key=lambda x: -len(x["servings"]))

    # Why a sitting has no numbers — it used to show as simply nothing.
    last_reading = sess["local"].iloc[-1]
    warm_until = start_local + timedelta(hours=glucose.EARLY_SENSOR_HOURS)
    missing = []
    for o in since:
        if o.get("response"):
            continue
        t = pd.Timestamp(o["eaten_at"])
        if t.to_pydatetime() < warm_until:
            why = "sensor's first day"
        elif t + pd.Timedelta(hours=2) > last_reading:
            why = "too recent — the two hours after it are not in yet"
        else:
            why = "gap in the sensor readings"
        missing.append({"eaten_at": o["eaten_at"], "description": o["description"], "why": why})

    lows = {"pressure": 0, "felt": 0, "other": 0}
    try:
        from garmin_insights.insights import day_tags
        for r in day_tags._rows(db_path, start_day, today_str):
            if r["kind"] != "glucose_low":
                continue
            lows["pressure" if r["tag"] == "sensor_artefact" else "felt" if r["tag"] == "symptoms" else "other"] += 1
    except Exception:
        pass

    full = [d for d in days if d["tir_pct"] is not None]
    return {
        "days": days,
        "avg_tir_pct": round(sum(d["tir_pct"] for d in full) / len(full), 1) if full else None,
        "avg_mean_mmol": round(sum(d["mean_mmol"] for d in full) / len(full), 1) if full else None,
        "sittings": len(since),
        "measured": len(measured),
        "clean": sum(1 for o in measured if _is_clean(o["response"])),
        "top_rises": top,
        "repeats": repeats[:6],
        "missing": missing[-6:],
        "lows": lows,
        "pressure_min": sum(d["pressure_min"] for d in days),
    }


def sensor_plan(db_path: str, today: str | None = None) -> dict[str, Any]:
    """Track an active 14-day CGM sensor and build a tailored action plan."""
    today_date, explicit_dt, today_str = _parse_today(today)
    lookback_start = (today_date - timedelta(days=21)).strftime("%Y-%m-%d")
    meals_start = (today_date - timedelta(days=14)).strftime("%Y-%m-%d")

    df = glucose.load_flagged(db_path, lookback_start, today_str)

    active = False
    day_of_sensor: int | None = None
    days_left = 0
    in_warmup_24h = False
    sensor_start_str: str | None = None
    sess = df
    start_local: datetime | None = None

    if not df.empty:
        latest_session = int(df["session"].iloc[-1])
        sess = df[df["session"] == latest_session]
        start_local = sess["local"].iloc[0].to_pydatetime()
        elapsed_days = (today_date - start_local.date()).days
        if 0 <= elapsed_days < SENSOR_LIFETIME_DAYS:
            active = True
            day_of_sensor = elapsed_days + 1
            days_left = max(0, SENSOR_LIFETIME_DAYS - day_of_sensor)
            sensor_start_str = start_local.strftime("%Y-%m-%dT%H:%M")
            if explicit_dt is not None:
                elapsed_h = (explicit_dt - start_local).total_seconds() / 3600.0
                in_warmup_24h = elapsed_h < glucose.EARLY_SENSOR_HOURS
            elif elapsed_days == 0:
                in_warmup_24h = True
            elif elapsed_days == 1:
                in_warmup_24h = bool(sess["early_sensor"].iloc[-1])
            else:
                in_warmup_24h = False

    # Inspect recent meals to identify staples needing repeat clean servings (1–2 -> 3).
    meal_analysis = meals.analyse(db_path, meals_start, today_str)
    occasions = meal_analysis.get("occasions") or meal_analysis.get("meals") or []
    # How often each sitting has actually been eaten, clean or not. Ranking by
    # this puts the real staples first: a one-off photo description with a
    # single clean reading used to top the list.
    logged: dict[str, int] = {}
    last_name: dict[str, str] = {}
    for o in occasions:
        k = meals.key_of(o)
        logged[k] = logged.get(k, 0) + 1
        last_name[k] = o["description"]
    staples_to_repeat: list[dict[str, Any]] = []
    reliable_foods: list[dict[str, Any]] = []
    seen: set[str] = set()
    for f in meal_analysis.get("foods", []):
        servings = int(f.get("servings", 0))
        key = meals.key_of(f)
        seen.add(key)
        if 1 <= servings < meals.RELIABLE_SERVINGS:
            staples_to_repeat.append({
                "description": f["description"],
                "clean_servings": servings,
                "servings_needed": meals.RELIABLE_SERVINGS - servings,
                "median_rise_mmol": f.get("median_rise_mmol"),
                "times_logged": logged.get(key, servings),
            })
        elif servings >= meals.RELIABLE_SERVINGS:
            reliable_foods.append({
                "description": f["description"],
                "clean_servings": servings,
                "median_rise_mmol": f.get("median_rise_mmol"),
            })
    # Eaten repeatedly but never measured cleanly: still a staple worth a clean run.
    for key, n in logged.items():
        if n >= 2 and key not in seen:
            staples_to_repeat.append({
                "description": last_name[key], "clean_servings": 0,
                "servings_needed": meals.RELIABLE_SERVINGS, "median_rise_mmol": None, "times_logged": n,
            })
    staples_to_repeat.sort(key=lambda x: (-x["times_logged"], -x["clean_servings"],
                                          -(x["median_rise_mmol"] or 0.0)))
    staples_to_repeat = staples_to_repeat[:6]
    # Something eaten once is not a staple yet: the to-do list only falls
    # back to those when nothing has been repeated.
    repeat_first = [x for x in staples_to_repeat if x["times_logged"] >= 2] or staples_to_repeat

    since_start = [o for o in occasions
                   if sensor_start_str is None or o["eaten_at"] >= sensor_start_str]
    anchor = _anchor_breakfast(since_start) if active else None

    def _phase_status(start_d: int, end_d: int) -> str:
        if not active or day_of_sensor is None:
            return "upcoming"
        if day_of_sensor > end_d:
            return "completed"
        if day_of_sensor >= start_d:
            return "current"
        return "upcoming"

    anchor_days = [2, 7, 12]
    if anchor:
        anchor_status = "completed" if anchor["days"] >= _ANCHOR_TARGET_DAYS else "current"
    elif not active or day_of_sensor is None:
        anchor_status = "upcoming"
    elif day_of_sensor in anchor_days:
        anchor_status = "current"
    elif day_of_sensor > max(anchor_days):
        anchor_status = "completed"
    else:
        anchor_status = "upcoming"

    phases = [
        {
            "days": "1",
            "day_range": [1, 1],
            "name": "Warm-up & calibration",
            "goal": "Allow 24h for sensor stabilisation (early readings are flagged and excluded from metrics); log meals normally.",
            "status": _phase_status(1, 1),
        },
        {
            "days": "2, 7, 12",
            "anchor_days": anchor_days,
            "name": "Standard test breakfast anchor",
            "goal": (
                f"You are already repeating one: '{anchor['description']}', eaten on {anchor['days']} "
                f"day(s) so far. Keep having it on quiet mornings — the same meal on different days "
                "shows day-to-day variability and sensor drift."
                if anchor else
                "Eat the same simple reference breakfast on Days 2, 7 and 12 to check day-to-day variability and sensor drift."),
            "status": anchor_status,
        },
        {
            "days": "2-7",
            "day_range": [2, 7],
            "name": "Baseline & repeat staples",
            "goal": "Log usual meals and repeat key staples to reach 3 clean servings each for reliable personal baselines.",
            "status": _phase_status(2, 7),
        },
        {
            "days": "8-14",
            "day_range": [8, 14],
            "name": "Single N-of-1 experiment",
            "goal": "Run one focused experiment (e.g. earlier dinner, post-meal walk, or food swap) for clean on/off days.",
            "status": _phase_status(8, 14),
        },
    ]

    prep_checklist = [
        "Apply a new sensor 24 hours before you want clean baseline metrics (first 24h are flagged as warm-up).",
        "Pick one repeatable standard test breakfast to eat on Days 2, 7 and 12.",
        "Choose 3–5 everyday staple meals to log at least 3 clean times each during Days 2–7.",
        "Decide on one single N-of-1 experiment to test during Days 8–14.",
    ]

    next_actions: list[str] = []
    if not active or day_of_sensor is None:
        next_actions = list(prep_checklist)
    else:
        if in_warmup_24h or day_of_sensor == 1:
            next_actions.append(
                "Sensor is in its first-24h warm-up window; avoid drawing conclusions from today's readings and prepare your Day 2 standard test breakfast."
            )
        if anchor:
            rr = anchor["rise_range_mmol"]
            seen_txt = (f" Rise so far: +{rr[0]:g} to +{rr[1]:g} mmol/L." if rr and rr[0] != rr[1]
                        else f" Rise so far: +{rr[0]:g} mmol/L." if rr else "")
            if anchor["clean_days"] >= _ANCHOR_TARGET_DAYS:
                next_actions.append(
                    f"Anchor breakfast '{anchor['description']}' has {anchor['clean_days']} clean days — enough to compare.{seen_txt}")
            else:
                more = _ANCHOR_TARGET_DAYS - anchor["clean_days"]
                next_actions.append(
                    f"Your anchor breakfast is '{anchor['description']}' ({anchor['days']} day(s), "
                    f"{anchor['clean_days']} clean).{seen_txt} Have it on {more} more quiet morning(s): "
                    "nothing else to eat and no workout for 2 hours after.")
        elif day_of_sensor in anchor_days:
            next_actions.append(
                f"Day {day_of_sensor} anchor: log your standard test breakfast with no snacks or exercise for 2 hours after."
            )
        elif day_of_sensor < 12:
            next_anchor = next(d for d in anchor_days if d > day_of_sensor)
            next_actions.append(
                f"Next standard test breakfast anchor is on Day {next_anchor} (in {next_anchor - day_of_sensor} day(s))."
            )

        if 2 <= day_of_sensor <= 7:
            if staples_to_repeat:
                for st in repeat_first[:3]:
                    if anchor and meals.key_of(st) == meals.key_of(anchor):
                        continue  # already covered by the anchor line
                    next_actions.append(
                        f"Repeat '{st['description']}' (logged {st['times_logged']}×, {st['clean_servings']} clean — "
                        f"{st['servings_needed']} more clean serving(s) for a reliable result)."
                    )
            else:
                next_actions.append(
                    "Log staple meals cleanly (2h apart from other food and exercise) to build 3-serving baselines."
                )
        elif day_of_sensor >= 8:
            if staples_to_repeat:
                top = repeat_first[0]
                next_actions.append(
                    f"Optional: 1 quick repeat of '{top['description']}' ({top['servings_needed']} serving(s) to reliable)."
                )
            next_actions.append(
                f"Experiment phase ({days_left} day(s) left on sensor): stick to a single on/off protocol so arms stay clean."
            )

    return {
        "active": active,
        "day_of_sensor": day_of_sensor,
        "days_left": days_left,
        "in_warmup_24h": in_warmup_24h,
        "sensor_start": sensor_start_str,
        "staples_to_repeat": staples_to_repeat,
        "reliable_foods": reliable_foods,
        "phases": phases,
        "next_actions": next_actions,
        "anchor_breakfast": anchor,
        **({"so_far": _test_so_far(db_path, sess, start_local, today_str, since_start)}
           if active and start_local is not None else {}),
        **({"prep_checklist": prep_checklist} if not active else {}),
    }


# ---------------------------------------------------------------------------
# P4-2: Meal-based experiment date resolver
# ---------------------------------------------------------------------------
def resolve_meal_behavior_dates(
    db_path: str, behavior: str, start: str, end: str
) -> tuple[set[str], set[str]]:
    """Resolve a structured meal behaviour spec to ``(on_dates, eligible_dates)``.

    ``eligible_dates`` contains only calendar days where meals were actually
    logged (so unlogged days never contaminate the experiment's off-arm).
    """
    all_meals = meals.get_meals(db_path, start, end)
    by_date: dict[str, list[dict[str, Any]]] = {}
    for m in all_meals:
        by_date.setdefault(m["date"], []).append(m)

    if not by_date:
        return set(), set()

    spec = (behavior or "").strip()
    spec_lower = spec.lower()

    eligible_dates: set[str] = set(by_date.keys())
    on_dates: set[str] = set()

    # 1. last_meal_before:HH:MM (or HH)
    m_before = re.match(r"^last_meal_before\s*:\s*(\d{1,2})(?::(\d{2}))?$", spec_lower)
    if m_before:
        target_hour = int(m_before.group(1)) + int(m_before.group(2) or 0) / 60.0
        for d, day_meals in by_date.items():
            hours = [h for h in (_meal_hour(x) for x in day_meals) if h is not None]
            if not hours:
                eligible_dates.discard(d)
                continue
            if max(hours) <= target_hour + 1e-9:
                on_dates.add(d)
        return on_dates, eligible_dates

    # 2. tag:<tag>
    if spec_lower.startswith("tag:"):
        needle = spec_lower.split(":", 1)[1].strip()
        for d, day_meals in by_date.items():
            if any(needle in _meal_tags_lower(x) for x in day_meals):
                on_dates.add(d)
        return on_dates, eligible_dates

    # 3. breakfast_high_protein
    if spec_lower == "breakfast_high_protein":
        for d, day_meals in by_date.items():
            for x in day_meals:
                h = _meal_hour(x)
                prot = x.get("protein_g")
                if h is not None and h < 11.0 and prot is not None and float(prot) >= 20.0:
                    on_dates.add(d)
                    break
        return on_dates, eligible_dates

    # 4. carbs_under:<N>
    m_carbs = re.match(r"^carbs_under\s*:\s*([0-9]+(?:\.[0-9]+)?)$", spec_lower)
    if m_carbs:
        threshold = float(m_carbs.group(1))
        for d, day_meals in by_date.items():
            carbs = [float(x["carbs_g"]) for x in day_meals if x.get("carbs_g") is not None]
            if not carbs:
                eligible_dates.discard(d)
                continue
            if max(carbs) < threshold:
                on_dates.add(d)
        return on_dates, eligible_dates

    # 5. fibre_at_least:<N>
    m_fibre = re.match(r"^fibre_at_least\s*:\s*([0-9]+(?:\.[0-9]+)?)$", spec_lower)
    if m_fibre:
        threshold = float(m_fibre.group(1))
        for d, day_meals in by_date.items():
            if any(
                x.get("fibre_g") is not None and float(x["fibre_g"]) >= threshold
                for x in day_meals
            ):
                on_dates.add(d)
        return on_dates, eligible_dates

    # 6. swap:<food> or avoid:<food>
    m_swap = re.match(r"^(?:swap|avoid)\s*:\s*(.+)$", spec_lower)
    if m_swap:
        needle = m_swap.group(1).strip()
        needle_key = meals.food_key(needle)
        for d, day_meals in by_date.items():
            appeared = any(
                needle in str(x.get("description") or "").lower()
                or meals.food_key(x.get("description") or "") == needle_key
                or any(needle in t for t in _meal_tags_lower(x))
                for x in day_meals
            )
            if not appeared:
                on_dates.add(d)
        return on_dates, eligible_dates

    # 7. Fallback substring match on meal tags or description
    needle = spec_lower
    if needle:
        for d, day_meals in by_date.items():
            if any(
                needle in str(x.get("description") or "").lower()
                or any(needle in t for t in _meal_tags_lower(x))
                for x in day_meals
            ):
                on_dates.add(d)
    return on_dates, eligible_dates


# ---------------------------------------------------------------------------
# P4-1: Personal hypothesis / suggestion generator
# ---------------------------------------------------------------------------
def _checkin_energy_for_meals(
    checkins: list[dict[str, Any]], meal_list: list[dict[str, Any]]
) -> list[float]:
    """Extract energy scores from check-ins linked to or within 1–4h after meals."""
    if not checkins or not meal_list:
        return []
    meal_ids = {m.get("id") for m in meal_list if m.get("id") is not None}
    meal_times = [pd.Timestamp(m["eaten_at"]) for m in meal_list if m.get("eaten_at")]
    scores: list[float] = []
    for c in checkins:
        energy = None
        for k in ("energy", "energy_level", "energy_score"):
            if c.get(k) is not None:
                try:
                    energy = float(c[k])
                    break
                except (TypeError, ValueError):
                    pass
        if energy is None:
            continue
        if meal_ids and c.get("meal_id") in meal_ids:
            scores.append(energy)
            continue
        ts_raw = None
        for k in ("checked_at", "logged_at", "timestamp", "time", "created_at"):
            if c.get(k):
                ts_raw = str(c[k])
                break
        if ts_raw and len(ts_raw) >= 16:
            try:
                ct = pd.Timestamp(ts_raw.replace("Z", ""))
                if any(60 <= (ct - mt).total_seconds() / 60 <= 240 for mt in meal_times):
                    scores.append(energy)
            except Exception:
                pass
    return scores


def _has_post_meal_walk_activity(
    meal_time: pd.Timestamp, activities: list[dict[str, Any]]
) -> bool:
    for act in activities:
        atype = act["activity_type"]
        if not any(kw in atype for kw in _WALK_ACTIVITY_KEYWORDS):
            continue
        delta_min = (act["start"] - meal_time).total_seconds() / 60.0
        if 0.0 <= delta_min <= 60.0:
            return True
    return False


def generate_suggestions(
    db_path: str,
    start: str,
    end: str,
    biological_sex: str | None = None,
    today: str | None = None,
) -> dict[str, Any]:
    """Evaluate up to 6 concrete metabolic/sleep hypotheses and rank them."""
    _ = biological_sex  # accepted for API symmetry with cycle context
    plan = sensor_plan(db_path, today=today)
    urgency = _urgency_multiplier(plan)
    sensor_days_left = plan["days_left"] if plan.get("active") else None

    end_plus_1 = (datetime.strptime(end, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")

    meal_data = meals.analyse(db_path, start, end)
    all_meals = meal_data.get("occasions") or meal_data.get("meals", [])
    foods = meal_data.get("foods", [])
    daily_meal = meals.daily_meal_metrics(db_path, start, end)
    summaries = _load_daily_summaries(db_path, start, end_plus_1)
    overnight_map = _load_overnight_cache(db_path, start, end_plus_1)
    glucose_days = glucose.daily_metrics(db_path, start, end_plus_1)
    checkins = _load_checkins(db_path, start, end)
    activities = _load_activities(db_path, start, end)

    clean_meals = [m for m in all_meals if _is_clean_response(m)]
    suggestions: list[dict[str, Any]] = []

    def _add(
        *,
        sug_id: str,
        title: str,
        statement: str,
        n_a: int,
        n_b: int,
        effect: float,
        p_value: float | None,
        summary_txt: str,
        effect_score: float,
        ease: float,
        protocol: dict[str, Any],
    ) -> None:
        conf = _confidence_factor(n_a, n_b, p_value)
        # Two meals a side is an anecdote: with a large effect size it used
        # to outrank findings built on twenty. Keep it, ranked low, and say so.
        thin = min(n_a, n_b) < _MIN_ARM_FOR_RANK
        if thin:
            conf *= _THIN_ARM_PENALTY
            statement = f"Early signal from only {min(n_a, n_b)} meal(s) on one side — {statement[0].lower()}{statement[1:]}"
        score = round(float(effect_score) * conf * ease * urgency, 3)
        suggestions.append({
            "id": sug_id,
            "title": title,
            "statement": statement,
            "thin_evidence": thin,
            "evidence": {
                "n_arm_a": n_a,
                "n_arm_b": n_b,
                "effect": round(float(effect), 2),
                "p_value": round(p_value, 4) if p_value is not None else None,
                "summary": summary_txt,
            },
            "score": score,
            "protocol": protocol,
        })

    # ------------------------------------------------------------------
    # 1. late_dinner_sleep
    # ------------------------------------------------------------------
    late_days = [d for d, dm in daily_meal.items() if (dm.get("last_meal_hour") or 0) >= 20.0]
    early_days = [d for d, dm in daily_meal.items() if (dm.get("last_meal_hour") or 99) < 19.5]

    if len(late_days) >= 2 and len(early_days) >= 2:
        # (metric_key, label, direction_for_early, source_getter, min_raw_diff, scale, unit)
        def _get_summary_metric(day_str: str, key: str) -> float | None:
            v = summaries.get(day_str, {}).get(key)
            if v is not None:
                return float(v)
            if key == "glucose_overnight_mmol":
                gv = glucose_days.get(day_str, {}).get(key)
                return float(gv) if gv is not None else None
            return None

        def _get_overnight_metric(day_str: str, key: str) -> float | None:
            v = overnight_map.get(day_str, {}).get(key)
            return float(v) if v is not None else None

        candidates_late = [
            ("deepSleepSeconds", "deep sleep", "increase",
             lambda d: _get_summary_metric(d, "deepSleepSeconds"), 600.0, 1200.0, "min", 1 / 60.0),
            ("avgOvernightHrv", "overnight HRV", "increase",
             lambda d: _get_summary_metric(d, "avgOvernightHrv"), 3.0, 8.0, "ms", 1.0),
            ("hr_dip_pct", "overnight HR dip", "increase",
             lambda d: _get_overnight_metric(d, "hr_dip_pct"), 1.5, 4.0, "%", 1.0),
            ("glucose_overnight_mmol", "overnight glucose", "decrease",
             lambda d: _get_summary_metric(d, "glucose_overnight_mmol"), 0.25, 0.5, "mmol/L", 1.0),
        ]
        best_late = None
        for mkey, label, exp_dir, getter, min_diff, scale, unit, disp_mult in candidates_late:
            late_vals: list[float] = []
            early_vals: list[float] = []
            for d in late_days:
                nxt = (datetime.strptime(d, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
                val = getter(nxt)
                if val is not None:
                    late_vals.append(val)
            for d in early_days:
                nxt = (datetime.strptime(d, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
                val = getter(nxt)
                if val is not None:
                    early_vals.append(val)
            if len(late_vals) < 2 or len(early_vals) < 2:
                continue
            diff_early_minus_late = float(np.mean(early_vals) - np.mean(late_vals))
            # Adverse late dinner means early > late when exp_dir == "increase",
            # or early < late when exp_dir == "decrease".
            favorable = diff_early_minus_late if exp_dir == "increase" else -diff_early_minus_late
            if favorable < min_diff:
                continue
            d_val = _cohens_d(early_vals, late_vals)
            eff_score = min(3.0, abs(d_val)) if d_val is not None else min(3.0, favorable / scale)
            p_val = _welch_p(early_vals, late_vals)
            if best_late is None or eff_score > best_late[0]:
                best_late = (
                    eff_score, mkey, label, exp_dir, late_vals, early_vals,
                    diff_early_minus_late, p_val, unit, disp_mult,
                )

        if best_late is not None:
            (eff_score, mkey, label, exp_dir, late_vals, early_vals,
             diff_el, p_val, unit, disp_mult) = best_late
            disp_early = float(np.mean(early_vals)) * disp_mult
            disp_late = float(np.mean(late_vals)) * disp_mult
            disp_diff = abs(diff_el) * disp_mult
            direction_word = "higher" if exp_dir == "increase" else "lower"
            _add(
                sug_id="late_dinner_sleep",
                title="Earlier dinners for better overnight recovery",
                statement=(
                    f"Dinners before 19:30 were followed by {disp_diff:.1f} {unit} "
                    f"{direction_word} {label} than dinners at or after 20:00."
                ),
                n_a=len(early_vals),
                n_b=len(late_vals),
                effect=diff_el * disp_mult,
                p_value=p_val,
                summary_txt=(
                    f"Early (<19:30, n={len(early_vals)}): {disp_early:.1f} {unit} vs "
                    f"Late (>=20:00, n={len(late_vals)}): {disp_late:.1f} {unit}."
                ),
                effect_score=eff_score,
                ease=0.75,
                protocol={
                    "name": "early-dinner-sleep",
                    "hypothesis": f"Finishing dinner before 19:30 improves next-night {label}.",
                    "behavior": "last_meal_before:19:30",
                    "source": "meals",
                    "arms": ["Last meal before 19:30", "Last meal at or after 20:00"],
                    "days": 14,
                    "metric": mkey,
                    "expected_direction": exp_dir,
                    "lag_days": 1,
                },
            )

    # ------------------------------------------------------------------
    # 2. high_dip_or_spike_food
    # ------------------------------------------------------------------
    # "Large" is judged against this person's other meals: a food that rises
    # as much as everything else they eat is not worth swapping, and their
    # everyday breakfast used to be flagged only for being the first food
    # with three clean servings.
    def _stands_out(f: dict[str, Any]) -> bool:
        rise = f.get("median_rise_mmol") or 0.0
        if rise < 2.5:
            return False
        key = meals.key_of(f)
        others = [m["response"]["rise_mmol"] for m in clean_meals
                  if meals.key_of(m) != key]
        return len(others) < 3 or rise >= float(np.median(others)) + _SPIKE_FOOD_MARGIN_MMOL

    flagged_foods = [
        f for f in foods
        if f.get("reliable") and (
            _stands_out(f)
            or (f.get("median_dip_mmol") is not None and f["median_dip_mmol"] >= 0.5)
        )
    ]
    if flagged_foods:
        def _severity(f: dict[str, Any]) -> float:
            r_sev = (f.get("median_rise_mmol") or 0.0) / 2.5
            d_sev = (f.get("median_dip_mmol") or 0.0) / 0.5
            return max(r_sev, d_sev)

        worst = max(flagged_foods, key=_severity)
        food_name = worst["description"]
        food_key = meals.key_of(worst)
        food_meals = [m for m in clean_meals if meals.key_of(m) == food_key]
        other_meals = [m for m in clean_meals if meals.key_of(m) != food_key]

        use_dip = (
            worst.get("median_dip_mmol") is not None
            and worst["median_dip_mmol"] >= 0.5
            and (worst["median_dip_mmol"] / 0.5) >= ((worst.get("median_rise_mmol") or 0.0) / 2.5)
        )
        if use_dip:
            a_vals = [m["response"]["dip_mmol"] for m in food_meals if "dip_mmol" in m["response"]]
            b_vals = [m["response"]["dip_mmol"] for m in other_meals if "dip_mmol" in m["response"]]
            mag = float(worst["median_dip_mmol"])
            kind_txt = f"post-meal dip ({mag:.1f} mmol/L median)"
        else:
            a_vals = [m["response"]["rise_mmol"] for m in food_meals]
            b_vals = [m["response"]["rise_mmol"] for m in other_meals]
            mag = float(worst["median_rise_mmol"])
            kind_txt = f"glucose rise (+{mag:.1f} mmol/L median)"

        p_val = _welch_p(a_vals, b_vals) if len(b_vals) >= 2 else None
        d_val = _cohens_d(a_vals, b_vals) if len(b_vals) >= 2 else None
        effect = (float(np.mean(a_vals) - np.mean(b_vals)) if b_vals else mag)
        eff_score = min(3.0, abs(d_val)) if d_val is not None else min(3.0, _severity(worst))

        energy_note = ""
        other_all_meals = [m for m in all_meals if meals.key_of(m) != food_key]
        food_energy = _checkin_energy_for_meals(checkins, food_meals)
        other_energy = _checkin_energy_for_meals(checkins, other_all_meals)
        if food_energy and other_energy and np.mean(food_energy) < np.mean(other_energy):
            energy_note = (
                f" Post-meal check-in energy also averaged {np.mean(food_energy):.1f} "
                f"vs {np.mean(other_energy):.1f} after other meals."
            )

        _add(
            sug_id="high_dip_or_spike_food",
            title=f"Test swapping {food_name}",
            statement=(
                f"'{food_name}' {_how_often(worst, use_dip)} produced a large {kind_txt} across "
                f"{worst['servings']} clean servings{_range_note(worst, use_dip)}.{energy_note}"
            ),
            n_a=len(a_vals),
            n_b=len(b_vals),
            effect=effect,
            p_value=p_val,
            summary_txt=(
                f"{food_name} (n={len(a_vals)}): median rise {worst['median_rise_mmol']:.1f} mmol/L"
                + (
                    f", median dip {worst['median_dip_mmol']:.1f} mmol/L"
                    if worst.get("median_dip_mmol") is not None
                    else ""
                )
                + (f"; other meals (n={len(b_vals)})" if b_vals else "")
                + "."
                + energy_note
            ),
            effect_score=eff_score,
            ease=0.85,
            protocol={
                "name": f"swap-{_slug(food_name)}",
                "hypothesis": f"Swapping '{food_name}' for a steadier option lowers glucose variability.",
                "behavior": f"swap:{food_name.strip().lower()}",
                "source": "meals",
                "arms": [f"Days without {food_name}", f"Days eating {food_name}"],
                "days": 14,
                "metric": "glucose_cv_pct",
                "expected_direction": "decrease",
                "lag_days": 0,
            },
        )

    # ------------------------------------------------------------------
    # 3. post_meal_walk
    # ------------------------------------------------------------------
    walked_meals: list[dict[str, Any]] = []
    sedentary_meals: list[dict[str, Any]] = []
    for m in all_meals:
        resp = m.get("response")
        if not resp:
            continue
        flags = set(resp.get("flags", []))
        if "overlap" in flags:
            continue
        tags = _meal_tags_lower(m)
        t0 = pd.Timestamp(m["eaten_at"])
        is_walk = (
            ("walked after" in tags)
            or bool(m.get("walked_after"))  # ≥1000 steps in the hour after (Garmin steps)
            or _has_post_meal_walk_activity(t0, activities)
        )
        if is_walk:
            walked_meals.append(m)
        elif "exercise" not in flags:
            sedentary_meals.append(m)

    if len(walked_meals) >= 2 and len(sedentary_meals) >= 2:
        # Prefer carb-similar sedentary meals when carb macros are available.
        w_carbs = [float(m["carbs_g"]) for m in walked_meals if m.get("carbs_g") is not None]
        matched_sed = sedentary_meals
        if w_carbs:
            lo_c, hi_c = min(w_carbs) - 15.0, max(w_carbs) + 15.0
            carb_matched = [
                m for m in sedentary_meals
                if m.get("carbs_g") is not None and lo_c <= float(m["carbs_g"]) <= hi_c
            ]
            if len(carb_matched) >= 2:
                matched_sed = carb_matched

        w_rises = [float(m["response"]["rise_mmol"]) for m in walked_meals]
        s_rises = [float(m["response"]["rise_mmol"]) for m in matched_sed]
        blunting = float(np.mean(s_rises) - np.mean(w_rises))
        if blunting >= 0.3:
            d_val = _cohens_d(s_rises, w_rises)
            eff_score = min(3.0, abs(d_val)) if d_val is not None else min(3.0, blunting / 0.8)
            p_val = _welch_p(w_rises, s_rises)
            _add(
                sug_id="post_meal_walk",
                title="Short walk after meals to blunt glucose rise",
                statement=(
                    f"Meals followed by a walk rose {blunting:.1f} mmol/L less on average "
                    f"({np.mean(w_rises):.1f} vs {np.mean(s_rises):.1f} mmol/L)."
                ),
                n_a=len(w_rises),
                n_b=len(s_rises),
                effect=-blunting,
                p_value=p_val,
                summary_txt=(
                    f"Walked after (n={len(w_rises)}): {np.mean(w_rises):.1f} mmol/L rise vs "
                    f"Sedentary (n={len(s_rises)}): {np.mean(s_rises):.1f} mmol/L."
                ),
                effect_score=eff_score,
                ease=0.9,
                protocol={
                    "name": "post-meal-walk",
                    "hypothesis": "Walking within 60 minutes after meals reduces post-meal glucose spikes.",
                    "behavior": "tag:walked after",
                    "source": "meals",
                    "arms": ["Walked within 60 min after meal", "Sedentary after meal"],
                    "days": 14,
                    "metric": "glucose_cv_pct",
                    "expected_direction": "decrease",
                    "lag_days": 0,
                },
            )

    # ------------------------------------------------------------------
    # 4. breakfast_composition
    # ------------------------------------------------------------------
    hp_bfast: list[dict[str, Any]] = []
    hc_bfast: list[dict[str, Any]] = []
    for m in clean_meals:
        h = _meal_hour(m)
        if h is None or h >= 11.0:
            continue
        carbs = m.get("carbs_g")
        prot = m.get("protein_g")
        if carbs is None or prot is None:
            continue
        c, p = float(carbs), float(prot)
        if p >= 20.0 and p >= 0.4 * c:
            hp_bfast.append(m)
        elif c >= 40.0 and p < 15.0:
            hc_bfast.append(m)

    if len(hp_bfast) >= 2 and len(hc_bfast) >= 2:
        hp_rises = [float(m["response"]["rise_mmol"]) for m in hp_bfast]
        hc_rises = [float(m["response"]["rise_mmol"]) for m in hc_bfast]
        reduction = float(np.mean(hc_rises) - np.mean(hp_rises))
        if reduction >= 0.3:
            d_val = _cohens_d(hc_rises, hp_rises)
            eff_score = min(3.0, abs(d_val)) if d_val is not None else min(3.0, reduction / 0.8)
            p_val = _welch_p(hp_rises, hc_rises)
            _add(
                sug_id="breakfast_composition",
                title="Higher-protein breakfast for steadier mornings",
                statement=(
                    f"Higher-protein breakfasts (>=20g) rose {reduction:.1f} mmol/L less than "
                    f"carb-heavy breakfasts ({np.mean(hp_rises):.1f} vs {np.mean(hc_rises):.1f} mmol/L)."
                ),
                n_a=len(hp_rises),
                n_b=len(hc_rises),
                effect=-reduction,
                p_value=p_val,
                summary_txt=(
                    f"Higher-protein breakfast (n={len(hp_rises)}): {np.mean(hp_rises):.1f} mmol/L vs "
                    f"Carb-heavy (n={len(hc_rises)}): {np.mean(hc_rises):.1f} mmol/L."
                ),
                effect_score=eff_score,
                ease=0.85,
                protocol={
                    "name": "high-protein-breakfast",
                    "hypothesis": "Eating a higher-protein breakfast (>=20g) flattens morning glucose rise.",
                    "behavior": "breakfast_high_protein",
                    "source": "meals",
                    "arms": ["Higher-protein breakfast (>=20g)", "Carb-heavy breakfast"],
                    "days": 14,
                    "metric": "glucose_cv_pct",
                    "expected_direction": "decrease",
                    "lag_days": 0,
                },
            )

    # ------------------------------------------------------------------
    # 5. high_carb_meal_dip
    # ------------------------------------------------------------------
    high_carb = [m for m in clean_meals if m.get("carbs_g") is not None and float(m["carbs_g"]) >= 50.0]
    low_carb = [m for m in clean_meals if m.get("carbs_g") is not None and float(m["carbs_g"]) < 50.0]
    if len(high_carb) >= 2 and len(low_carb) >= 2:
        hi_dips = [float(m["response"]["dip_mmol"]) for m in high_carb if "dip_mmol" in m["response"]]
        lo_dips = [float(m["response"]["dip_mmol"]) for m in low_carb if "dip_mmol" in m["response"]]
        hi_rises = [float(m["response"]["rise_mmol"]) for m in high_carb]
        lo_rises = [float(m["response"]["rise_mmol"]) for m in low_carb]

        dip_diff = (float(np.mean(hi_dips) - np.mean(lo_dips))
                    if len(hi_dips) >= 2 and len(lo_dips) >= 2 else 0.0)
        rise_diff = float(np.mean(hi_rises) - np.mean(lo_rises))

        chosen_metric = None
        if len(hi_dips) >= 2 and len(lo_dips) >= 2 and dip_diff >= 0.25:
            chosen_metric = ("dip_mmol", "post-meal dip", hi_dips, lo_dips, dip_diff, 0.4)
        elif rise_diff >= 0.5:
            chosen_metric = ("rise_mmol", "glucose rise", hi_rises, lo_rises, rise_diff, 1.0)

        if chosen_metric is not None:
            _mk, m_label, a_vals, b_vals, diff_val, scale = chosen_metric
            d_val = _cohens_d(a_vals, b_vals)
            eff_score = min(3.0, abs(d_val)) if d_val is not None else min(3.0, diff_val / scale)
            p_val = _welch_p(a_vals, b_vals)
            _add(
                sug_id="high_carb_meal_dip",
                title="Keep single-meal carbs under 50g",
                statement=(
                    f"Meals with >=50g carbs showed a {diff_val:.1f} mmol/L larger {m_label} "
                    f"than meals under 50g carbs ({np.mean(a_vals):.1f} vs {np.mean(b_vals):.1f} mmol/L)."
                ),
                n_a=len(a_vals),
                n_b=len(b_vals),
                effect=diff_val,
                p_value=p_val,
                summary_txt=(
                    f">=50g carbs (n={len(a_vals)}): {np.mean(a_vals):.1f} mmol/L {m_label} vs "
                    f"<50g carbs (n={len(b_vals)}): {np.mean(b_vals):.1f} mmol/L."
                ),
                effect_score=eff_score,
                ease=0.75,
                protocol={
                    "name": "carbs-under-50g",
                    "hypothesis": f"Keeping single meals under 50g carbs reduces {m_label}.",
                    "behavior": "carbs_under:50",
                    "source": "meals",
                    "arms": ["Meals under 50g carbs", "Meals >=50g carbs"],
                    "days": 14,
                    "metric": "glucose_cv_pct",
                    "expected_direction": "decrease",
                    "lag_days": 0,
                },
            )

    # ------------------------------------------------------------------
    # 6. higher_fibre_blunting
    # ------------------------------------------------------------------
    hi_fibre = [m for m in clean_meals if m.get("fibre_g") is not None and float(m["fibre_g"]) >= 8.0]
    lo_fibre = [m for m in clean_meals if m.get("fibre_g") is not None and float(m["fibre_g"]) < 8.0]
    if len(hi_fibre) >= 2 and len(lo_fibre) >= 2:
        hf_rises = [float(m["response"]["rise_mmol"]) for m in hi_fibre]
        lf_rises = [float(m["response"]["rise_mmol"]) for m in lo_fibre]
        blunting = float(np.mean(lf_rises) - np.mean(hf_rises))
        if blunting >= 0.3:
            d_val = _cohens_d(lf_rises, hf_rises)
            eff_score = min(3.0, abs(d_val)) if d_val is not None else min(3.0, blunting / 0.8)
            p_val = _welch_p(hf_rises, lf_rises)
            _add(
                sug_id="higher_fibre_blunting",
                title="Add >=8g fibre to blunt post-meal rise",
                statement=(
                    f"Meals with >=8g fibre rose {blunting:.1f} mmol/L less than lower-fibre meals "
                    f"({np.mean(hf_rises):.1f} vs {np.mean(lf_rises):.1f} mmol/L)."
                ),
                n_a=len(hf_rises),
                n_b=len(lf_rises),
                effect=-blunting,
                p_value=p_val,
                summary_txt=(
                    f">=8g fibre (n={len(hf_rises)}): {np.mean(hf_rises):.1f} mmol/L rise vs "
                    f"<8g fibre (n={len(lf_rises)}): {np.mean(lf_rises):.1f} mmol/L."
                ),
                effect_score=eff_score,
                ease=0.85,
                protocol={
                    "name": "higher-fibre-meals",
                    "hypothesis": "Including at least 8g of fibre in meals blunts post-meal glucose rise.",
                    "behavior": "fibre_at_least:8",
                    "source": "meals",
                    "arms": ["Meals with >=8g fibre", "Meals with <8g fibre"],
                    "days": 14,
                    "metric": "glucose_cv_pct",
                    "expected_direction": "decrease",
                    "lag_days": 0,
                },
            )

    suggestions.sort(key=lambda item: (-item["score"], item["id"]))
    return {
        "available": bool(suggestions),
        "start": start,
        "end": end,
        "sensor_days_left": sensor_days_left,
        "suggestions": suggestions,
    }


# ---------------------------------------------------------------------------
# P4-4: Per-user Ridge regression meal response predictor
# ---------------------------------------------------------------------------
def _fit_ridge(
    X: np.ndarray, y: np.ndarray, alpha: float = 1.0
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Standardise X and fit Ridge with an unpenalised intercept."""
    mu = X.mean(axis=0)
    sigma = X.std(axis=0)
    sigma = np.where(sigma > 1e-8, sigma, 1.0)
    Xs = (X - mu) / sigma
    Xd = np.column_stack([np.ones(len(Xs)), Xs])
    penalty = alpha * np.eye(Xd.shape[1])
    penalty[0, 0] = 0.0  # leave intercept unpenalised
    w = np.linalg.solve(Xd.T @ Xd + penalty, Xd.T @ y)
    return w, mu, sigma


def _predict_ridge(
    X: np.ndarray, w: np.ndarray, mu: np.ndarray, sigma: np.ndarray
) -> np.ndarray:
    Xs = (X - mu) / sigma
    Xd = np.column_stack([np.ones(len(Xs)), Xs])
    return Xd @ w


def _cv_mae_baseline(y: np.ndarray, k: int = 5) -> float:
    """Cross-validated MAE of always predicting the training-fold median — the
    "just guess your usual rise" yardstick the model has to beat. Same folds
    as ``_cv_mae_ridge``."""
    n = len(y)
    folds = min(k, n)
    order = np.random.default_rng(42).permutation(n)
    fold_ids = np.arange(n) % folds
    errs = [
        np.abs(y[order[fold_ids == f]] - float(np.median(y[order[fold_ids != f]])))
        for f in range(folds)
    ]
    return float(np.mean(np.concatenate(errs)))


def _cv_mae_ridge(X: np.ndarray, y: np.ndarray, k: int = 5, alpha: float = 1.0) -> float:
    """Deterministic k-fold cross-validated MAE (no standardisation leakage)."""
    n = len(y)
    folds = min(k, n)
    rng = np.random.default_rng(42)
    order = rng.permutation(n)
    fold_ids = np.arange(n) % folds
    abs_errs: list[np.ndarray] = []
    for f in range(folds):
        val_idx = order[fold_ids == f]
        tr_idx = order[fold_ids != f]
        w, mu, sigma = _fit_ridge(X[tr_idx], y[tr_idx], alpha=alpha)
        preds = _predict_ridge(X[val_idx], w, mu, sigma)
        abs_errs.append(np.abs(preds - y[val_idx]))
    return float(np.mean(np.concatenate(abs_errs)))


def _meal_date_bounds(db_path: str) -> tuple[str, str] | None:
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            row = conn.execute("SELECT MIN(date), MAX(date) FROM meals").fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    if not row or not row[0] or not row[1]:
        return None
    return str(row[0]), str(row[1])


def fit_and_predict_meal_response(
    db_path: str, target_meal: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Fit a personal Ridge model for post-meal rise & dip (requires >=30 clean meals)."""
    bounds = _meal_date_bounds(db_path)
    if bounds is None:
        return {"available": False, "n_meals": 0, "needed": MIN_MODEL_MEALS}

    min_date, max_date = bounds
    analysis = meals.analyse(db_path, min_date, max_date)
    summaries = _load_daily_summaries(db_path, min_date, max_date)

    eligible: list[dict[str, Any]] = [
        m for m in (analysis.get("occasions") or analysis.get("meals", []))
        if _is_clean_response(m) and m.get("carbs_g") is not None
    ]
    n = len(eligible)
    if n < MIN_MODEL_MEALS:
        return {"available": False, "n_meals": n, "needed": MIN_MODEL_MEALS - n}

    sleep_vals: list[float] = []
    for m in eligible:
        sc = summaries.get(m["date"], {}).get("sleepScore")
        if sc is not None:
            try:
                sleep_vals.append(float(sc))
            except (TypeError, ValueError):
                pass
    sleep_median = float(np.median(sleep_vals)) if sleep_vals else 75.0

    def _featurise(m: dict[str, Any]) -> np.ndarray:
        hour = m.get("hour_of_day")
        if hour is None:
            hour = _meal_hour(m)
        if hour is None:
            hour = 12.0
        sleep_sc = m.get("prev_sleep_score")
        if sleep_sc is None:
            d_key = m.get("date") or (str(m["eaten_at"])[:10] if m.get("eaten_at") else None)
            if d_key and summaries.get(d_key, {}).get("sleepScore") is not None:
                sleep_sc = summaries[d_key]["sleepScore"]
            else:
                sleep_sc = sleep_median
        # Either signal counts: Garmin steps (≥1000 in the hour after) or the
        # user's own "walked after" tag — steps can miss a walk without the watch.
        walked = 1.0 if (bool(m.get("walked_after")) or "walked after" in _meal_tags_lower(m)) else 0.0
        return np.array([
            float(m.get("carbs_g") or 0.0),
            float(m.get("sugar_g") or 0.0),
            float(m.get("fibre_g") or 0.0),
            float(m.get("protein_g") or 0.0),
            float(m.get("fat_g") or 0.0),
            float(hour),
            float(sleep_sc),
            walked,
        ], dtype=float)

    X = np.vstack([_featurise(m) for m in eligible])
    y_rise = np.array([float(m["response"]["rise_mmol"]) for m in eligible], dtype=float)

    w_rise, mu_rise, sig_rise = _fit_ridge(X, y_rise, alpha=1.0)
    rise_mae = _cv_mae_ridge(X, y_rise, k=5, alpha=1.0)
    rise_baseline_mae = _cv_mae_baseline(y_rise, k=5)

    dip_mask = np.array(["dip_mmol" in m["response"] for m in eligible], dtype=bool)
    n_dip = int(dip_mask.sum())
    dip_model: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None
    dip_mae: float | None = None
    if n_dip >= MIN_MODEL_MEALS:
        X_dip = X[dip_mask]
        y_dip = np.array(
            [float(m["response"]["dip_mmol"]) for m in eligible if "dip_mmol" in m["response"]],
            dtype=float,
        )
        dip_model = _fit_ridge(X_dip, y_dip, alpha=1.0)
        dip_mae = _cv_mae_ridge(X_dip, y_dip, k=5, alpha=1.0)

    out: dict[str, Any] = {
        "available": True,
        "n_meals": n,
        "features": list(_FEATURE_NAMES),
        "rise_cv_mae_mmol": round(rise_mae, 2),
        # Error of always guessing the median rise; when the model is not
        # clearly better, its predictions add nothing over "your usual".
        "rise_baseline_mae_mmol": round(rise_baseline_mae, 2),
        "beats_baseline": bool(rise_mae < 0.95 * rise_baseline_mae),
        "dip_cv_mae_mmol": round(dip_mae, 2) if dip_mae is not None else None,
        "dip_n_meals": n_dip,
        "feature_weights": {
            name: round(float(coef), 3)
            for name, coef in zip(_FEATURE_NAMES, w_rise[1:])
        },
    }

    if target_meal is not None:
        x_t = _featurise(target_meal).reshape(1, -1)
        pred_rise = max(0.0, float(_predict_ridge(x_t, w_rise, mu_rise, sig_rise)[0]))
        pred_dip: float | None = None
        if dip_model is not None:
            pred_dip = max(0.0, float(_predict_ridge(x_t, *dip_model)[0]))
        out["prediction"] = {
            "predicted_rise_mmol": round(pred_rise, 2),
            "predicted_dip_mmol": round(pred_dip, 2) if pred_dip is not None else None,
            "is_prediction": True,
            "model_mae_mmol": round(rise_mae, 2),
            "baseline_mae_mmol": round(rise_baseline_mae, 2),
            "beats_baseline": bool(rise_mae < 0.95 * rise_baseline_mae),
            "dip_model_mae_mmol": round(dip_mae, 2) if dip_mae is not None else None,
        }

    return out


# ---------------------------------------------------------------------------
# P4-5: Cycle-phase glucose context (strictly female-gated)
# ---------------------------------------------------------------------------
def _normalise_phase(raw: Any) -> str | None:
    if not raw:
        return None
    return _PHASE_ALIASES.get(str(raw).strip().lower())


def cycle_glucose_context(
    db_path: str, start: str, end: str, biological_sex: str | None = None
) -> dict[str, Any]:
    """Stratify daily glucose and post-meal responses by menstrual cycle phase.

    Strictly gated on ``biological_sex == 'female'`` and framed neutrally as
    normal physiological context (never diagnostic).
    """
    if (biological_sex or "").strip().lower() != "female":
        return {"available": False, "reason": "not_applicable"}

    try:
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            rows = conn.execute(
                "SELECT date, current_cycle_phase FROM menstrual_cycle "
                "WHERE date >= ? AND date <= ? ORDER BY date",
                (start, end),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return {"available": False, "reason": "no_cycle_data"}

    date_to_phase: dict[str, str] = {}
    for d, raw_phase in rows:
        phase = _normalise_phase(raw_phase)
        if phase is not None:
            date_to_phase[str(d)] = phase

    if not date_to_phase:
        return {"available": False, "reason": "no_cycle_data"}

    summaries = _load_daily_summaries(db_path, start, end)
    g_daily = glucose.daily_metrics(db_path, start, end)
    meal_data = meals.analyse(db_path, start, end)

    by_phase_days: dict[str, list[dict[str, Any]]] = {p: [] for p in _CANONICAL_PHASES}
    for d, phase in date_to_phase.items():
        merged: dict[str, Any] = {}
        if d in g_daily:
            merged.update(g_daily[d])
        if d in summaries:
            for k in ("glucose_mean_mmol", "glucose_cv_pct", "glucose_tir_pct"):
                if summaries[d].get(k) is not None:
                    merged[k] = summaries[d][k]
        if any(merged.get(k) is not None for k in ("glucose_mean_mmol", "glucose_cv_pct", "glucose_tir_pct")):
            by_phase_days[phase].append(merged)

    by_phase_meals: dict[str, list[dict[str, Any]]] = {p: [] for p in _CANONICAL_PHASES}
    for m in meal_data.get("occasions") or meal_data.get("meals", []):
        if not _is_clean_response(m):
            continue
        phase = date_to_phase.get(m["date"])
        if phase is not None:
            by_phase_meals[phase].append(m["response"])

    def _med(vals: list[float], nd: int = 2) -> float | None:
        return round(float(np.median(vals)), nd) if vals else None

    phases_out: dict[str, dict[str, Any]] = {}
    for phase in _CANONICAL_PHASES:
        day_rows = by_phase_days[phase]
        meal_rows = by_phase_meals[phase]
        if not day_rows and not meal_rows:
            continue
        means = [float(r["glucose_mean_mmol"]) for r in day_rows if r.get("glucose_mean_mmol") is not None]
        cvs = [float(r["glucose_cv_pct"]) for r in day_rows if r.get("glucose_cv_pct") is not None]
        tirs = [float(r["glucose_tir_pct"]) for r in day_rows if r.get("glucose_tir_pct") is not None]
        rises = [float(r["rise_mmol"]) for r in meal_rows if r.get("rise_mmol") is not None]
        dips = [float(r["dip_mmol"]) for r in meal_rows if r.get("dip_mmol") is not None]
        phases_out[phase] = {
            "phase": phase,
            "n_days": len(day_rows),
            "n_meals": len(meal_rows),
            "median_mean_mmol": _med(means, 2),
            "median_cv_pct": _med(cvs, 1),
            "median_tir_pct": _med(tirs, 1),
            "median_meal_rise_mmol": _med(rises, 2),
            "median_meal_dip_mmol": _med(dips, 2),
        }

    if not phases_out:
        return {"available": False, "reason": "no_glucose_data"}

    comparison: dict[str, Any] | None = None
    foll = phases_out.get("follicular")
    lut = phases_out.get("luteal")
    if foll and lut:
        enough_days = foll["n_days"] >= 3 and lut["n_days"] >= 3
        enough_meals = foll["n_meals"] >= 3 and lut["n_meals"] >= 3
        if enough_days or enough_meals:
            mean_delta = (
                round(lut["median_mean_mmol"] - foll["median_mean_mmol"], 2)
                if enough_days and lut["median_mean_mmol"] is not None and foll["median_mean_mmol"] is not None
                else None
            )
            cv_delta = (
                round(lut["median_cv_pct"] - foll["median_cv_pct"], 1)
                if enough_days and lut["median_cv_pct"] is not None and foll["median_cv_pct"] is not None
                else None
            )
            rise_delta = (
                round(lut["median_meal_rise_mmol"] - foll["median_meal_rise_mmol"], 2)
                if enough_meals and lut["median_meal_rise_mmol"] is not None and foll["median_meal_rise_mmol"] is not None
                else None
            )
            parts: list[str] = []
            if mean_delta is not None:
                dir_w = "higher" if mean_delta >= 0 else "lower"
                parts.append(
                    f"median daily glucose was {abs(mean_delta):.2f} mmol/L {dir_w} "
                    f"in the luteal phase ({lut['median_mean_mmol']:.2f} vs "
                    f"{foll['median_mean_mmol']:.2f} mmol/L; n={lut['n_days']} vs {foll['n_days']} days)"
                )
            if rise_delta is not None:
                dir_w = "higher" if rise_delta >= 0 else "lower"
                parts.append(
                    f"median post-meal rise was {abs(rise_delta):.2f} mmol/L {dir_w} "
                    f"({lut['median_meal_rise_mmol']:.2f} vs {foll['median_meal_rise_mmol']:.2f} mmol/L; "
                    f"n={lut['n_meals']} vs {foll['n_meals']} meals)"
                )
            summary_text = (
                "Across your logged cycle phases, " + "; ".join(parts) + ". "
                "Modest luteal-phase shifts in glucose response are normal physiology "
                "and useful context when comparing the same meal at different times of the month."
                if parts else
                "Follicular and luteal phases have been compared as physiological context."
            )
            comparison = {
                "mean_glucose_delta_mmol": mean_delta,
                "cv_delta_pct": cv_delta,
                "meal_rise_delta_mmol": rise_delta,
                "follicular_days": foll["n_days"],
                "luteal_days": lut["n_days"],
                "follicular_meals": foll["n_meals"],
                "luteal_meals": lut["n_meals"],
                "summary": summary_text,
            }

    return {
        "available": True,
        "start": start,
        "end": end,
        "phases": phases_out,
        "follicular_vs_luteal": comparison,
        "note": (
            "Cycle-phase glucose patterns are shown purely as personal physiological "
            "context — normal hormonal variation across the month can shift baseline "
            "and post-meal glucose independent of food choices."
        ),
    }
