"""Continuous glucose (FreeStyle Libre) ingestion + quality-filtered daily metrics.

Readings land in ``glucose_readings`` from two places:

* the fetcher's Nightscout pull (``garmin_grafana.glucose_fetch``) — Juggluco
  or xDrip+ on the phone expose a Nightscout-style ``/api/v1/entries`` feed;
* a LibreView CSV export uploaded through the web UI (``parse_libreview_csv``).

Values are stored in mg/dL (Nightscout's native unit) with UTC timestamps and
converted to mmol/L for everything user-facing.

Two artefacts are flagged before any metric is computed, because both would
otherwise be read as real physiology:

* **early sensor** — the first 24 h of a sensor reads less accurately
  (Abbott's own accuracy data is worst on day 1). Flagged and excluded from
  daily metrics.
* **compression lows** — lying on the sensor arm squeezes interstitial fluid
  and produces a fast, deep, short-lived overnight dip that recovers as soon
  as the user rolls over. Flagged and excluded from daily metrics.

Glucose is a personal-trend signal here, never a diagnosis: the ranges used
(3.9-7.8 mmol/L, "time in tight range") describe typical non-diabetic
physiology and the sensor reads ~±10 % against blood, worse at the low end.
"""

from __future__ import annotations

import copy
import csv
import io
import logging
import sqlite3
import threading
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Sequence

import numpy as np
import pandas as pd

from garmin_insights.insights.overnight import _system_zone, _to_local_naive

logger = logging.getLogger(__name__)

MGDL_PER_MMOL = 18.0182

# "Time in tight range" — the non-diabetic band used in CGM research on
# people without diabetes (Battelino 2023 consensus; Shah 2019 normative CGM).
TIGHT_LOW_MMOL = 3.9
TIGHT_HIGH_MMOL = 7.8

# Sensor-quality heuristics -------------------------------------------------
EARLY_SENSOR_HOURS = 24
# A Libre sensor lasts 14 days and a new one needs a 60-minute warm-up, so a
# gap of an hour or more after ~13 days of continuous data is a sensor swap.
_SWAP_MIN_GAP_MIN = 55
_SWAP_MIN_SESSION_DAYS = 13
# Any gap this long starts a new session whatever the history says.
_NEW_SESSION_GAP_H = 24

# Compression low: overnight, ≥1.5 mmol/L below the preceding hour's median,
# reached at ≥0.04 mmol/L/min, and recovered within 2 h.
_COMPRESSION_HOURS = (22, 8)       # local wall-clock window [22:00, 08:00)
_COMPRESSION_DROP_MMOL = 1.5
# A smaller drop also counts when it takes the reading under the range: from
# an overnight baseline of ~4.3 the full 1.5 means going below 2.8, so real
# pressure dips to 3.0-3.3 were never caught and were counted as lows.
_COMPRESSION_DROP_LOW_MMOL = 1.0
_COMPRESSION_MIN_RATE = 0.04       # mmol/L per minute
# A dip starting within this long of a flagged one is the same pressure episode.
_COMPRESSION_REDIP_MIN = 30
_COMPRESSION_MAX_MIN = 120
_COMPRESSION_RECOVER_MMOL = 0.6

# A day needs this much sensor coverage before its metrics are reported.
MIN_DAY_COVERAGE_PCT = 50.0

# Source preference when two sources report the same minute.
_SOURCE_PRIORITY = {"nightscout": 0, "libreview_csv": 1}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS glucose_readings (
    time TEXT NOT NULL,
    source TEXT NOT NULL,
    mg_dl REAL NOT NULL,
    trend TEXT,
    device TEXT,
    sensor_id TEXT,
    record_type TEXT,
    PRIMARY KEY (time, source)
);
CREATE INDEX IF NOT EXISTS idx_glucose_readings_time ON glucose_readings (time);
"""

# Summary keys merged into daily_summaries (all mmol/L or %).
SUMMARY_KEYS = (
    "glucose_mean_mmol", "glucose_sd_mmol", "glucose_cv_pct",
    "glucose_tir_pct", "glucose_above_pct", "glucose_below_pct",
    "glucose_min_mmol", "glucose_max_mmol",
    "glucose_overnight_mmol", "glucose_fasting_mmol",
    "glucose_coverage_pct",
    # Text, only on days without metrics: "sensor_warmup" (first 24 h of a
    # sensor, readings exist but are excluded) or "low_coverage" — so the
    # agent can say why there is no glucose figure instead of guessing.
    "glucose_status",
)


def to_mmol(mg_dl: float) -> float:
    return mg_dl / MGDL_PER_MMOL


def to_mgdl(mmol: float) -> float:
    return mmol * MGDL_PER_MMOL


def normalise_units(units: str | None) -> str:
    """Return canonical display label: ``'mg/dL'`` or ``'mmol/L'``."""
    return "mg/dL" if (units or "").strip().lower() in ("mgdl", "mg/dl") else "mmol/L"


def _add_mgdl_keys(d: dict[str, Any]) -> None:
    """Attach ``*_mgdl`` / ``*_mgdl_h`` counterparts beside ``*_mmol`` keys in place.

    Internal ``*_mmol`` keys remain untouched so they never misstate their unit,
    while mg/dL values are immediately available to API clients and LLM tools.
    """
    for k, v in list(d.items()):
        if k == "tight_range_mmol":
            continue
        if k.endswith("_mmol_h"):
            dst = k[:-7] + "_mgdl_h"
            if v is None:
                d[dst] = None
            elif isinstance(v, (int, float)) and not isinstance(v, bool):
                d[dst] = round(float(v) * MGDL_PER_MMOL, 1)
        elif k.endswith("_mmol"):
            dst = k[:-5] + "_mgdl"
            if v is None:
                d[dst] = None
            elif isinstance(v, (int, float)) and not isinstance(v, bool):
                d[dst] = round(float(v) * MGDL_PER_MMOL, 0)
            elif isinstance(v, list):
                d[dst] = [
                    round(float(x) * MGDL_PER_MMOL, 0)
                    for x in v
                    if isinstance(x, (int, float)) and not isinstance(x, bool)
                ]


def convert_glucose_summary(payload: dict[str, Any], units: str | None) -> dict[str, Any]:
    """Convert a ``glucose.summary()`` (or agent tool) payload for display units.

    Always returns a deep copy with canonical ``units`` (``'mmol/L'`` or ``'mg/dL'``).
    When ``mg/dL``, converts chart ``series[].v`` to mg/dL, sets ``tight_range``
    and ``tight_range_mgdl`` to ``[70.0, 140.0]``, adds ``display_factor``, and
    adds matching ``*_mgdl`` keys (plus ``window.display_mean`` and
    ``intraday.mgdl_by_time`` when present) without falsifying ``*_mmol`` keys.
    """
    unit_label = normalise_units(units)
    out = copy.deepcopy(payload)
    out["units"] = unit_label
    if unit_label != "mg/dL":
        if "tight_range_mmol" in out and "tight_range" not in out:
            out["tight_range"] = list(out["tight_range_mmol"])
        return out

    out["display_factor"] = MGDL_PER_MMOL
    if "tight_range_mmol" in out:
        out["tight_range_mgdl"] = [70.0, 140.0]
        out["tight_range"] = [70.0, 140.0]
    if isinstance(out.get("window"), dict):
        _add_mgdl_keys(out["window"])
        if "mean_mgdl" in out["window"]:
            out["window"]["display_mean"] = out["window"]["mean_mgdl"]
    if isinstance(out.get("days"), dict):
        for day_vals in out["days"].values():
            if isinstance(day_vals, dict):
                _add_mgdl_keys(day_vals)
    if isinstance(out.get("series"), list):
        for pt in out["series"]:
            if isinstance(pt, dict) and isinstance(pt.get("v"), (int, float)) and not isinstance(pt.get("v"), bool):
                pt["v"] = round(float(pt["v"]) * MGDL_PER_MMOL, 0)
    if isinstance(out.get("intraday"), dict):
        intra = out["intraday"]
        if isinstance(intra.get("mmol_by_time"), dict):
            intra["mgdl_by_time"] = {
                t: round(float(v) * MGDL_PER_MMOL, 0)
                for t, v in intra["mmol_by_time"].items()
                if isinstance(v, (int, float)) and not isinstance(v, bool)
            }
    return out


def convert_meals_payload(payload: dict[str, Any], units: str | None) -> dict[str, Any]:
    """Attach canonical ``units`` and, for ``mg/dL``, ``*_mgdl`` equivalents on a
    ``meals.analyse()`` payload without mutating the input."""
    unit_label = normalise_units(units)
    out = copy.deepcopy(payload)
    out["units"] = unit_label
    if unit_label != "mg/dL":
        return out
    for m in [*(out.get("meals") or []), *(out.get("occasions") or [])]:
        if isinstance(m, dict) and isinstance(m.get("response"), dict):
            _add_mgdl_keys(m["response"])
    for f in out.get("foods") or []:
        if isinstance(f, dict):
            _add_mgdl_keys(f)
    for r in out.get("unlogged_rises") or []:
        if isinstance(r, dict):
            _add_mgdl_keys(r)
    return out


def _utc_iso(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------
def ensure_schema(db_path: str) -> None:
    conn = sqlite3.connect(db_path, timeout=10)
    try:
        conn.executescript(SCHEMA_SQL)
        conn.commit()
    finally:
        conn.close()


def upsert_readings(db_path: str, rows: Iterable[dict[str, Any]]) -> int:
    """Insert/replace readings keyed on (time, source). Returns rows written.

    Each row needs ``time`` (UTC ISO ``...Z``), ``source`` and ``mg_dl``;
    ``trend``, ``device``, ``sensor_id`` and ``record_type`` are optional.
    """
    rows = [r for r in rows if r.get("time") and r.get("mg_dl") is not None]
    if not rows:
        return 0
    conn = sqlite3.connect(db_path, timeout=10)
    try:
        conn.executescript(SCHEMA_SQL)
        conn.executemany(
            """
            INSERT INTO glucose_readings
                (time, source, mg_dl, trend, device, sensor_id, record_type)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(time, source) DO UPDATE SET
                mg_dl = excluded.mg_dl,
                trend = excluded.trend,
                device = excluded.device,
                sensor_id = excluded.sensor_id,
                record_type = excluded.record_type
            """,
            [
                (r["time"], r["source"], float(r["mg_dl"]), r.get("trend"),
                 r.get("device"), r.get("sensor_id"), r.get("record_type"))
                for r in rows
            ],
        )
        conn.commit()
        return len(rows)
    finally:
        conn.close()


def load_readings(db_path: str, start_utc: datetime, end_utc: datetime) -> pd.DataFrame:
    """Readings in [start_utc, end_utc), deduplicated across sources.

    Returns columns ``time`` (tz-aware UTC), ``mg_dl``, ``mmol``, ``source``,
    ``sensor_id``, ``record_type``; empty frame when there is nothing (or no
    table yet).
    """
    cols = ["time", "mg_dl", "mmol", "source", "sensor_id", "record_type"]
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            df = pd.read_sql_query(
                "SELECT time, mg_dl, source, sensor_id, record_type FROM glucose_readings "
                "WHERE time >= ? AND time < ? ORDER BY time",
                conn,
                params=(_utc_iso(start_utc), _utc_iso(end_utc)),
            )
        finally:
            conn.close()
    except Exception as e:  # table missing on a DB that never had glucose
        logger.debug("glucose_readings query failed: %s", e)
        return pd.DataFrame(columns=cols)
    if df.empty:
        return pd.DataFrame(columns=cols)
    df["time"] = pd.to_datetime(df["time"], utc=True)
    df["sensor_id"] = df["sensor_id"].astype(object).where(df["sensor_id"].notna(), None)
    df = _dedupe_sources(df)
    df["mmol"] = df["mg_dl"] / MGDL_PER_MMOL
    return df[cols].reset_index(drop=True)


def _dedupe_sources(df: pd.DataFrame) -> pd.DataFrame:
    """One reading per minute, preferring the densest source.

    Also drops a CSV reading when a Nightscout reading exists within 5
    minutes of it — the same sensor seen twice at different resolutions would
    otherwise give 15-min historic points double weight in a 1-min series.
    """
    df = df.copy()
    df["_prio"] = df["source"].map(_SOURCE_PRIORITY).fillna(9)
    df["_minute"] = df["time"].dt.floor("min")
    df = df.sort_values(["_minute", "_prio"]).drop_duplicates("_minute", keep="first")
    ns = df[df["source"] == "nightscout"]
    if not ns.empty and (df["source"] != "nightscout").any():
        other = df[df["source"] != "nightscout"].sort_values("time")
        near = pd.merge_asof(
            other[["time"]].reset_index(),
            ns[["time"]].rename(columns={"time": "ns_time"}).sort_values("ns_time"),
            left_on="time", right_on="ns_time",
            direction="nearest", tolerance=pd.Timedelta(minutes=5),
        )
        drop_idx = near.loc[near["ns_time"].notna(), "index"]
        df = df.drop(index=drop_idx)
    return df.drop(columns=["_prio", "_minute"]).sort_values("time")


# ---------------------------------------------------------------------------
# LibreView CSV import
# ---------------------------------------------------------------------------
_CSV_TS_FORMATS_DAY_FIRST = ("%d-%m-%Y %H:%M", "%d/%m/%Y %H:%M", "%d-%m-%Y %I:%M %p", "%d/%m/%Y %I:%M %p")
_CSV_TS_FORMATS_MONTH_FIRST = ("%m-%d-%Y %I:%M %p", "%m/%d/%Y %I:%M %p", "%m-%d-%Y %H:%M", "%m/%d/%Y %H:%M")
_CSV_TS_FORMATS_ISO = ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S")


class GlucoseImportError(ValueError):
    pass


def _detect_day_first(stamps: list[str]) -> bool:
    """Decide DD-MM vs MM-DD from the whole file, defaulting to day-first (UK)."""
    for s in stamps:
        parts = s.replace("/", "-").split(" ")[0].split("-")
        if len(parts) < 3 or len(parts[0]) == 4:
            continue
        try:
            a, b = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        if a > 12:
            return True
        if b > 12:
            return False
    return True


def _parse_local(stamp: str, formats: tuple[str, ...]) -> datetime | None:
    stamp = stamp.strip()
    for fmt in formats:
        try:
            return datetime.strptime(stamp, fmt)
        except ValueError:
            continue
    return None


def _local_naive_to_utc(naive: list[datetime]) -> list[datetime | None]:
    """Local wall-clock times → UTC. The ambiguous DST hour is dropped."""
    zone = _system_zone()
    if zone is None:
        return [n.astimezone().astimezone(timezone.utc) for n in naive]
    idx = pd.DatetimeIndex(naive).tz_localize(zone, ambiguous="NaT", nonexistent="shift_forward")
    return [None if pd.isna(t) else t.tz_convert("UTC").to_pydatetime() for t in idx]


def _num(value: str) -> float | None:
    value = (value or "").strip().replace(",", ".")
    if not value:
        return None
    try:
        return float(value)
    except ValueError:  # "LO" / "HI" and other non-numeric markers
        return None


def parse_libreview_csv(text: str) -> list[dict[str, Any]]:
    """Parse a LibreView "Download glucose data" CSV into reading rows.

    Keeps Record Type 0 (15-minute historic) and 1 (scan) glucose values;
    notes, insulin, food and ketone rows are ignored. Units come from the
    header (``mmol/L`` or ``mg/dL``). Timestamps in the export are local
    wall-clock times and are converted to UTC.
    """
    if not text or not text.strip():
        raise GlucoseImportError("The file is empty.")
    lines = text.lstrip("﻿").splitlines()
    header_i = next(
        (i for i, ln in enumerate(lines[:10]) if "Record Type" in ln and "Timestamp" in ln),
        None,
    )
    if header_i is None:
        raise GlucoseImportError(
            "This doesn't look like a LibreView glucose export (no 'Record Type' header)."
        )
    delimiter = ";" if lines[header_i].count(";") > lines[header_i].count(",") else ","
    reader = csv.reader(io.StringIO("\n".join(lines[header_i:])), delimiter=delimiter)
    header = [h.strip() for h in next(reader)]

    def col(*needles: str) -> int | None:
        for i, h in enumerate(header):
            if all(n.lower() in h.lower() for n in needles):
                return i
        return None

    i_ts = col("Timestamp")
    i_type = col("Record Type")
    i_hist = col("Historic Glucose")
    i_scan = col("Scan Glucose")
    i_serial = col("Serial")
    i_device = col("Device")
    if i_ts is None or i_type is None or (i_hist is None and i_scan is None):
        raise GlucoseImportError("Missing timestamp / record type / glucose columns.")
    unit_header = header[i_hist if i_hist is not None else i_scan].lower()
    factor = 1.0 if "mg/dl" in unit_header else MGDL_PER_MMOL

    raw: list[tuple[str, str, float, str | None, str | None]] = []
    for row in reader:
        if len(row) <= max(i_ts, i_type):
            continue
        row = row + [""] * (len(header) - len(row))  # exports drop trailing empties
        rtype = row[i_type].strip()
        if rtype == "0" and i_hist is not None:
            value, kind = _num(row[i_hist]), "historic"
        elif rtype == "1" and i_scan is not None:
            value, kind = _num(row[i_scan]), "scan"
        else:
            continue
        if value is None or value <= 0:
            continue
        raw.append((
            row[i_ts].strip(), kind, value * factor,
            row[i_serial].strip() if i_serial is not None else None,
            row[i_device].strip() if i_device is not None else None,
        ))
    if not raw:
        raise GlucoseImportError("No glucose readings found in the file.")

    stamps = [r[0] for r in raw]
    if stamps[0][:4].isdigit() and stamps[0][4] == "-":
        formats = _CSV_TS_FORMATS_ISO
    elif _detect_day_first(stamps):
        formats = _CSV_TS_FORMATS_DAY_FIRST + _CSV_TS_FORMATS_ISO
    else:
        formats = _CSV_TS_FORMATS_MONTH_FIRST + _CSV_TS_FORMATS_ISO
    parsed = [(_parse_local(s, formats), r) for s, r in zip(stamps, raw)]
    parsed = [(dt, r) for dt, r in parsed if dt is not None]
    if not parsed:
        raise GlucoseImportError(f"Unrecognised timestamp format, e.g. {stamps[0]!r}.")
    utc = _local_naive_to_utc([dt for dt, _ in parsed])

    out: list[dict[str, Any]] = []
    for ts, (_, (_stamp, kind, mg, serial, device)) in zip(utc, parsed):
        if ts is None or not (40 <= mg <= 500):
            continue
        out.append({
            "time": _utc_iso(ts), "source": "libreview_csv", "mg_dl": round(mg, 1),
            "trend": None, "device": device or None, "sensor_id": serial or None,
            "record_type": kind,
        })
    return out


# ---------------------------------------------------------------------------
# Quality flags
# ---------------------------------------------------------------------------
def flag_quality(df: pd.DataFrame) -> pd.DataFrame:
    """Add ``session``, ``early_sensor`` and ``compression_low`` columns.

    Expects the output of ``load_readings`` (UTC ``time``, ``mmol``). The
    frame also gains ``local`` (tz-naive local wall-clock time).
    """
    df = df.sort_values("time").reset_index(drop=True).copy()
    if df.empty:
        for c in ("local", "session", "early_sensor", "compression_low", "user_artefact"):
            df[c] = pd.Series(dtype="object")
        return df
    df["local"] = _to_local_naive(pd.DatetimeIndex(df["time"]))

    # -- sensor sessions --
    sessions = np.zeros(len(df), dtype=int)
    session_start = df["time"].iloc[0]
    sid_prev = df["sensor_id"].iloc[0] if "sensor_id" in df else None
    current = 0
    times = df["time"].tolist()
    sids = df["sensor_id"].tolist() if "sensor_id" in df else [None] * len(df)
    for i in range(1, len(df)):
        gap = times[i] - times[i - 1]
        sid = sids[i]
        new = False
        if sid and sid_prev and sid != sid_prev:
            new = True
        elif gap >= pd.Timedelta(hours=_NEW_SESSION_GAP_H):
            new = True
        elif (gap >= pd.Timedelta(minutes=_SWAP_MIN_GAP_MIN)
              and times[i - 1] - session_start >= pd.Timedelta(days=_SWAP_MIN_SESSION_DAYS)):
            new = True
        if new:
            current += 1
            session_start = times[i]
        sessions[i] = current
        if sid:
            sid_prev = sid
    df["session"] = sessions
    starts = df.groupby("session")["time"].transform("min")
    df["early_sensor"] = (df["time"] - starts) < pd.Timedelta(hours=EARLY_SENSOR_HOURS)

    df["compression_low"] = _compression_lows(df)
    df["user_artefact"] = False
    return df


# A user-flagged artefact excludes the low readings of the episode the user
# answered about, plus a short shoulder each side for the descent and the
# recovery. "How was my day?" shows one moment for dips that come back within
# 45 minutes of each other (a saw-tooth night), so the same bridging is used
# here: every dip of that moment goes, not just the one nearest the answer.
# Only the low runs are removed — the in-range readings between them stay, so
# a long broken night does not push the day under the coverage gate.
_ARTEFACT_MARGIN_MIN = 10    # shoulder either side of each low run
_ARTEFACT_SEARCH_MIN = 30    # how far from the answer to look for the episode
_ARTEFACT_BRIDGE_MIN = 45    # dips this close together are one episode (as in My Day)
_ARTEFACT_MAX_MIN = 240      # an episode longer than this is something else


def _artefact_mask(local: pd.Series, mmol: np.ndarray, anchor: pd.Timestamp) -> np.ndarray:
    """The readings to exclude for one "lying on the sensor" answer."""
    margin = pd.Timedelta(minutes=_ARTEFACT_MARGIN_MIN)
    bridge = pd.Timedelta(minutes=_ARTEFACT_BRIDGE_MIN)
    t = local.to_numpy()
    below = mmol < TIGHT_LOW_MMOL
    near = ((local >= anchor - pd.Timedelta(minutes=_ARTEFACT_SEARCH_MIN))
            & (local <= anchor + pd.Timedelta(minutes=_ARTEFACT_SEARCH_MIN))).to_numpy()
    hits = np.flatnonzero(near & below)
    if not hits.size:
        # The readings moved (or the low was never under the limit): fall back
        # to the shoulders alone rather than guessing at an episode.
        return ((local >= anchor - margin) & (local <= anchor + margin)).to_numpy()
    lows = np.flatnonzero(below)
    i, j = int(hits[0]), int(hits[-1])
    limit = pd.Timedelta(minutes=_ARTEFACT_MAX_MIN)
    pos_i, pos_j = int(np.searchsorted(lows, i)), int(np.searchsorted(lows, j))
    # Walk outwards over the low readings, joining any within the bridge.
    while pos_i > 0 and t[i] - t[lows[pos_i - 1]] <= bridge and t[j] - t[lows[pos_i - 1]] <= limit:
        pos_i -= 1
        i = int(lows[pos_i])
    while pos_j + 1 < lows.size and t[lows[pos_j + 1]] - t[j] <= bridge and t[lows[pos_j + 1]] - t[i] <= limit:
        pos_j += 1
        j = int(lows[pos_j])
    mask = np.zeros(len(mmol), dtype=bool)
    k = pos_i
    while k <= pos_j:
        # One contiguous run of low readings, widened by the shoulders.
        e = k
        while e + 1 <= pos_j and lows[e + 1] == lows[e] + 1:
            e += 1
        mask |= ((local >= local.iloc[int(lows[k])] - margin)
                 & (local <= local.iloc[int(lows[e])] + margin)).to_numpy()
        k = e + 1
    return mask


def apply_user_artefacts(df: pd.DataFrame, anchors: Sequence[Any]) -> pd.DataFrame:
    """Mark the low episodes the user put down to lying on the sensor.

    ``anchors`` are the local times of ``glucose_low`` moments answered that
    way in "How was my day?" — real pressure drops the compression detector
    missed. Each anchor is grown into the low readings of that moment (see
    ``_artefact_mask``), so a 20-minute low costs 40 minutes of the day and
    not a flat hour. Excluded from every glucose number exactly as a detected
    compression low is.
    """
    if df.empty or not len(anchors):
        return df
    local = pd.to_datetime(df["local"]).reset_index(drop=True)
    mmol = df["mmol"].to_numpy()
    flag = df["user_artefact"].astype(bool).to_numpy().copy()
    for anchor in anchors:
        flag |= _artefact_mask(local, mmol, pd.Timestamp(anchor))
    df = df.copy()
    df["user_artefact"] = flag
    return df


def clean_mask(df: pd.DataFrame) -> pd.Series:
    """True for readings that count: not the sensor's first day, not a
    compression low and not a low the user put down to sensor pressure.
    The one definition every glucose number should share."""
    mask = ~df["early_sensor"].astype(bool) & ~df["compression_low"].astype(bool)
    if "user_artefact" in df:
        mask &= ~df["user_artefact"].astype(bool)
    return mask


def _in_overnight_window(local: pd.Series) -> pd.Series:
    h = local.dt.hour
    start, end = _COMPRESSION_HOURS
    return (h >= start) | (h < end)


def _compression_lows(df: pd.DataFrame) -> pd.Series:
    flags = pd.Series(False, index=df.index)
    if len(df) < 4:
        return flags
    s = df.set_index("time")["mmol"]
    # Median of the preceding hour (excluding the current point).
    baseline = s.shift(1).rolling("60min", min_periods=2).median().to_numpy()
    mmol = df["mmol"].to_numpy()
    times = df["time"].reset_index(drop=True)
    overnight = _in_overnight_window(df["local"]).to_numpy()
    low = overnight & ((mmol <= baseline - _COMPRESSION_DROP_MMOL)
                       | ((mmol <= baseline - _COMPRESSION_DROP_LOW_MMOL) & (mmol < TIGHT_LOW_MMOL)))

    i, n = 0, len(df)
    # A pressure low often lifts for a minute and sinks again. By then the
    # hour-median baseline has sunk with it, so the second dip no longer
    # looked like a drop and its readings (2.3 on one night) were counted as
    # real. For a while after a flagged dip, judge against ITS baseline.
    carry_base: float | None = None
    carry_until = None
    while i < n:
        carried = False
        if not low[i] and carry_base is not None and overnight[i] and times[i] <= carry_until:
            carried = bool((mmol[i] <= carry_base - _COMPRESSION_DROP_MMOL)
                           or (mmol[i] <= carry_base - _COMPRESSION_DROP_LOW_MMOL
                               and mmol[i] < TIGHT_LOW_MMOL))
        if not low[i] and not carried:
            i += 1
            continue
        base = carry_base if carried else baseline[i]
        j = i
        while j + 1 < n and mmol[j + 1] < base - _COMPRESSION_RECOVER_MMOL:
            j += 1
        # Entry: last point before the dip that was still near baseline.
        k = i - 1
        while k >= 0 and mmol[k] < base - 0.5:
            k -= 1
        dip_min = float(np.min(mmol[i:j + 1]))
        entry_ref = mmol[k] if k >= 0 else base
        t_entry = times[k] if k >= 0 else times[i]
        fall_min = max((times[int(np.argmin(mmol[i:j + 1])) + i] - t_entry).total_seconds() / 60, 1.0)
        rate = (entry_ref - dip_min) / fall_min
        duration = (times[j] - times[i]).total_seconds() / 60
        recovered = j + 1 < n and mmol[j + 1] >= base - _COMPRESSION_RECOVER_MMOL
        if (carried or rate >= _COMPRESSION_MIN_RATE) and duration <= _COMPRESSION_MAX_MIN and recovered:
            flags.iloc[i:j + 1] = True
            carry_base = float(base)
            carry_until = times[j] + pd.Timedelta(minutes=_COMPRESSION_REDIP_MIN)
        elif carried:
            # Not a second dip after all: step on, so a real one starting
            # inside this stretch is still judged on its own.
            i += 1
            continue
        i = j + 1
    return flags


# ---------------------------------------------------------------------------
# Daily metrics
# ---------------------------------------------------------------------------
def _sampling_minutes(df: pd.DataFrame) -> float:
    if len(df) < 2:
        return 15.0
    diffs = df["time"].diff().dt.total_seconds().dropna() / 60
    diffs = diffs[diffs > 0]
    return float(np.clip(diffs.median(), 1.0, 15.0)) if not diffs.empty else 15.0


def _reading_minutes(day_df: pd.DataFrame) -> np.ndarray:
    """Minutes of sensor time each reading stands for.

    Each reading covers the gap to the next one, capped at 15 min (the
    LibreView historic interval) so a gap is never counted as coverage; the
    last reading gets the day's median spacing. Weighting per reading keeps
    coverage honest when 15-min CSV history and 1-min Nightscout data sit in
    the same window — a single window-wide interval made full CSV days look
    ~7 % covered and silently dropped them.
    """
    n = len(day_df)
    if n == 0:
        return np.zeros(0)
    if n == 1:
        return np.array([15.0])
    t = pd.DatetimeIndex(day_df["time"])
    # as_unit: pandas 3 parses to µs, so raw asi8 is not always nanoseconds.
    gaps = np.diff(t.as_unit("ns").asi8) / 6e10  # ns → minutes
    gaps = np.clip(gaps, 0.0, 15.0)
    positive = gaps[gaps > 0]
    last = float(np.median(positive)) if positive.size else 15.0
    return np.append(gaps, min(last, 15.0))


def _round(v: float | None, nd: int = 1) -> float | None:
    if v is None or not np.isfinite(v):
        return None
    return round(float(v), nd)


def day_metrics(day_df: pd.DataFrame, interval_min: float | None = None) -> dict[str, Any]:
    """Metrics for one local day's flagged readings (already filtered to the day).

    Early-sensor and compression-low readings are excluded. Returns only the
    coverage keys when coverage is below ``MIN_DAY_COVERAGE_PCT``.

    Coverage is time-weighted per reading (``_reading_minutes``); pass
    ``interval_min`` only to force a fixed spacing (legacy callers / tests).
    """
    day_df = day_df.sort_values("time")
    n_total = len(day_df)
    is_clean = clean_mask(day_df).to_numpy(dtype=bool)
    clean = day_df[is_clean]
    if interval_min is None:
        covered_min = float(_reading_minutes(day_df)[is_clean].sum())
    else:
        covered_min = len(clean) * interval_min
    coverage = min(100.0, covered_min / 1440 * 100)
    out: dict[str, Any] = {
        "glucose_coverage_pct": _round(coverage, 0),
        "glucose_readings": n_total,
        "glucose_compression_lows": int(day_df["compression_low"].sum()),
        "glucose_user_artefacts": int(day_df.get("user_artefact", pd.Series(dtype=bool)).sum()),
        "glucose_early_sensor": bool(day_df["early_sensor"].any()),
    }
    if coverage < MIN_DAY_COVERAGE_PCT or clean.empty:
        if n_total and bool(day_df["early_sensor"].any()) and len(clean) < n_total / 2:
            out["glucose_status"] = "sensor_warmup"
        elif n_total:
            out["glucose_status"] = "low_coverage"
        return out
    v = clean["mmol"].to_numpy()
    mean = float(v.mean())
    sd = float(v.std(ddof=1)) if len(v) > 1 else 0.0
    hours = clean["local"].dt.hour
    overnight = clean.loc[hours < 6, "mmol"]
    fasting = clean.loc[(hours >= 4) & (hours < 6), "mmol"]
    out.update({
        "glucose_mean_mmol": _round(mean),
        "glucose_sd_mmol": _round(sd, 2),
        "glucose_cv_pct": _round(sd / mean * 100 if mean else None),
        "glucose_tir_pct": _round(((v >= TIGHT_LOW_MMOL) & (v <= TIGHT_HIGH_MMOL)).mean() * 100),
        "glucose_above_pct": _round((v > TIGHT_HIGH_MMOL).mean() * 100),
        "glucose_below_pct": _round((v < TIGHT_LOW_MMOL).mean() * 100),
        "glucose_min_mmol": _round(v.min()),
        "glucose_max_mmol": _round(v.max()),
        "glucose_overnight_mmol": _round(overnight.mean()) if len(overnight) >= 3 else None,
        # Median, not mean: one short dip in the 04-06 window (an arm lain on
        # that no detector caught) used to drag the whole fasting figure down.
        "glucose_fasting_mmol": _round(fasting.median()) if len(fasting) >= 2 else None,
    })
    return {k: val for k, val in out.items() if val is not None}


# A live feed delivers a reading every 1-5 minutes; past this the phone has
# stopped answering. Past the sensor's life it has simply finished.
FEED_STALE_MIN = 45
_FEED_SENSOR_DAYS = 15


def feed_status(db_path: str, now: datetime | None = None) -> dict[str, Any]:
    """When the newest reading arrived, whatever window is on screen.

    ``stale`` means the feed went quiet while a sensor should still be
    running — the fetcher logs that as a non-fatal warning nobody reads, and
    every meal eaten meanwhile shows no response."""
    ensure_schema(db_path)
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT MAX(time) FROM glucose_readings").fetchone()
    finally:
        conn.close()
    if not row or not row[0]:
        return {"available": False}
    last = datetime.fromisoformat(str(row[0]).replace("Z", "+00:00"))
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    minutes = max(0, int((now - last).total_seconds() // 60))
    return {
        "available": True,
        "last_reading": last.astimezone().strftime("%Y-%m-%dT%H:%M"),
        "minutes_since": minutes,
        "stale": FEED_STALE_MIN < minutes <= _FEED_SENSOR_DAYS * 1440,
    }


def _utc_window(start: str, end: str, pad_days: int = 0) -> tuple[datetime, datetime]:
    """UTC bounds that safely cover local days [start, end] (+/- 1 day for tz)."""
    s = datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=timezone.utc) - timedelta(days=1 + pad_days)
    e = datetime.strptime(end, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=2)
    return s, e


_FLAGGED_CACHE: "OrderedDict[tuple, pd.DataFrame]" = OrderedDict()
_FLAGGED_CACHE_MAX = 16
_FLAGGED_CACHE_LOCK = threading.Lock()


def _readings_census(db_path: str, s_utc: datetime, e_utc: datetime) -> tuple | None:
    """(count, newest time, sum of mg/dL) for the window — changes whenever a
    reading in it is added, removed or corrected. One index-range scan."""
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            return conn.execute(
                "SELECT COUNT(*), MAX(time), TOTAL(mg_dl) FROM glucose_readings "
                "WHERE time >= ? AND time < ?",
                (_utc_iso(s_utc), _utc_iso(e_utc)),
            ).fetchone()
        finally:
            conn.close()
    except Exception:
        return None  # no table yet: don't cache


def _flagged_readings(db_path: str, s_utc: datetime, e_utc: datetime) -> pd.DataFrame:
    """``flag_quality(load_readings(...))``, memoised on the window's census.

    One dashboard load asked for the same window up to four times (meal
    analysis, suggestions, sensor plan, daily metrics), ~0.1 s each on the Pi.
    The census check makes a cache hit safe: any new or corrected reading in
    the window changes the key. Callers get a copy, never the cached frame.
    """
    census = _readings_census(db_path, s_utc, e_utc)
    key = (db_path, s_utc, e_utc, census)
    if census is not None:
        with _FLAGGED_CACHE_LOCK:
            hit = _FLAGGED_CACHE.get(key)
            if hit is not None:
                _FLAGGED_CACHE.move_to_end(key)
                return hit.copy()
    df = flag_quality(load_readings(db_path, s_utc, e_utc))
    if census is not None:
        with _FLAGGED_CACHE_LOCK:
            _FLAGGED_CACHE[key] = df.copy()
            while len(_FLAGGED_CACHE) > _FLAGGED_CACHE_MAX:
                _FLAGGED_CACHE.popitem(last=False)
    return df


def load_flagged(db_path: str, start: str, end: str,
                 user_artefacts: Sequence[Any] | None = None) -> pd.DataFrame:
    """Flagged readings covering local days [start, end].

    Loads 15 extra days before ``start`` so a sensor that began before the
    window is not mistaken for one starting at the window edge (which would
    falsely mark its readings as early-sensor). Trimmed back to the window.
    """
    s_utc, e_utc = _utc_window(start, end, pad_days=15)
    df = _flagged_readings(db_path, s_utc, e_utc)
    if df.empty:
        return df
    if user_artefacts is None:
        from garmin_insights.insights.day_tags import artefact_anchors
        lead = (datetime.strptime(start, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
        user_artefacts = artefact_anchors(db_path, lead, end)
    df = apply_user_artefacts(df, user_artefacts)
    day = df["local"].dt.strftime("%Y-%m-%d")
    return df[(day >= start) & (day <= end)].reset_index(drop=True)


def daily_metrics(db_path: str, start: str, end: str) -> dict[str, dict[str, Any]]:
    """``{local_date: metrics}`` for every day in [start, end] with readings."""
    df = load_flagged(db_path, start, end)
    if df.empty:
        return {}
    df = df.assign(_day=df["local"].dt.strftime("%Y-%m-%d"))
    return {day: day_metrics(g) for day, g in df.groupby("_day")}


def intraday_series(df: pd.DataFrame, max_points: int = 3000) -> list[dict[str, Any]]:
    """Chart-ready points ``{t: local ISO, v: mmol, f: flag}``.

    1-minute data is resampled to 5 minutes (or 15 for long windows) so a
    multi-week window stays light; flagged points keep their flag.
    """
    if df.empty:
        return []
    interval = _sampling_minutes(df)
    span_days = (df["time"].iloc[-1] - df["time"].iloc[0]).total_seconds() / 86400
    bucket = None
    if span_days > 30:
        bucket = "60min"
    elif interval < 5:
        bucket = "15min" if span_days > 7 else "5min"
    if len(df) > max_points and bucket is None:
        bucket = "15min"
    d = df.copy()
    d["flag"] = np.where(d["compression_low"], "compression",
                         np.where(d.get("user_artefact", False), "artefact",
                                  np.where(d["early_sensor"], "early", "")))
    if bucket:
        d["_b"] = d["local"].dt.floor(bucket)
        d = d.groupby("_b").agg(
            mmol=("mmol", "mean"),
            flag=("flag", lambda s: "compression" if (s == "compression").any()
                  else ("artefact" if (s == "artefact").any()
                        else ("early" if (s == "early").any() else ""))),
        ).reset_index().rename(columns={"_b": "local"})
    return [
        {"t": t.strftime("%Y-%m-%dT%H:%M"), "v": round(float(v), 2), **({"f": f} if f else {})}
        for t, v, f in zip(d["local"], d["mmol"], d["flag"])
    ]


def summary(db_path: str, start: str, end: str, include_series: bool = True) -> dict[str, Any]:
    """Everything the dashboard / agent need for a window."""
    df = load_flagged(db_path, start, end)
    if df.empty:
        return {"available": False, "start": start, "end": end, "units": "mmol/L"}
    interval = _sampling_minutes(df)
    days = {
        day: day_metrics(g)
        for day, g in df.assign(_day=df["local"].dt.strftime("%Y-%m-%d")).groupby("_day")
    }
    clean = df[clean_mask(df)]
    out: dict[str, Any] = {
        "available": True,
        "start": start,
        "end": end,
        "units": "mmol/L",
        "tight_range_mmol": [TIGHT_LOW_MMOL, TIGHT_HIGH_MMOL],
        "sampling_minutes": round(interval, 1),
        "sensors": int(df["session"].nunique()),
        "readings": len(df),
        "excluded": {
            "early_sensor": int(df["early_sensor"].sum()),
            "compression_low": int(df["compression_low"].sum()),
            "user_artefact": int(df["user_artefact"].astype(bool).sum()),
        },
        "days": days,
        "first_reading": df["local"].iloc[0].strftime("%Y-%m-%dT%H:%M"),
        "last_reading": df["local"].iloc[-1].strftime("%Y-%m-%dT%H:%M"),
    }
    if not clean.empty:
        v = clean["mmol"].to_numpy()
        out["window"] = {
            "mean_mmol": _round(v.mean()),
            "cv_pct": _round(v.std(ddof=1) / v.mean() * 100) if len(v) > 1 else None,
            "tir_pct": _round(((v >= TIGHT_LOW_MMOL) & (v <= TIGHT_HIGH_MMOL)).mean() * 100),
        }
    if include_series:
        out["series"] = intraday_series(df)
    return out
