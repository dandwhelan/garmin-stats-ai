"""When food is normally eaten, and what — so the meal form can guess.

The ``meals`` table is the log: every row already carries the local time and
therefore the weekday. Nothing is stored twice; this module reads that table
and answers two questions for a given moment:

* ``usual_meals`` — which foods is this user most likely logging **now**
  (this hour, this weekday), ranked, each with one portion's usual macros
  and the foods it is normally eaten with.
* ``eating_habits`` — the pattern itself: per weekday, the times of day a
  sitting normally happens and how often, plus a 7 × 24 count grid.

No model call, no network. A food's score is the sum over its past logs of
``recency × closeness in time of day × same kind of day``, so a breakfast
eaten every weekday at 08:00 outranks last night's one-off dinner at 08:05
on a Thursday, and drops down the list on a Saturday afternoon.
"""

from __future__ import annotations

import math
import sqlite3
from datetime import datetime, timedelta
from typing import Any

import numpy as np

from garmin_insights.insights import meals as _meals

HABIT_DAYS = 180
_RECENCY_HALF_LIFE_DAYS = 45.0
# How close in clock time a past log has to be to count for "now".
_TIME_SIGMA_H = 1.5
# Same weekday counts in full, the same kind of day (weekday / weekend) a
# little less, and the other kind a quarter: ten weekday breakfasts must not
# outvote four weekend ones on a Saturday.
_DAY_SAME, _DAY_KIND, _DAY_OTHER = 1.0, 0.7, 0.25
# Keeps a much-logged food on the list at an hour it has never been eaten.
_BASE_WEIGHT = 0.04
# A food already logged this close to the moment asked about is not offered.
_ALREADY_LOGGED_MIN = 90
# "Usually with": eaten together at least this often, in this share of sittings.
_WITH_MIN_N = 2
_WITH_MIN_SHARE = 0.4
# A weekday slot is a habit once it has been seen this often.
_HABIT_MIN_N = 2
_HABIT_MIN_SHARE = 0.4
_KIND_MIN_DAYS = 2      # logged weekdays (or weekend days) before they stand alone

SLOTS = ("morning", "midday", "afternoon", "evening", "late")
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def slot_of(hour: float) -> str:
    """Part of the day for a decimal local hour."""
    if 5 <= hour < 11:
        return "morning"
    if 11 <= hour < 15:
        return "midday"
    if 15 <= hour < 17.5:
        return "afternoon"
    if 17.5 <= hour < 22:
        return "evening"
    return "late"


def _parse(at: str | None) -> datetime:
    if at:
        try:
            return datetime.strptime(_meals.normalise_eaten_at(at), "%Y-%m-%dT%H:%M")
        except ValueError:
            pass
    return datetime.now().replace(second=0, microsecond=0)


def _hour(dt: datetime) -> float:
    return dt.hour + dt.minute / 60


def _hhmm(hour: float) -> str:
    total = int(round(hour * 60)) % (24 * 60)
    return f"{total // 60:02d}:{total % 60:02d}"


def _hour_gap(a: float, b: float) -> float:
    """Hours between two clock times, the short way round midnight."""
    d = abs(a - b) % 24
    return min(d, 24 - d)


def _circular_median(hours: list[float]) -> float:
    """Median clock time that survives midnight (23:30 and 00:30 → 00:00)."""
    if not hours:
        return 0.0
    ang = np.array(hours) / 24 * 2 * math.pi
    centre = math.atan2(float(np.sin(ang).mean()), float(np.cos(ang).mean())) / (2 * math.pi) * 24
    offsets = [((h - centre + 12) % 24) - 12 for h in hours]
    return (centre + float(np.median(offsets))) % 24


def _rows(db_path: str, since: str, until: str) -> list[dict[str, Any]]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM meals WHERE date >= ? AND date <= ? ORDER BY eaten_at, id",
            (since, until),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()
    out = []
    for r in rows:
        d = {k: r[k] for k in r.keys()}
        try:
            d["_dt"] = datetime.strptime(str(d["eaten_at"])[:16], "%Y-%m-%dT%H:%M")
        except ValueError:
            continue
        d["_key"] = _meals.food_key(d["description"])
        out.append(d)
    return out


def _sittings(rows: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Rows grouped into sittings, as the meal analysis groups them."""
    groups: list[list[dict[str, Any]]] = []
    for r in rows:
        if groups and (r["_dt"] - groups[-1][0]["_dt"]).total_seconds() / 60 <= _meals._OCCASION_MIN:
            groups[-1].append(r)
        else:
            groups.append([r])
    return groups


def _day_weight(a: int, b: int) -> float:
    if a == b:
        return _DAY_SAME
    return _DAY_KIND if (a >= 5) == (b >= 5) else _DAY_OTHER


def _per_portion(rows: list[dict[str, Any]]) -> dict[str, float]:
    out: dict[str, float] = {}
    for f in _meals.MACRO_FIELDS:
        vals = [r[f] / (r.get("servings") or 1) for r in rows if r.get(f) is not None]
        if vals:
            out[f] = round(float(np.median(vals)), 1)
    return out


def usual_meals(db_path: str, at: str | None = None, limit: int = 8,
                days: int = HABIT_DAYS) -> list[dict[str, Any]]:
    """Foods ranked by how likely they are at local time ``at`` (default now).

    Each entry is ready for the meal form: ``description`` (as last typed),
    ``short``, one portion's median macros with ``servings: 1``, ``n`` logs,
    ``usual_time`` (the food's usual clock time in this part of the day, else
    overall), ``days`` (logs per weekday, Monday first), ``fits`` (``now`` when
    it has been eaten around this time before, else ``often``) and ``with``
    (descriptions it is normally eaten alongside).
    """
    when = _parse(at)
    since = (when - timedelta(days=days)).strftime("%Y-%m-%d")
    rows = _rows(db_path, since, when.strftime("%Y-%m-%d"))
    if not rows:
        return []
    h, wd = _hour(when), when.weekday()

    groups: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        groups.setdefault(r["_key"], []).append(r)

    # Which foods share a sitting, counted once per sitting.
    sat: dict[str, int] = {}
    together: dict[str, dict[str, int]] = {}
    for sitting in _sittings(rows):
        keys = {r["_key"] for r in sitting}
        for k in keys:
            sat[k] = sat.get(k, 0) + 1
            for other in keys - {k}:
                together.setdefault(k, {})[other] = together.setdefault(k, {}).get(other, 0) + 1

    scored: list[tuple[float, float, dict[str, Any]]] = []
    for key, rs in groups.items():
        if any(abs((r["_dt"] - when).total_seconds()) / 60 <= _ALREADY_LOGGED_MIN for r in rs):
            continue
        score = near = 0.0
        for r in rs:
            age = max(0.0, (when - r["_dt"]).total_seconds() / 86400)
            recency = 0.5 ** (age / _RECENCY_HALF_LIFE_DAYS)
            gap = _hour_gap(_hour(r["_dt"]), h)
            time_w = math.exp(-(gap * gap) / (2 * _TIME_SIGMA_H ** 2))
            fit = recency * time_w * _day_weight(r["_dt"].weekday(), wd)
            near += fit
            score += fit + _BASE_WEIGHT * recency
        latest = rs[-1]
        slot = slot_of(h)
        in_slot = [_hour(r["_dt"]) for r in rs if slot_of(_hour(r["_dt"])) == slot]
        by_day = [0] * 7
        for r in rs:
            by_day[r["_dt"].weekday()] += 1
        item: dict[str, Any] = {
            "description": latest["description"],
            "short": _meals.display_name(latest["description"]),
            "servings": 1,
            **_per_portion(rs),
            "n": len(rs),
            "usual_time": _hhmm(_circular_median(in_slot or [_hour(r["_dt"]) for r in rs])),
            "days": by_day,
            "fits": "now" if near >= 0.25 else "often",
            "_key": key,
        }
        tags = [t for t in str(latest.get("tags") or "").split(",") if t]
        if tags:
            item["tags"] = tags
        scored.append((score, latest["_dt"].timestamp(), item))

    scored.sort(key=lambda s: (-s[0], -s[1]))
    names = {k: rs[-1]["description"] for k, rs in groups.items()}
    out = []
    for score, _, item in scored[:limit]:
        key = item.pop("_key")
        partners = sorted(
            ((n, other) for other, n in together.get(key, {}).items()
             if n >= _WITH_MIN_N and n / sat[key] >= _WITH_MIN_SHARE),
            reverse=True,
        )
        if partners:
            item["with"] = [names[other] for _, other in partners[:3]]
        item["score"] = round(score, 3)
        out.append(item)
    return out


def eating_habits(db_path: str, at: str | None = None, days: int = HABIT_DAYS) -> dict[str, Any]:
    """The pattern in the meal log: when sittings normally happen.

    ``by_weekday`` — for each weekday (``"0"`` Monday … ``"6"`` Sunday) the
    parts of the day a sitting has been logged in, each with the usual clock
    ``time``, ``n`` sittings and ``share`` of that weekday's logged days.
    ``today`` — the entries for the weekday of ``at`` that are habits
    (seen ≥2 times on ≥40% of those days), each marked ``logged`` when a
    sitting already sits in that slot on the day asked about; ``next`` is the
    first habit still to come. ``grid`` is sittings per weekday × hour.
    """
    when = _parse(at)
    since = (when - timedelta(days=days)).strftime("%Y-%m-%d")
    rows = _rows(db_path, since, when.strftime("%Y-%m-%d"))
    sittings = _sittings(rows)
    today = when.strftime("%Y-%m-%d")

    logged_days: dict[int, set[str]] = {}
    slots: dict[int, dict[str, list[datetime]]] = {}
    grid = [[0] * 24 for _ in range(7)]
    today_slots: set[str] = set()
    for sitting in sittings:
        first = sitting[0]["_dt"]
        date = first.strftime("%Y-%m-%d")
        slot = slot_of(_hour(first))
        if date == today:
            # Today is still being written: it says what is done, not what is usual.
            today_slots.add(slot)
            continue
        w = first.weekday()
        logged_days.setdefault(w, set()).add(date)
        slots.setdefault(w, {}).setdefault(slot, []).append(first)
        grid[w][first.hour] += 1

    by_weekday: dict[str, list[dict[str, Any]]] = {}
    for w in range(7):
        n_days = len(logged_days.get(w, ()))
        entries = []
        for slot in SLOTS:
            times = slots.get(w, {}).get(slot)
            if not times:
                continue
            n_dates = len({t.strftime("%Y-%m-%d") for t in times})
            entries.append({
                "slot": slot,
                "time": _hhmm(_circular_median([_hour(t) for t in times])),
                "n": len(times),
                "share": round(n_dates / n_days, 2) if n_days else 0.0,
            })
        if entries:
            by_weekday[str(w)] = entries

    w = when.weekday()
    habits = [
        {**e, "logged": e["slot"] in today_slots}
        for e in by_weekday.get(str(w), [])
        if e["n"] >= _HABIT_MIN_N and e["share"] >= _HABIT_MIN_SHARE
    ]
    basis = "weekday"
    if not habits:
        # One Thursday is not a habit; the same kind of day pooled may be.
        # A single logged weekend day is not a weekend habit either: with
        # under two days of this kind, every logged day is pooled.
        kind = [d for d in range(7) if (d >= 5) == (w >= 5)]
        basis = "weekend" if w >= 5 else "weekdays"
        if sum(len(logged_days.get(d, ())) for d in kind) < _KIND_MIN_DAYS:
            kind, basis = list(range(7)), "all"
        n_days = sum(len(logged_days.get(d, ())) for d in kind)
        for slot in SLOTS:
            times = [t for d in kind for t in slots.get(d, {}).get(slot, [])]
            n_dates = len({t.strftime("%Y-%m-%d") for t in times})
            if len(times) >= _HABIT_MIN_N and n_days and n_dates / n_days >= _HABIT_MIN_SHARE:
                habits.append({
                    "slot": slot,
                    "time": _hhmm(_circular_median([_hour(t) for t in times])),
                    "n": len(times),
                    "share": round(n_dates / n_days, 2),
                    "logged": slot in today_slots,
                })
    now_h = _hour(when)
    upcoming = [e for e in habits if not e["logged"]
                and int(e["time"][:2]) + int(e["time"][3:]) / 60 >= now_h - 1]
    return {
        "weekday": WEEKDAYS[w],
        "basis": basis if habits else None,
        "today": habits,
        "next": upcoming[0] if upcoming else None,
        "by_weekday": by_weekday,
        "grid": grid,
        "days_logged": sum(len(v) for v in logged_days.values()),
        "sittings": sum(len(t) for d in slots.values() for t in d.values()),
        "window_days": days,
    }
