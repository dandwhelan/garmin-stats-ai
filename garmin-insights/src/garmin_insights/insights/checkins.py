"""Subjective energy / focus / hunger / mood check-ins.

Quick 1-5 ratings logged through the Journal tab (especially 2-3 h after a
meal) so post-meal glucose dips and rises can be tested against how the user
actually felt.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS checkins (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    checked_at TEXT NOT NULL,
    date TEXT NOT NULL,
    energy INTEGER NOT NULL,
    focus INTEGER,
    hunger INTEGER,
    mood INTEGER,
    note TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_checkins_date ON checkins (date);
"""

SUMMARY_KEYS = ("checkin_energy_mean", "afternoon_energy")
RATING_FIELDS = ("energy", "focus", "hunger", "mood")

_NUDGE_MIN_MINUTES = 120
_NUDGE_MAX_MINUTES = 210
_AFTERNOON_HOURS = (12, 18)


def _conn(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_SQL)
    return conn


def ensure_schema(db_path: str) -> None:
    conn = _conn(db_path)
    try:
        conn.commit()
    finally:
        conn.close()


def normalise_checked_at(value: str) -> str:
    """Accept ``YYYY-MM-DDTHH:MM[:SS]`` (local) → ``YYYY-MM-DDTHH:MM``."""
    try:
        dt = datetime.fromisoformat(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(f"checked_at must be a local ISO datetime, got {value!r}") from None
    if dt.tzinfo is not None:  # convert to local wall clock
        dt = dt.astimezone().replace(tzinfo=None)
    return dt.strftime("%Y-%m-%dT%H:%M")


def _clean_rating(value: Any, field: str, required: bool = False) -> int | None:
    if value is None or value == "":
        if required:
            raise ValueError(f"{field} is required and must be an integer 1..5")
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field} must be an integer 1..5, got {value!r}")
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"{field} must be an integer 1..5, got {value!r}")
        iv = int(value)
    elif isinstance(value, int):
        iv = value
    else:
        try:
            iv = int(str(value).strip())
        except (TypeError, ValueError):
            raise ValueError(f"{field} must be an integer 1..5, got {value!r}") from None
    if not 1 <= iv <= 5:
        raise ValueError(f"{field} must be between 1 and 5, got {iv}")
    return iv


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {k: row[k] for k in row.keys() if row[k] is not None}


def save_checkin(
    db_path: str, checkin: dict[str, Any], checkin_id: int | None = None
) -> int:
    checked_at = normalise_checked_at(checkin.get("checked_at", ""))
    energy = _clean_rating(checkin.get("energy"), "energy", required=True)
    focus = _clean_rating(checkin.get("focus"), "focus", required=False)
    hunger = _clean_rating(checkin.get("hunger"), "hunger", required=False)
    mood = _clean_rating(checkin.get("mood"), "mood", required=False)
    raw_note = checkin.get("note")
    note = str(raw_note).strip()[:500] if raw_note is not None else ""
    note_val = note or None

    values = (checked_at, checked_at[:10], energy, focus, hunger, mood, note_val)
    conn = _conn(db_path)
    try:
        if checkin_id is None:
            cur = conn.execute(
                "INSERT INTO checkins (checked_at, date, energy, focus, hunger, mood, note) "
                "VALUES (?,?,?,?,?,?,?)",
                values,
            )
            conn.commit()
            return int(cur.lastrowid)
        cur = conn.execute(
            "UPDATE checkins SET checked_at=?, date=?, energy=?, focus=?, hunger=?, mood=?, note=? "
            "WHERE id=?",
            (*values, checkin_id),
        )
        conn.commit()
        if cur.rowcount == 0:
            raise KeyError(checkin_id)
        return checkin_id
    finally:
        conn.close()


def get_checkin(db_path: str, checkin_id: int) -> dict[str, Any] | None:
    conn = _conn(db_path)
    try:
        row = conn.execute("SELECT * FROM checkins WHERE id = ?", (checkin_id,)).fetchone()
    finally:
        conn.close()
    return _row_to_dict(row) if row is not None else None


def get_checkins(db_path: str, start: str, end: str) -> list[dict[str, Any]]:
    """Check-ins on local dates [start, end], oldest first."""
    conn = _conn(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM checkins WHERE date >= ? AND date <= ? ORDER BY checked_at",
            (start, end),
        ).fetchall()
    finally:
        conn.close()
    return [_row_to_dict(r) for r in rows]


def delete_checkin(db_path: str, checkin_id: int) -> bool:
    conn = _conn(db_path)
    try:
        cur = conn.execute("DELETE FROM checkins WHERE id = ?", (checkin_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def daily_checkin_metrics(
    db_path: str, start: str, end: str
) -> dict[str, dict[str, Any]]:
    """``{date: {checkin_energy_mean, afternoon_energy?, checkins_logged}}``.

    ``afternoon_energy`` is the mean energy for check-ins with local hour in
    ``[12, 18)`` and is omitted when a day has no afternoon check-ins.
    """
    by_day: dict[str, list[tuple[int, int]]] = {}
    for c in get_checkins(db_path, start, end):
        hour = int(c["checked_at"][11:13])
        by_day.setdefault(c["date"], []).append((hour, int(c["energy"])))

    out: dict[str, dict[str, Any]] = {}
    for day, items in by_day.items():
        all_e = [e for _, e in items]
        pm_e = [e for h, e in items if _AFTERNOON_HOURS[0] <= h < _AFTERNOON_HOURS[1]]
        entry: dict[str, Any] = {
            "checkin_energy_mean": round(sum(all_e) / len(all_e), 2),
            "checkins_logged": len(all_e),
        }
        if pm_e:
            entry["afternoon_energy"] = round(sum(pm_e) / len(pm_e), 2)
        out[day] = entry
    return out


def pending_meal_nudge(
    db_path: str, now: datetime | None = None
) -> dict[str, Any] | None:
    """Prompt for a check-in when the latest meal was 120-210 min ago without one."""
    if now is None:
        now_local = datetime.now()
    elif now.tzinfo is not None:
        now_local = now.astimezone().replace(tzinfo=None)
    else:
        now_local = now

    now_iso = now_local.strftime("%Y-%m-%dT%H:%M")
    conn = _conn(db_path)
    try:
        try:
            meal = conn.execute(
                "SELECT id, description, eaten_at FROM meals "
                "WHERE eaten_at <= ? ORDER BY eaten_at DESC LIMIT 1",
                (now_iso,),
            ).fetchone()
        except sqlite3.OperationalError:
            return None
        if meal is None:
            return None

        eaten_at = meal["eaten_at"]
        try:
            eaten_dt = datetime.fromisoformat(eaten_at)
        except (TypeError, ValueError):
            return None

        minutes_ago = (now_local - eaten_dt).total_seconds() / 60.0
        if not (_NUDGE_MIN_MINUTES <= minutes_ago <= _NUDGE_MAX_MINUTES):
            return None

        has_checkin = conn.execute(
            "SELECT 1 FROM checkins WHERE checked_at > ? LIMIT 1",
            (eaten_at,),
        ).fetchone()
        if has_checkin is not None:
            return None

        return {
            "meal_id": int(meal["id"]),
            "description": meal["description"],
            "eaten_at": eaten_at,
            "minutes_ago": int(minutes_ago),
        }
    finally:
        conn.close()
