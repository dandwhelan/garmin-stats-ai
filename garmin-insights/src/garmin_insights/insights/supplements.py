"""Supplement log — one-tap Morning / Night presets from the Journal tab.

Each row is one supplement taken at a local wall-clock time. Per day they
surface in two places:

* ``daily_summaries`` metrics get ``supplements`` — the sorted names taken
  that day as one comma-separated string (text, like ``note``, so numeric
  scans skip it) — so the agent and the portable prompt see them;
* the day's ``lifestyle`` dict gets ``"Supplement: <Name>"`` entries
  (status 1, value = times taken), so ``compare_metric_with_behavior`` and the
  personal experiment engine can test e.g. magnesium nights against deep
  sleep exactly like a Garmin lifestyle behaviour.

Supplement entries are kept out of the "was the Garmin journal in use that
day" gate (``analysis_tools.journal_active_dates``) and vice versa, so a
supplement-only day never turns an unlogged Garmin behaviour into a "no".
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any, Iterable

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS supplements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    taken_at TEXT NOT NULL,
    date TEXT NOT NULL,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_supplements_date ON supplements (date);
"""

# Prefix that marks a supplement inside a day's ``lifestyle`` dict.
LIFESTYLE_PREFIX = "Supplement: "
SUMMARY_KEYS = ("supplements",)
MAX_NAME_LEN = 40
MAX_PER_SAVE = 12


def _conn(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_SQL)
    return conn


def normalise_taken_at(value: str) -> str:
    """Accept ``YYYY-MM-DDTHH:MM[:SS]`` (local) → ``YYYY-MM-DDTHH:MM``."""
    try:
        dt = datetime.fromisoformat(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(f"taken_at must be a local ISO datetime, got {value!r}") from None
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt.strftime("%Y-%m-%dT%H:%M")


def clean_name(value: Any) -> str:
    """Trim and title-case-ish a name ("vitamin d" → "Vitamin D")."""
    name = " ".join(str(value or "").split())[:MAX_NAME_LEN]
    if not name:
        raise ValueError("Supplement name is empty")
    return " ".join(w if any(c.isupper() for c in w) else w.capitalize() for w in name.split(" "))


def is_supplement_behavior(name: str) -> bool:
    return str(name or "").startswith(LIFESTYLE_PREFIX)


def save_supplements(db_path: str, names: Iterable[Any], taken_at: str) -> list[int]:
    """Log each name at ``taken_at``. Duplicates within one call collapse."""
    when = normalise_taken_at(taken_at)
    cleaned: list[str] = []
    for n in names:
        c = clean_name(n)
        if c.lower() not in {x.lower() for x in cleaned}:
            cleaned.append(c)
    if not cleaned:
        raise ValueError("No supplements given")
    if len(cleaned) > MAX_PER_SAVE:
        raise ValueError(f"At most {MAX_PER_SAVE} supplements per log")
    conn = _conn(db_path)
    try:
        ids = []
        for name in cleaned:
            cur = conn.execute(
                "INSERT INTO supplements (taken_at, date, name) VALUES (?, ?, ?)",
                (when, when[:10], name),
            )
            ids.append(int(cur.lastrowid))
        conn.commit()
        return ids
    finally:
        conn.close()


def get_supplement(db_path: str, supplement_id: int) -> dict[str, Any] | None:
    conn = _conn(db_path)
    try:
        row = conn.execute(
            "SELECT id, taken_at, date, name FROM supplements WHERE id = ?", (supplement_id,)
        ).fetchone()
    finally:
        conn.close()
    return dict(row) if row else None


def get_supplements(db_path: str, start: str, end: str) -> list[dict[str, Any]]:
    """Logged supplements on local dates [start, end], oldest first."""
    conn = _conn(db_path)
    try:
        rows = conn.execute(
            "SELECT id, taken_at, date, name FROM supplements "
            "WHERE date >= ? AND date <= ? ORDER BY taken_at, id",
            (start, end),
        ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def delete_supplement(db_path: str, supplement_id: int) -> bool:
    conn = _conn(db_path)
    try:
        cur = conn.execute("DELETE FROM supplements WHERE id = ?", (supplement_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def daily_supplements(db_path: str, start: str, end: str) -> dict[str, dict[str, Any]]:
    """``{date: {"names": [...], "lifestyle": {"Supplement: X": {status, value}}}}``."""
    out: dict[str, dict[str, Any]] = {}
    for r in get_supplements(db_path, start, end):
        d = out.setdefault(r["date"], {"names": [], "lifestyle": {}})
        key = LIFESTYLE_PREFIX + r["name"]
        entry = d["lifestyle"].setdefault(key, {"status": 1, "value": 0.0})
        entry["value"] += 1.0
        if r["name"] not in d["names"]:
            d["names"].append(r["name"])
    for d in out.values():
        d["names"].sort()
    return out
