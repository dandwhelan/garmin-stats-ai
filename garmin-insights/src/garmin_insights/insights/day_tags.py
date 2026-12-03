"""Tags over "How was my day?" answers — what the answers are actually *for*.

Every answer (a chip choice and/or a free-text note) is reduced to one
canonical ``tag`` by keyword, so answers written in different words
("On PC", "On computer", "Playing game") count as the same cause. That
makes three things possible, which is the whole point of answering:

* **Patterns** — ``patterns()`` ranks the causes behind each kind of moment
  over a window ("stress: work 6x, screen 4x; the biggest peaks are work"),
  with the average magnitude parsed back out of the stored label
  ("Stress peak 89") and the hours the tag clusters in.
* **Learned choices** — ``learned_choices()`` puts the user's own most-used
  answers at the front of the chip list and promotes notes they keep
  retyping into chips of their own, so a recurring cause is one tap.
* **A data fix** — ``artefact_anchors()`` returns the times the user said a
  glucose low was them lying on the sensor. ``glucose.load_flagged`` grows
  each one into the low episode actually in the readings and excludes it,
  so a squashed sensor stops dragging the day's time-in-range down. This is
  the one place an answer changes a number rather than only adding context.

Nothing here hits the network or an LLM: it is keyword matching over the
``day_answers`` table.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta
from typing import Any

# (tag, display label, keywords). Order matters: the first keyword hit wins,
# so put the specific ones ("late meal") above the general ones ("meal").
TAG_RULES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("sensor_artefact", "Lying on the sensor",
     ("lying on the sensor", "on the sensor", "sensor", "compression", "slept on", "lay on",
      "lying on", "on my arm")),
    ("late_meal", "Late or heavy meal", ("late / heavy meal", "late meal", "heavy meal", "big dinner")),
    ("alcohol", "Alcohol", ("alcohol", "beer", "wine", "pub", "drinks", "hungover", "hangover")),
    ("caffeine", "Caffeine", ("caffeine", "coffee", "espresso", "latte", "tea ", "energy drink")),
    ("food", "Ate or drank something",
     ("ate something", "sugary drink", "ate", "eating", "food", "meal", "snack", "breakfast",
      "lunch", "dinner", "biscuit", "cake", "chocolate", "juice")),
    ("driving", "Commute or driving", ("commute", "driving", "drive", "traffic", "car", "train")),
    ("screen", "Screen time",
     ("on pc", "on computer", "computer", "laptop", "pc ", "playing game", "gaming", "game",
      "console", "xbox", "playstation", "tv", "phone", "scrolling", "email")),
    ("work", "Work", ("work", "meeting", "deadline", "boss", "client", "job", "office", "school run")),
    ("kids", "Kids", ("kids", "kid", "children", "child", "baby", "with the kids", "school")),
    ("family", "Family", ("family", "partner", "wife", "husband", "parents", "mum", "dad")),
    ("social", "Social", ("social", "socialising", "socializing", "friends", "party", "cinema",
                          "pub quiz", "visitors", "guests")),
    ("worry", "Worry or mind racing",
     ("worry", "worried", "anxiety", "anxious", "mind racing", "stress or anxiety", "stress / worry",
      "stress", "overthinking", "panic")),
    # Above illness: "Too hot / cold" is about the room, not "a cold".
    ("hot_cold", "Too hot or cold", ("too hot", "too warm", "too cold", "too hot / cold", "hot", "warm",
                                     "cold room", "stuffy", "sweating")),
    ("illness", "Feeling ill",
     ("feeling ill", "getting ill", "illness", "ill", "cold", "virus", "sick", "run down", "poorly")),
    ("shower", "Hot shower or bath", ("hot shower", "shower", "bath", "sauna")),
    ("noise", "Noise", ("noise", "noisy", "snoring", "neighbour", "dog")),
    ("toilet", "Toilet", ("toilet", "bathroom", "loo")),
    ("exercise", "Exercise", ("exercise", "unrecorded exercise", "workout", "late workout", "training",
                              "gym", "run", "running", "ran", "cycle", "sore from training")),
    ("walk", "Walking", ("walk", "walking", "dog walk", "stroll")),
    ("chores", "Housework or cooking",
     ("housework", "chores", "cleaning", "tidying", "cooking", "making breakfast", "washing", "garden")),
    ("shopping", "Shopping", ("shopping", "shops", "supermarket")),
    ("waking", "Waking up", ("woke up", "waking", "just woke", "getting up", "wake up")),
    ("symptoms", "Felt it", ("shaky", "hungry", "foggy", "tired", "dizzy", "sweaty")),
    ("felt_fine", "Felt fine", ("felt fine", "fine", "no symptoms", "ok", "okay")),
)

UNKNOWN = "unknown"
UNKNOWN_LABEL = "Not sure"
_UNSURE = ("not sure", "unsure", "no idea", "dunno", "don't know", "?")

TAG_LABELS = {t: label for t, label, _ in TAG_RULES} | {UNKNOWN: UNKNOWN_LABEL}

# Answers that mean "I ate or drank something": a glucose rise explained by
# one of these can become a logged meal in a tap.
INGESTED_TAGS = frozenset({"food", "caffeine", "alcohol", "late_meal"})

# Tags whose answer is a judgement about the reading, not a cause of it —
# they explain the moment but say nothing about the user's day.
_NON_CAUSAL = frozenset({"sensor_artefact", "felt_fine", UNKNOWN})

_MIN_NOTE_USES = 2       # a note this often becomes a chip of its own
_MAX_LEARNED_CHIPS = 3
PATTERN_DAYS = 90
_MIN_TAG_USES = 2        # below this a tag is noise, not a pattern
_MIN_SHARE_N = 5         # below this many answers show counts, not percentages


def _norm(text: str) -> str:
    return " " + re.sub(r"[^a-z0-9/ ]+", " ", str(text or "").lower()).strip() + " "


def _keyword_pattern(keyword: str) -> re.Pattern[str]:
    """A keyword matches from the start of a word, never mid-word ("ill" is
    not in "chilli", "ate" is not in "chocolate"). Short ones (≤3 letters)
    must be the whole word, so "car" is not "carbs"; longer ones may be a
    stem ("worr…" style: "walk" still finds "walking")."""
    k = _norm(keyword).strip()
    tail = r"(?![a-z0-9])" if len(k) <= 3 else ""
    return re.compile(r"(?<![a-z0-9])" + re.escape(k) + tail)


_TAG_PATTERNS = tuple(
    (tag, tuple(_keyword_pattern(k) for k in keywords)) for tag, _label, keywords in TAG_RULES
)


def tag_for(choice: str = "", note: str = "") -> str:
    """The canonical tag for one answer. ``unknown`` when it says nothing."""
    for text in (choice, note):
        hay = _norm(text)
        if hay.strip() in ("", *(_norm(u).strip() for u in _UNSURE)):
            continue
        for tag, patterns in _TAG_PATTERNS:
            if any(p.search(hay) for p in patterns):
                return tag
    return UNKNOWN


def tag_label(tag: str, fallback: str = "") -> str:
    return TAG_LABELS.get(tag) or fallback or tag


def _value(label: str) -> float | None:
    """The magnitude a moment label carries ("Stress peak 89" -> 89.0)."""
    m = re.search(r"(\d+(?:\.\d+)?)\s*$", str(label or "").strip())
    return float(m.group(1)) if m else None


def _rows(db_path: str, start: str, end: str) -> list[dict[str, Any]]:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.execute(
            "SELECT date, moment_key, kind, moment_time, label, choice, note FROM day_answers "
            "WHERE date BETWEEN ? AND ? ORDER BY date, moment_time",
            (start, end),
        )
        out = []
        for r in cur.fetchall():
            d = dict(r)
            d["tag"] = tag_for(d.get("choice") or "", d.get("note") or "")
            out.append(d)
        return out
    except sqlite3.OperationalError:      # no day_answers table yet
        return []
    finally:
        conn.close()


def _window(days: int) -> tuple[str, str]:
    today = datetime.now().date()
    return (today - timedelta(days=days - 1)).isoformat(), today.isoformat()


# ------------------------------------------------------------------ patterns

_REBOUND_MIN = 60   # a rise this soon after a sensor-pressure low is that low ending


def _without_rebounds(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop glucose-rise answers given for the climb out of a low the user
    later put down to sensor pressure: the rise was the reading recovering,
    so its "Not sure" / "Woke up" says nothing about what raises glucose."""
    def mins(hm: str) -> int | None:
        try:
            return int(hm[:2]) * 60 + int(hm[3:5])
        except (ValueError, TypeError):
            return None

    lows: dict[str, list[int]] = {}
    for r in rows:
        if r["kind"] == "glucose_low" and r["tag"] == "sensor_artefact" and mins(r["moment_time"]) is not None:
            lows.setdefault(r["date"], []).append(mins(r["moment_time"]))
    out = []
    for r in rows:
        t = mins(r["moment_time"]) if r["kind"] == "glucose_rise" else None
        if t is not None and any(0 <= t - lo <= _REBOUND_MIN for lo in lows.get(r["date"], [])):
            continue
        out.append(r)
    return out


def patterns(db_path: str, days: int = PATTERN_DAYS) -> dict[str, Any]:
    """Ranked causes per moment kind over the last ``days``.

    ``{"days": n, "answers": n, "kinds": {kind: {...}}, "lines": [str]}`` —
    ``lines`` are ready-to-show plain-English findings.
    """
    start, end = _window(days)
    rows = _without_rebounds(_rows(db_path, start, end))
    kinds: dict[str, dict[str, Any]] = {}
    for r in rows:
        k = kinds.setdefault(r["kind"], {"n": 0, "tags": {}})
        k["n"] += 1
        t = k["tags"].setdefault(r["tag"], {"tag": r["tag"], "n": 0, "hours": [], "values": []})
        t["n"] += 1
        try:
            t["hours"].append(int(str(r["moment_time"])[:2]))
        except (ValueError, TypeError):
            pass
        v = _value(r.get("label") or "")
        if v is not None:
            t["values"].append(v)

    for k in kinds.values():
        ranked = []
        for t in sorted(k["tags"].values(), key=lambda x: (-x["n"], x["tag"])):
            hours = sorted(t.pop("hours"))
            values = t.pop("values")
            t["label"] = tag_label(t["tag"])
            t["share_pct"] = round(t["n"] / k["n"] * 100)
            t["avg_value"] = round(sum(values) / len(values), 1) if values else None
            t["peak_hour"] = max(set(hours), key=hours.count) if hours else None
            ranked.append(t)
        k["tags"] = ranked
        k["show_share"] = k["n"] >= _MIN_SHARE_N
        k["top"] = next((t for t in ranked if t["tag"] not in _NON_CAUSAL and t["n"] >= _MIN_TAG_USES), None)

    return {
        "days": days,
        "start": start,
        "end": end,
        "answers": len(rows),
        "kinds": kinds,
        "lines": pattern_lines(kinds),
    }


_KIND_NOUNS = {
    "stress": "stress peaks",
    "hr": "heart-rate spikes while still",
    "glucose_rise": "glucose rises",
    "glucose_low": "glucose lows",
    "moving": "unrecorded movement",
    "wake": "night-time wakes",
    "night": "restless nights",
    "recovery": "strained mornings",
}


def pattern_lines(kinds: dict[str, dict[str, Any]]) -> list[str]:
    """Short findings, strongest first — the payoff for answering."""
    lines: list[str] = []
    for kind, k in sorted(kinds.items(), key=lambda kv: -kv[1]["n"]):
        noun = _KIND_NOUNS.get(kind, kind)
        top = k.get("top")
        if top:
            # A share of three answers is not a percentage worth printing.
            share = f" ({top['share_pct']}%)" if k["n"] >= _MIN_SHARE_N else f" of {k['n']}"
            bits = [f"{top['label'].lower()} {top['n']}×{share}"]
            runner = next((t for t in k["tags"]
                           if t["tag"] not in _NON_CAUSAL and t["tag"] != top["tag"]
                           and t["n"] >= _MIN_TAG_USES), None)
            if runner:
                bits.append(f"{runner['label'].lower()} {runner['n']}×")
            line = f"{noun.capitalize()}: {', '.join(bits)}"
            if top["avg_value"] is not None and kind == "stress":
                line += f" — {top['label'].lower()} averages {top['avg_value']:g}"
            if top["peak_hour"] is not None:
                line += f", usually around {top['peak_hour']:02d}:00"
            lines.append(line + ".")
        art = next((t for t in k["tags"] if t["tag"] == "sensor_artefact"), None)
        if art and kind == "glucose_low":
            lines.append(f"{art['n']} of {k['n']} glucose lows were sensor pressure — "
                         "those readings are left out of your daily glucose numbers.")
        unknown = next((t for t in k["tags"] if t["tag"] == UNKNOWN), None)
        if unknown and unknown["share_pct"] >= 50 and k["n"] >= 4:
            lines.append(f"{unknown['share_pct']}% of {noun} are still \"not sure\" — "
                         "a word in the note box is enough to make these count.")
    return lines


# ------------------------------------------------------------- learned chips

def learned_choices(db_path: str, builtin: dict[str, list[str]], days: int = PATTERN_DAYS,
                    ) -> dict[str, list[str]]:
    """``{kind: choices}`` — the built-in chips reordered by how often this
    user picks them, with notes they keep retyping promoted to chips."""
    start, end = _window(days)
    rows = _rows(db_path, start, end)
    picked: dict[str, dict[str, int]] = {}
    notes: dict[str, dict[str, int]] = {}
    for r in rows:
        kind = r["kind"]
        if r.get("choice"):
            picked.setdefault(kind, {})[r["choice"]] = picked.setdefault(kind, {}).get(r["choice"], 0) + 1
        elif (r.get("note") or "").strip():
            n = " ".join(str(r["note"]).split())[:28]
            if len(n) >= 3:
                key = n[0].upper() + n[1:]
                notes.setdefault(kind, {})[key] = notes.setdefault(kind, {}).get(key, 0) + 1

    out: dict[str, list[str]] = {}
    for kind, choices in builtin.items():
        counts = picked.get(kind, {})
        extra = [n for n, c in sorted(notes.get(kind, {}).items(), key=lambda kv: (-kv[1], kv[0]))
                 if c >= _MIN_NOTE_USES and n not in choices][:_MAX_LEARNED_CHIPS]
        # Most-used first; never-used built-ins keep their original order
        # behind them, and "Not sure" always sits last.
        known = [c for c in choices if c.lower() not in ("not sure",)]
        tail = [c for c in choices if c.lower() in ("not sure",)]
        ranked = sorted(extra + known, key=lambda c: (-counts.get(c, 0), (extra + known).index(c)))
        out[kind] = ranked + tail
    return out


# -------------------------------------------------------- glucose data fix

def artefact_anchors(db_path: str, start: str, end: str) -> list[datetime]:
    """Local times of the lows the user said were the sensor being lain on.

    Fed to ``glucose.apply_user_artefacts``, which grows each one into the
    actual low episode in the readings, so those minutes stop counting
    against time-in-range. Only ``glucose_low`` answers qualify: a rise is
    never caused by sensor pressure.
    """
    out: list[datetime] = []
    for r in _rows(db_path, start, end):
        if r["kind"] != "glucose_low" or r["tag"] != "sensor_artefact":
            continue
        try:
            out.append(datetime.strptime(f"{r['date']} {r['moment_time']}", "%Y-%m-%d %H:%M"))
        except (ValueError, TypeError):
            continue
    return sorted(out)
