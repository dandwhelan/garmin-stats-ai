"""Peak-time-of-day curve — personal hourly performance/energy profile.

Combines up to four intraday signals across local hours 06:00–23:00:

* **Check-in energy** (``checkins``): subjective 1–5 energy ratings (higher is better).
* **Glucose stability** (``glucose_readings`` via ``glucose.load_flagged``): clean
  within-hour time-in-tight-range (3.9–7.8 mmol/L) penalised by within-hour SD.
* **Garmin stress** (``stress_intraday``): inverted so lower stress is better;
  negative Garmin sentinels (``-1`` / ``-2``) are discarded.
* **Garmin body battery** (``body_battery_intraday``): higher is better.

Each available signal (with data in at least two distinct waking hours) is
standardised against the user's own ``(day, hour)`` observations over
``[start, end]``, blended per ``(day, hour)`` using signal weights, and
aggregated across days into a 0–100 index with 95 % confidence intervals plus
detected 2-hour peak and slump windows.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd

from garmin_insights.insights import glucose, overnight

logger = logging.getLogger(__name__)

_HOUR_START = 6
_HOUR_END = 23
_HOURS = range(_HOUR_START, _HOUR_END + 1)

_MIN_SIGNAL_HOURS = 2
_MIN_AVAILABLE_HOURS = 4

# Daytime range for peak and slump detection so sleeping hours (06:00–07:00)
# and late evening wind-down (20:00+) don't mask real waking peaks/slumps.
_DEFAULT_WAKE_HOUR = 8
_DAYTIME_WINDOW_MAX_START = 17  # pairs (h, h+1) ending by 19:00

_INDEX_CENTER = 50.0
_INDEX_SCALE = 18.0
_CI_Z = 1.96

# (signal_name, blend_weight, direction: +1 higher is better, -1 lower is better)
_SIGNAL_SPECS: tuple[tuple[str, float, float], ...] = (
    ("checkin_energy", 1.5, 1.0),
    ("glucose_stability", 1.2, 1.0),
    ("stress", 1.0, -1.0),
    ("body_battery", 0.7, 1.0),
)


def _round(value: float | None, ndigits: int = 1) -> float | None:
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if not np.isfinite(f):
        return None
    return round(f, ndigits)


def _widened_date_bounds(start: str, end: str) -> tuple[str, str]:
    """Return ``(lo_inclusive, hi_exclusive)`` widened by ±1 day for timezone safety."""
    try:
        s = datetime.strptime(start, "%Y-%m-%d")
        e = datetime.strptime(end, "%Y-%m-%d")
    except ValueError:
        return start, f"{end}T23:59:59Z"
    lo = (s - timedelta(days=1)).strftime("%Y-%m-%d")
    hi_excl = (e + timedelta(days=2)).strftime("%Y-%m-%d")
    return lo, hi_excl


def _empty_payload(
    start: str,
    end: str,
    *,
    days_covered: int = 0,
    signals_used: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "available": False,
        "start": start,
        "end": end,
        "days_covered": int(days_covered),
        "signals_used": list(signals_used) if signals_used else [],
        "peak_window": None,
        "slump_window": None,
        "hours": [],
    }


def _parse_local_iso(raw: Any) -> datetime | None:
    """Parse a local ISO timestamp (or tz-aware ISO converted to local naive)."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        ts_utc = pd.Timestamp(dt).tz_convert("UTC")
        local_idx = overnight._to_local_naive(pd.DatetimeIndex([ts_utc]))
        return local_idx[0].to_pydatetime()
    return dt


# ---------------------------------------------------------------------------
# Signal loaders — each returns per-(day, hour) observations in [start, end],
# hours 6..23.
# ---------------------------------------------------------------------------
def _load_checkin_energy(db_path: str, start: str, end: str) -> pd.DataFrame:
    cols = ["day", "hour", "value"]
    lo, hi_excl = _widened_date_bounds(start, end)
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            rows = conn.execute(
                "SELECT checked_at, energy FROM checkins "
                "WHERE energy IS NOT NULL AND checked_at >= ? AND checked_at < ?",
                (lo, hi_excl),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.debug("peak_time: checkins unavailable: %s", exc)
        return pd.DataFrame(columns=cols)

    records: list[tuple[str, int, float]] = []
    for checked_at, energy in rows:
        dt = _parse_local_iso(checked_at)
        if dt is None:
            continue
        try:
            val = float(energy)
        except (TypeError, ValueError):
            continue
        if not np.isfinite(val):
            continue
        day = dt.strftime("%Y-%m-%d")
        hour = dt.hour
        if start <= day <= end and _HOUR_START <= hour <= _HOUR_END:
            records.append((day, hour, val))

    if not records:
        return pd.DataFrame(columns=cols)
    df = pd.DataFrame(records, columns=cols)
    return df.groupby(["day", "hour"], as_index=False)["value"].mean()


def _load_glucose_stability(db_path: str, start: str, end: str) -> pd.DataFrame:
    cols = ["day", "hour", "value", "tir_pct", "sd_mmol"]
    try:
        df = glucose.load_flagged(db_path, start, end)
    except Exception as exc:
        logger.debug("peak_time: glucose unavailable: %s", exc)
        return pd.DataFrame(columns=cols)
    if df.empty:
        return pd.DataFrame(columns=cols)

    clean = df[~df["early_sensor"] & ~df["compression_low"]]
    if clean.empty:
        return pd.DataFrame(columns=cols)

    day = clean["local"].dt.strftime("%Y-%m-%d")
    hour = clean["local"].dt.hour
    mask = (day >= start) & (day <= end) & (hour >= _HOUR_START) & (hour <= _HOUR_END)
    clean = clean.loc[mask]
    if clean.empty:
        return pd.DataFrame(columns=cols)

    mmol = pd.to_numeric(clean["mmol"], errors="coerce")
    valid = mmol.notna()
    clean = clean.loc[valid]
    mmol = mmol.loc[valid]
    if clean.empty:
        return pd.DataFrame(columns=cols)

    in_range = (
        (mmol >= glucose.TIGHT_LOW_MMOL) & (mmol <= glucose.TIGHT_HIGH_MMOL)
    ).astype(float)
    work = pd.DataFrame({
        "day": clean["local"].dt.strftime("%Y-%m-%d").to_numpy(),
        "hour": clean["local"].dt.hour.to_numpy(dtype=int),
        "mmol": mmol.to_numpy(dtype=float),
        "in_range": in_range.to_numpy(dtype=float),
    })
    agg = work.groupby(["day", "hour"], as_index=False).agg(
        tir_frac=("in_range", "mean"),
        sd_mmol=("mmol", "std"),  # ddof=1; NaN when only 1 point in hour
    )
    agg["value"] = agg["tir_frac"] - 0.5 * agg["sd_mmol"].fillna(0.0)
    agg["tir_pct"] = agg["tir_frac"] * 100.0
    return agg[cols]


# Garmin records stress as -2 ("too active") during a workout, which is
# already discarded, but it reads high for a while afterwards as heart rate
# settles — that is exertion, not an energy slump. Drop this long after each
# recorded activity (plus the activity itself, in case a device does report it).
_POST_ACTIVITY_MASK_MIN = 30


def _activity_mask_windows(db_path: str, start: str, end: str) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
    """Local-naive (start, end + mask) windows around recorded activities."""
    from garmin_insights.insights import meals  # local import: meals is heavier

    pad = pd.Timedelta(minutes=_POST_ACTIVITY_MASK_MIN)
    try:
        return [(a, b + pad) for a, b in meals._activity_windows(db_path, start, end)]
    except Exception as exc:
        logger.debug("peak_time: activity windows unavailable: %s", exc)
        return []


def _load_garmin_intraday(
    db_path: str,
    table: str,
    column: str,
    start: str,
    end: str,
    exclude_windows: list[tuple[pd.Timestamp, pd.Timestamp]] | None = None,
) -> pd.DataFrame:
    cols = ["day", "hour", "value"]
    lo, hi_excl = _widened_date_bounds(start, end)
    sql = (
        f"SELECT time, {column} AS val FROM {table} "
        f"WHERE time >= ? AND time < ? AND {column} IS NOT NULL AND {column} >= 0"
    )
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            df = pd.read_sql_query(sql, conn, params=(lo, hi_excl))
        finally:
            conn.close()
    except Exception as exc:
        logger.debug("peak_time: %s unavailable: %s", table, exc)
        return pd.DataFrame(columns=cols)
    if df.empty:
        return pd.DataFrame(columns=cols)

    ts = pd.to_datetime(df["time"], format="ISO8601", utc=True, errors="coerce")
    vals = pd.to_numeric(df["val"], errors="coerce")
    valid = ts.notna() & vals.notna() & (vals >= 0)
    if not valid.any():
        return pd.DataFrame(columns=cols)

    local = overnight._to_local_naive(pd.DatetimeIndex(ts[valid]))
    day = local.strftime("%Y-%m-%d")
    hour = local.hour
    in_window = (day >= start) & (day <= end) & (hour >= _HOUR_START) & (hour <= _HOUR_END)
    if exclude_windows:
        masked = np.zeros(len(local), dtype=bool)
        for a, b in exclude_windows:
            masked |= (local >= a) & (local <= b)
        in_window = in_window & ~masked
    if not in_window.any():
        return pd.DataFrame(columns=cols)

    work = pd.DataFrame({
        "day": day[in_window],
        "hour": hour[in_window].astype(int),
        "value": vals[valid].to_numpy(dtype=float)[in_window],
    })
    return work.groupby(["day", "hour"], as_index=False)["value"].mean()


def _estimate_wake_hour(db_path: str, start: str, end: str, bb_frame: pd.DataFrame) -> int:
    """Estimate typical local wake hour (rounded up to first full waking hour).

    Uses ``sleep_summary.time`` (wake timestamp) when available; falls back to
    the hour where mean Body Battery stops rising (transition from sleep
    recharging to waking drain), clamped to [7, 10].
    """
    lo, hi_excl = _widened_date_bounds(start, end)
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            rows = conn.execute(
                "SELECT time FROM sleep_summary WHERE time >= ? AND time < ?",
                (lo, hi_excl),
            ).fetchall()
        finally:
            conn.close()
        if rows:
            ts = pd.to_datetime([r[0] for r in rows], format="ISO8601", utc=True, errors="coerce").dropna()
            if len(ts) >= 2:
                local = overnight._to_local_naive(pd.DatetimeIndex(ts))
                days = local.strftime("%Y-%m-%d")
                in_win = local[(days >= start) & (days <= end)]
                if len(in_win) >= 2:
                    dec_hours = in_win.hour + in_win.minute / 60.0
                    # Keep realistic morning wake times (04:00–12:00)
                    morning = dec_hours[(dec_hours >= 4.0) & (dec_hours <= 12.0)]
                    if len(morning) >= 2:
                        return int(np.clip(int(np.ceil(float(np.median(morning)))), 7, 10))
    except Exception:
        pass

    # Fallback: if Body Battery rises from 06→07 (still sleeping), start waking at 08.
    if not bb_frame.empty:
        hm = _hour_means(bb_frame, "value")
        if 6 in hm and 7 in hm and hm[7] > hm[6] + 1.0:
            return _DEFAULT_WAKE_HOUR
    return 7


def _detrend_by_hour(frame: pd.DataFrame) -> np.ndarray:
    """Remove monotonic clock-time drift (e.g. Body Battery's all-day linear decay).

    Preserves non-linear hour-to-hour bumps (peaks and slumps) while keeping
    flat-baseline synthetic series intact.
    """
    hours = frame["hour"].to_numpy(dtype=float)
    vals = frame["value"].to_numpy(dtype=float)
    if len(vals) < 3 or np.std(hours) < 1e-9:
        return vals
    slope, intercept = np.polyfit(hours, vals, 1)
    # Only remove downward monotonic drain (typical daytime BB decay); keep upward/flat shapes.
    if slope < -0.5:
        return vals - (slope * hours + intercept)
    return vals


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def compute_peak_time_profile(db_path: str, start: str, end: str) -> dict[str, Any]:
    """Compute a personal hourly performance/energy profile across hours 6..23."""
    if not db_path or not os.path.exists(db_path) or start > end:
        return _empty_payload(start, end)

    raw_frames: dict[str, pd.DataFrame] = {
        "checkin_energy": _load_checkin_energy(db_path, start, end),
        "glucose_stability": _load_glucose_stability(db_path, start, end),
        "stress": _load_garmin_intraday(
            db_path, "stress_intraday", "stress_level", start, end,
            exclude_windows=_activity_mask_windows(db_path, start, end),
        ),
        "body_battery": _load_garmin_intraday(
            db_path, "body_battery_intraday", "body_battery_level", start, end
        ),
    }

    wake_hour = _estimate_wake_hour(db_path, start, end, raw_frames["body_battery"])

    signals_used: list[str] = []
    weighted_sum: dict[tuple[str, int], float] = defaultdict(float)
    weight_total: dict[tuple[str, int], float] = defaultdict(float)

    for name, weight, direction in _SIGNAL_SPECS:
        frame = raw_frames[name]
        if frame.empty or frame["hour"].nunique() < _MIN_SIGNAL_HOURS:
            continue
        signals_used.append(name)
        if name == "body_battery":
            vals = _detrend_by_hour(frame)
        else:
            vals = frame["value"].to_numpy(dtype=float)
        # Standardise against waking daytime hours (wake_hour..21) when available so
        # sleeping hours at 06:00 or 23:00 don't skew the waking mean/SD.
        waking_mask = (frame["hour"] >= wake_hour) & (frame["hour"] <= 21)
        ref_vals = vals[waking_mask.to_numpy()] if waking_mask.sum() >= 4 else vals
        mean = float(np.mean(ref_vals))
        sd = float(np.std(ref_vals, ddof=1))
        if np.isfinite(sd) and sd > 1e-9:
            z_scores = direction * (vals - mean) / sd
        else:
            z_scores = np.zeros_like(vals, dtype=float)
        for day, hour, z in zip(frame["day"], frame["hour"], z_scores):
            key = (str(day), int(hour))
            weighted_sum[key] += weight * float(z)
            weight_total[key] += weight

    if not weighted_sum:
        return _empty_payload(start, end, signals_used=signals_used)

    by_hour: dict[int, list[float]] = {h: [] for h in _HOURS}
    days_seen: set[str] = set()
    for (day, hour), wsum in weighted_sum.items():
        w = weight_total[(day, hour)]
        if w <= 0:
            continue
        days_seen.add(day)
        by_hour[hour].append(wsum / w)

    hours_with_data = sum(1 for h in _HOURS if by_hour[h])
    if hours_with_data < _MIN_AVAILABLE_HOURS:
        return _empty_payload(
            start,
            end,
            days_covered=len(days_seen),
            signals_used=signals_used,
        )

    # Raw per-hour averages for inspection.
    stress_by_h = _hour_means(raw_frames["stress"], "value")
    bb_by_h = _hour_means(raw_frames["body_battery"], "value")
    energy_by_h = _hour_means(raw_frames["checkin_energy"], "value")
    glu_tir_by_h = _hour_means(raw_frames["glucose_stability"], "tir_pct")
    glu_sd_by_h = _hour_means(raw_frames["glucose_stability"], "sd_mmol")

    raw_index_by_hour: dict[int, float] = {}
    hours_out: list[dict[str, Any]] = []

    for h in _HOURS:
        z_vals = by_hour[h]
        n_days = len(z_vals)
        if n_days == 0:
            index = None
            ci_low = None
            ci_high = None
        else:
            z_mean = float(np.mean(z_vals))
            raw_idx = float(np.clip(_INDEX_CENTER + _INDEX_SCALE * z_mean, 0.0, 100.0))
            raw_index_by_hour[h] = raw_idx
            index = round(raw_idx, 1)
            if n_days >= 2:
                z_se = float(np.std(z_vals, ddof=1) / np.sqrt(n_days))
                ci_low = round(
                    float(np.clip(_INDEX_CENTER + _INDEX_SCALE * (z_mean - _CI_Z * z_se), 0.0, 100.0)),
                    1,
                )
                ci_high = round(
                    float(np.clip(_INDEX_CENTER + _INDEX_SCALE * (z_mean + _CI_Z * z_se), 0.0, 100.0)),
                    1,
                )
            else:
                ci_low = index
                ci_high = index

        hours_out.append({
            "hour": h,
            "label": f"{h:02d}:00",
            "index": index,
            "ci_low": ci_low,
            "ci_high": ci_high,
            "n_days": n_days,
            "stress_avg": _round(stress_by_h.get(h), 1),
            "body_battery_avg": _round(bb_by_h.get(h), 1),
            "energy_avg": _round(energy_by_h.get(h), 2),
            "glucose_tir_pct": _round(glu_tir_by_h.get(h), 1),
            "glucose_sd_mmol": _round(glu_sd_by_h.get(h), 2),
        })

    # Peak & slump 2-hour windows over waking daytime pairs (wake_hour..17 → ending by 19:00)
    # so sleeping hours (06:00–07:00) and late evening wind-down don't mask daytime rhythm.
    pairs: list[tuple[int, float]] = [
        (h, (raw_index_by_hour[h] + raw_index_by_hour[h + 1]) / 2.0)
        for h in range(_HOUR_START, _HOUR_END)
        if h in raw_index_by_hour and (h + 1) in raw_index_by_hour
    ]
    peak_window: dict[str, Any] | None = None
    slump_window: dict[str, Any] | None = None
    if pairs:
        daytime_pairs = [
            (h, val)
            for h, val in pairs
            if wake_hour <= h <= _DAYTIME_WINDOW_MAX_START
        ]
        pool = daytime_pairs if daytime_pairs else pairs
        best_h, best_val = max(pool, key=lambda item: item[1])
        peak_window = _window_dict(best_h, best_val)

        worst_h, worst_val = min(pool, key=lambda item: item[1])
        slump_window = _window_dict(worst_h, worst_val)

    return {
        "available": True,
        "start": start,
        "end": end,
        "days_covered": len(days_seen),
        "wake_hour": wake_hour,
        "signals_used": signals_used,
        "peak_window": peak_window,
        "slump_window": slump_window,
        "hours": hours_out,
    }


def _hour_means(frame: pd.DataFrame, col: str) -> dict[int, float]:
    if frame.empty or col not in frame.columns:
        return {}
    grouped = frame.groupby("hour")[col].mean().dropna()
    return {int(h): float(v) for h, v in grouped.items()}


def _window_dict(start_hour: int, mean_index: float) -> dict[str, Any]:
    end_hour = start_hour + 2
    return {
        "start_hour": start_hour,
        "end_hour": end_hour,
        "label": f"{start_hour:02d}:00-{end_hour:02d}:00",
        "index": round(mean_index, 1),
    }
