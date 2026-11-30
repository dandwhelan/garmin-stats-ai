"""Statistical analysis tools — correlation, trend detection, anomaly flagging.

These run locally in Python (no LLM cost) and can also be invoked by the
LLM agent as tools via the tool-calling interface.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd
import difflib

from garmin_insights.db.memory import MemoryStore
from garmin_insights.stats_utils import (
    NEXT_DAY_LAG_METRICS,
    benjamini_hochberg,
    pearson_r_p,
    scipy_stats,
)

logger = logging.getLogger(__name__)


@dataclass
class ComparisonResult:
    behavior: str
    metric: str
    mean_with: float | None
    mean_without: float | None
    n_with: int
    n_without: int
    difference: float | None
    pct_change: float | None
    p_value: float | None
    significant: bool
    cohens_d: float | None = None
    confounders: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "behavior": self.behavior,
            "metric": self.metric,
            "mean_with": round(self.mean_with, 2) if self.mean_with is not None else None,
            "mean_without": round(self.mean_without, 2) if self.mean_without is not None else None,
            "n_with": self.n_with,
            "n_without": self.n_without,
            "difference": round(self.difference, 2) if self.difference is not None else None,
            "pct_change": round(self.pct_change, 1) if self.pct_change is not None else None,
            "p_value": round(self.p_value, 4) if self.p_value is not None else None,
            "cohens_d": round(self.cohens_d, 2) if self.cohens_d is not None else None,
            "effect_size": _effect_size_label(self.cohens_d),
            "significant": self.significant,
            **({"confounders": self.confounders} if self.confounders else {}),
        }


# Behaviours people log together are not independent findings, and almost
# anything logged on a non-drinking day inherits alcohol's (large) effect.
ALCOHOL_BEHAVIOR = "Alcohol"
# Jaccard, not "share of the rarer behaviour": a behaviour logged almost
# daily (morning coffee) covers every other behaviour's days without being
# the same habit. Two behaviours are one finding when they share most of
# their days BOTH ways.
_CO_OCCUR_MIN_OVERLAP = 0.7
_CO_OCCUR_MIN_DAYS = 5
_CONTROL_MIN_ARM = 5          # below this the controlled test says nothing


def _welch(a: list[float], b: list[float]) -> tuple[float | None, float | None]:
    """(difference of means, two-sided p) or (None, None) when too thin."""
    if len(a) < 2 or len(b) < 2:
        return (float(np.mean(a) - np.mean(b)) if a and b else None), None
    _t, p = scipy_stats().ttest_ind(a, b, equal_var=False)
    return float(np.mean(a) - np.mean(b)), float(p)


def _confounder_report(records: list[dict[str, Any]], behavior: str,
                       difference: float | None, p_value: float | None) -> dict[str, Any] | None:
    """What else was true on these days.

    ``records`` is one entry per compared day: ``value`` (the metric),
    ``on`` (behaviour present), ``alcohol`` (alcohol logged that day) and
    ``others`` (the other behaviours logged). Returns the alcohol-controlled
    comparison and any behaviour that co-occurs with this one, so a finding
    is never read as an independent effect when it isn't one.
    """
    out: dict[str, Any] = {}
    if behavior != ALCOHOL_BEHAVIOR:
        sober_on = [r["value"] for r in records if r["on"] and not r["alcohol"]]
        sober_off = [r["value"] for r in records if not r["on"] and not r["alcohol"]]
        if len(sober_on) >= _CONTROL_MIN_ARM and len(sober_off) >= _CONTROL_MIN_ARM:
            diff, p = _welch(sober_on, sober_off)
            ctrl = {
                "difference": round(diff, 2) if diff is not None else None,
                "p_value": round(p, 4) if p is not None else None,
                "significant": bool(p is not None and p < 0.05),
                "n_with": len(sober_on), "n_without": len(sober_off),
            }
            # The finding only held because these were the days off the drink.
            ctrl["explains_the_effect"] = bool(
                p_value is not None and p_value < 0.05 and not ctrl["significant"]
                and difference is not None and diff is not None
                and abs(diff) < abs(difference) / 2
            )
            out["alcohol_controlled"] = ctrl

    on_days = [r for r in records if r["on"]]
    shared = []
    for other in {name for r in on_days for name in r["others"]}:
        both = sum(1 for r in on_days if other in r["others"])
        either = sum(1 for r in records if r["on"] or other in r["others"])
        if both < _CO_OCCUR_MIN_DAYS or not either:
            continue
        jaccard = both / either
        if jaccard >= _CO_OCCUR_MIN_OVERLAP:
            shared.append({"behavior": other, "days": both, "overlap_pct": round(jaccard * 100)})
    if shared:
        shared.sort(key=lambda x: -x["overlap_pct"])
        out["co_occurs_with"] = shared[:5]
    return out or None


@dataclass
class TrendResult:
    metric: str
    direction: str  # "increasing", "decreasing", "stable"
    slope_per_day: float
    r_squared: float
    days_analyzed: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "direction": self.direction,
            "slope_per_day": round(self.slope_per_day, 3),
            "r_squared": round(self.r_squared, 3),
            "days_analyzed": self.days_analyzed,
        }


@dataclass
class AnomalyResult:
    metric: str
    date: str
    value: float
    baseline_mean: float
    baseline_std: float
    z_score: float
    direction: str  # "above" or "below"

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "date": self.date,
            "value": round(self.value, 2),
            "baseline_mean": round(self.baseline_mean, 2),
            "baseline_std": round(self.baseline_std, 2),
            "z_score": round(self.z_score, 2),
            "direction": self.direction,
        }


def _cohens_d(a: list[float], b: list[float]) -> float | None:
    """Standardised mean difference between two samples (pooled SD).

    A p-value says "is there an effect"; Cohen's d says "how big" on a
    baseline-independent scale, so the agent can distinguish a reliable-but-
    trivial 2-point sleep-score shift from a meaningful one. Returns ``None``
    when either group has <2 points or the pooled SD is zero.
    """
    if len(a) < 2 or len(b) < 2:
        return None
    va, vb = np.var(a, ddof=1), np.var(b, ddof=1)
    na, nb = len(a), len(b)
    pooled = ((na - 1) * va + (nb - 1) * vb) / (na + nb - 2)
    if pooled <= 0:
        return None
    return float((np.mean(a) - np.mean(b)) / np.sqrt(pooled))


def _effect_size_label(d: float | None) -> str | None:
    """Cohen's conventional magnitude bands for |d|."""
    if d is None:
        return None
    ad = abs(d)
    if ad < 0.2:
        return "negligible"
    if ad < 0.5:
        return "small"
    if ad < 0.8:
        return "medium"
    return "large"


def _baseline_scale(baseline: dict[str, Any]) -> float | None:
    """Pick the standard deviation to normalise a deviation against.

    A z-score must divide by the spread of the SAME window its mean comes from.
    Baselines are compared against ``avg_30d``, so the matching scale is
    ``std_30d``. The 7-day std was previously used here — with only 7 points it
    is very noisy and shrinks during a stable week, so identical deviations
    swung between "1.2σ" and "2.5σ" purely from denominator instability. Fall
    back to ``std_7d`` only when the 30-day std is missing (sparse history).
    """
    std = baseline.get("std_30d")
    if std is None or std == 0:
        std = baseline.get("std_7d")
    if std is None or std == 0:
        return None
    return float(std)


# Metrics that accumulate throughout the day — incomplete days give false readings
_CUMULATIVE_METRICS = {
    "totalSteps", "totalDistanceMeters", "activeKilocalories",
    "moderateIntensityMinutes", "vigorousIntensityMinutes",
    "stressPercentage", "highStressPercentage",
    "bodyBatteryDrainedValue", "bodyBatteryChargedValue",
    "sleepingSeconds", "sedentarySeconds",
    # Not sums, but only final at end of day: the battery floor happens in the
    # evening and the day's max HR can rise until midnight, so a mid-day value
    # reads as a false "above baseline" anomaly.
    "bodyBatteryLowestValue", "maxHeartRate",
}


def _behavior_present(entry: dict | None) -> bool:
    """Presence convention shared across the codebase: status==1 OR value>0."""
    return bool(entry) and (
        entry.get("status") == 1 or (entry.get("value") or 0) > 0
    )


# A day counts as journaled when something was logged present within this
# many days either side — tolerant of short gaps (a genuine all-"no" day, a
# single-behaviour tracker) while excluding a stretch where logging stopped.
JOURNAL_ACTIVE_RADIUS_DAYS = 3


# Mirrors insights.supplements.LIFESTYLE_PREFIX (kept literal to avoid an
# import cycle through the insights package).
SUPPLEMENT_PREFIX = "Supplement: "


def journal_active_dates(present_dates) -> set[str]:
    """Dates (YYYY-MM-DD) on which the lifestyle journal was in use.

    Garmin writes a status-0 row for every tracked behaviour every day, whether
    or not the user opened the journal, so "logged no" and "didn't log" are
    indistinguishable. Once a user stops journaling, every later day would land
    in a comparison's "behaviour absent" arm and bias it; only days near an
    actual logged-present entry are evidence the journal was in use.
    """
    from datetime import datetime, timedelta

    active: set[str] = set()
    for d in present_dates:
        try:
            day = datetime.strptime(str(d)[:10], "%Y-%m-%d")
        except ValueError:
            continue
        for off in range(-JOURNAL_ACTIVE_RADIUS_DAYS, JOURNAL_ACTIVE_RADIUS_DAYS + 1):
            active.add((day + timedelta(days=off)).strftime("%Y-%m-%d"))
    return active


class AnalysisEngine:
    """Statistical analysis functions for health data."""

    def __init__(self, memory: MemoryStore) -> None:
        self._memory = memory

    def baseline_days_available(self, window_days: int = 30) -> int:
        """Complete days with a resting-heart-rate reading inside the rolling
        baseline window. Feeds the <21-day low-confidence guard (proactive
        scanner + portable prompt) — this method was previously missing, so
        that guard could never fire."""
        from datetime import datetime, timedelta

        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        start = (datetime.now() - timedelta(days=window_days)).strftime("%Y-%m-%d")
        summaries = self._memory.get_daily_summaries_range(start, yesterday)
        return len([
            s for s in summaries
            if s.get("is_complete", True) and s.get("restingHeartRate") is not None
        ])

    def _filter_summaries(self, summaries: list, metric: str) -> list:
        """Remove incomplete days if the metric is cumulative."""
        if metric in _CUMULATIVE_METRICS:
            return [s for s in summaries if s.get("is_complete", True)]
        return summaries

    def find_matching_behavior(self, target: str, available_behaviors: list[str]) -> str | None:
        """Find the best match for a behavior name (case-insensitive, fuzzy)."""
        target_lower = target.lower()
        
        # 1. Exact match (case-insensitive)
        for b in available_behaviors:
            if b.lower() == target_lower:
                return b
                
        # 2. Substring match (e.g. "caffeine" -> "Morning Caffeine")
        for b in available_behaviors:
            if target_lower in b.lower():
                return b

        # 3. Fuzzy match (spelling mistakes)
        matches = difflib.get_close_matches(target, available_behaviors, n=1, cutoff=0.7)
        return matches[0] if matches else None

    def compare_metric_with_behavior(
        self, behavior: str, metric: str, days: int = 90
    ) -> ComparisonResult | None:
        """Split days by a lifestyle behavior (on/off) and compare a metric's means.

        Uses Welch's t-test for significance. Supports fuzzy matching for behavior names.
        """
        from datetime import datetime, timedelta

        today = datetime.now().strftime("%Y-%m-%d")
        start = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        summaries = self._memory.get_daily_summaries_range(start, today)
        summaries = self._filter_summaries(summaries, metric)

        vals_with: list[float] = []
        vals_without: list[float] = []
        records: list[dict[str, Any]] = []

        # Auto-detect lag for night-derived metrics: behavior on Day T affects
        # the night recorded on Day T+1. Policy shared with the dashboard's
        # behavior-impact chart via stats_utils.NEXT_DAY_LAG_METRICS.
        shift_days = 1 if metric in NEXT_DAY_LAG_METRICS else 0

        # Find the canonical behavior name from the data to ensure consistency
        # We scan all summaries to find available behaviors first
        all_behaviors = set()
        for s in summaries:
            all_behaviors.update(s.get("lifestyle", {}).keys())
        
        canonical_behavior = self.find_matching_behavior(behavior, list(all_behaviors))
        if not canonical_behavior:
            # Debug, not warning: the proactive scanner runs every behaviour
            # rule in the KB against every user, so a rule whose behaviour this
            # user simply doesn't log takes this path ~20 times per scan. At
            # warning level that buried the real warnings in the Pi's log. The
            # direct tool path surfaces the miss to the caller via None.
            logger.debug("Behavior '%s' not found in recent data (checked %d behaviors).",
                         behavior, len(all_behaviors))
            return None

        # Map each calendar day to its summary so the behavior→metric lag is
        # joined on the ACTUAL next date, not the next row. With a positional
        # +1 shift, any missing day (unworn watch / sync gap) pairs a behavior
        # with the wrong night's sleep. Look the target date up explicitly.
        by_date = {s["date"]: s for s in summaries if s.get("date")}
        # Supplements (Journal log) and Garmin behaviours are logged in
        # different places, so each only vouches for its own family: a
        # supplement-only day must not make an unlogged Garmin behaviour a "no".
        is_supp = canonical_behavior.startswith(SUPPLEMENT_PREFIX)
        active_dates = journal_active_dates(
            s["date"] for s in summaries
            if s.get("date") and any(
                _behavior_present(e)
                for name, e in (s.get("lifestyle") or {}).items()
                if name.startswith(SUPPLEMENT_PREFIX) == is_supp
            )
        )

        for s in summaries:
            behavior_date = s.get("date")
            if behavior_date is None:
                continue
            if shift_days:
                try:
                    target = datetime.strptime(behavior_date, "%Y-%m-%d") + timedelta(days=shift_days)
                except ValueError:
                    continue
                metric_row = by_date.get(target.strftime("%Y-%m-%d"))
            else:
                metric_row = s
            if metric_row is None:
                continue

            metric_val = metric_row.get(metric)
            if metric_val is None:
                continue

            lifestyle = s.get("lifestyle", {})
            behavior_data = lifestyle.get(canonical_behavior)

            # Check if behavior was present (status=1)
            on = bool(behavior_data and behavior_data.get("status") == 1)
            if on:
                vals_with.append(float(metric_val))
            elif behavior_date in active_dates:
                vals_without.append(float(metric_val))
            else:
                continue
            records.append({
                "value": float(metric_val),
                "on": on,
                "alcohol": _behavior_present(lifestyle.get(ALCOHOL_BEHAVIOR)),
                "others": {name for name, e in lifestyle.items()
                           if name != canonical_behavior and _behavior_present(e)},
            })

        # We allow N=1 for descriptive stats, even if significance test is impossible
        if len(vals_with) < 1 or len(vals_without) < 1:
            return None # Cannot compare if never occurred or always occurred

        if len(vals_with) < 2 or len(vals_without) < 2:
             # Not enough for t-test, but return means for descriptive insight
             diff = None
             if vals_with and vals_without:
                 diff = float(np.mean(vals_with) - np.mean(vals_without))
                 
             return ComparisonResult(
                behavior=behavior, metric=metric,
                mean_with=np.mean(vals_with) if vals_with else None,
                mean_without=np.mean(vals_without) if vals_without else None,
                n_with=len(vals_with), n_without=len(vals_without),
                difference=diff,
                pct_change=None, p_value=None, significant=False,
            )

        mean_w = float(np.mean(vals_with))
        mean_wo = float(np.mean(vals_without))
        diff = mean_w - mean_wo
        pct = (diff / abs(mean_wo) * 100) if mean_wo != 0 else None

        t_stat, p_val = scipy_stats().ttest_ind(vals_with, vals_without, equal_var=False)

        return ComparisonResult(
            behavior=behavior, metric=metric,
            mean_with=mean_w, mean_without=mean_wo,
            n_with=len(vals_with), n_without=len(vals_without),
            difference=diff, pct_change=pct,
            p_value=float(p_val), significant=bool(p_val < 0.05),
            cohens_d=_cohens_d(vals_with, vals_without),
            confounders=_confounder_report(records, canonical_behavior, diff, float(p_val)),
        )

    def evaluate_experiment(
        self,
        behavior: str,
        metric: str,
        start_date: str,
        lag_days: int = 1,
        min_days_per_arm: int = 5,
        date_resolver: Callable[[str, str], tuple[set[str], set[str]]] | None = None,
    ) -> dict | None:
        """Evaluate an n-of-1 self-experiment: a target metric on days the user
        performed a behaviour vs days they did not, since ``start_date``.

        Reuses ``compare_metric_with_behavior``'s date-based lag join. With
        ``lag_days=1`` a behaviour logged the evening of day X is paired with
        the metric recorded on day X+1 — the repo's "align behaviours to the
        night they affect" rule — since sleep/overnight metrics are keyed to the
        wake-up date. ``lag_days=0`` compares the same calendar day. Today is
        excluded (its data is incomplete). Behaviour names are resolved fuzzily
        against what's actually logged in the window, unless ``date_resolver``
        is supplied (e.g. for meal-based experiments), in which case only
        ``eligible_dates`` are included and partitioned by ``on_dates``.

        Returns ``None`` only when the metric never appears in the window;
        otherwise a dict of arm sizes, means, effect and significance — even
        when one arm is still empty (the caller reports insufficient data).
        """
        from datetime import datetime, timedelta

        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        summaries = self._memory.get_daily_summaries_range(start_date, yesterday)
        summaries = self._filter_summaries(summaries, metric)

        # Metric never recorded in the window → nothing to evaluate.
        if not any(s.get(metric) is not None for s in summaries):
            return None

        try:
            start_d = datetime.strptime(start_date, "%Y-%m-%d").date()
            yest_d = datetime.strptime(yesterday, "%Y-%m-%d").date()
            days_elapsed = max(0, (yest_d - start_d).days + 1)
        except ValueError:
            days_elapsed = len(summaries)

        # Resolve behaviour dates either via an external resolver (e.g. meals)
        # or fuzzily against the Garmin lifestyle journal in the window.
        on_dates: set[str] | None = None
        eligible_dates: set[str] | None = None
        canonical: str | None = None
        if date_resolver is not None:
            on_dates, eligible_dates = date_resolver(start_date, yesterday)
        else:
            all_behaviors: set[str] = set()
            for s in summaries:
                all_behaviors.update(s.get("lifestyle", {}).keys())
            canonical = self.find_matching_behavior(behavior, list(all_behaviors))

        # Look the lagged target date up explicitly so a missing day (unworn
        # watch / sync gap) never pairs a behaviour with the wrong night.
        by_date = {s["date"]: s for s in summaries if s.get("date")}

        vals_on: list[float] = []
        vals_off: list[float] = []
        for s in summaries:
            behavior_date = s.get("date")
            if behavior_date is None:
                continue
            if eligible_dates is not None and behavior_date not in eligible_dates:
                continue
            if lag_days:
                try:
                    target = datetime.strptime(behavior_date, "%Y-%m-%d") + timedelta(days=lag_days)
                except ValueError:
                    continue
                metric_row = by_date.get(target.strftime("%Y-%m-%d"))
            else:
                metric_row = s
            if metric_row is None:
                continue
            metric_val = metric_row.get(metric)
            if metric_val is None:
                continue

            if on_dates is not None:
                (vals_on if behavior_date in on_dates else vals_off).append(float(metric_val))
            else:
                behavior_data = s.get("lifestyle", {}).get(canonical) if canonical else None
                # No journal_active_dates gate here: the experiment protocol has the
                # user leave the journal unlogged on off-days, so every day since
                # the start date is a deliberate on- or off-day.
                (vals_on if _behavior_present(behavior_data) else vals_off).append(float(metric_val))

        n_on, n_off = len(vals_on), len(vals_off)
        mean_on = float(np.mean(vals_on)) if vals_on else None
        mean_off = float(np.mean(vals_off)) if vals_off else None
        difference = (mean_on - mean_off) if (mean_on is not None and mean_off is not None) else None
        pct_change = (difference / abs(mean_off) * 100) if (difference is not None and mean_off) else None

        # Welch t-test when both arms have >=2 points; graceful p=None otherwise
        # (matches stats_utils' SciPy-absent fallback rather than crashing).
        p_value: float | None = None
        if n_on >= 2 and n_off >= 2:
            try:
                _t, p_value = scipy_stats().ttest_ind(vals_on, vals_off, equal_var=False)
                p_value = float(p_value)
                if p_value != p_value:  # NaN (zero-variance arm)
                    p_value = None
            except Exception:  # pragma: no cover - defensive
                p_value = None
        cohens_d = _cohens_d(vals_on, vals_off)

        return {
            "behavior": canonical or behavior,
            "metric": metric,
            "start_date": start_date,
            "days_elapsed": days_elapsed,
            "n_on": n_on,
            "n_off": n_off,
            "mean_on": mean_on,
            "mean_off": mean_off,
            "difference": difference,
            "pct_change": pct_change,
            "p_value": p_value,
            "cohens_d": cohens_d,
            "effect_size": _effect_size_label(cohens_d),
            "compliance": round(n_on / days_elapsed, 2) if days_elapsed else None,
            "sufficient_data": n_on >= min_days_per_arm and n_off >= min_days_per_arm,
        }

    def detect_trend(
        self, metric: str, days: int = 30
    ) -> TrendResult | None:
        """Detect a linear trend over a rolling window."""
        from datetime import datetime, timedelta

        today = datetime.now().strftime("%Y-%m-%d")
        start = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        summaries = self._memory.get_daily_summaries_range(start, today)
        summaries = self._filter_summaries(summaries, metric)

        # Regress against actual day offsets, not row positions — otherwise a
        # missing day (unworn watch, sync gap) silently compresses the x-axis and
        # mislabels "slope per day". Anchor day 0 at the first available reading.
        day0: datetime | None = None
        x_days: list[float] = []
        values: list[float] = []
        for s in summaries:
            val = s.get(metric)
            if val is None:
                continue
            try:
                d = datetime.strptime(s["date"], "%Y-%m-%d")
            except (KeyError, ValueError):
                continue
            if day0 is None:
                day0 = d
            x_days.append((d - day0).days)
            values.append(float(val))

        if len(values) < 3:
            return None

        x = np.asarray(x_days, dtype=float)
        slope, intercept, r_val, p_val, std_err = scipy_stats().linregress(x, values)

        if abs(r_val) > 0.3:
            direction = "increasing" if slope > 0 else "decreasing"
        else:
            direction = "stable"

        return TrendResult(
            metric=metric,
            direction=direction,
            slope_per_day=float(slope),
            r_squared=float(r_val ** 2),
            days_analyzed=len(values),
        )

    def detect_anomalies(
        self, metric: str, days: int = 7, threshold_sigma: float = 1.5
    ) -> list[AnomalyResult]:
        """Flag recent values that deviate from the 30-day baseline."""
        baseline = self._memory.get_baseline(metric)
        if not baseline or baseline.get("avg_30d") is None:
            return []

        mean = baseline["avg_30d"]
        std = _baseline_scale(baseline)
        if std is None:
            return []

        from datetime import datetime, timedelta

        today = datetime.now().strftime("%Y-%m-%d")
        start = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        summaries = self._memory.get_daily_summaries_range(start, today)
        summaries = self._filter_summaries(summaries, metric)

        anomalies = []
        for s in summaries:
            val = s.get(metric)
            if val is None:
                continue
            z = (float(val) - mean) / std
            if abs(z) >= threshold_sigma:
                anomalies.append(AnomalyResult(
                    metric=metric,
                    date=s["date"],
                    value=float(val),
                    baseline_mean=mean,
                    baseline_std=std,
                    z_score=z,
                    direction="above" if z > 0 else "below",
                ))

        return anomalies

    def compute_correlation_matrix(
        self, metrics: list[str], days: int = 90
    ) -> dict[str, Any]:
        """Pearson correlation between multiple metrics."""
        from datetime import datetime, timedelta

        today = datetime.now().strftime("%Y-%m-%d")
        start = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        summaries = self._memory.get_daily_summaries_range(start, today)
        # Exclude incomplete days if any metric in the set is cumulative
        if any(m in _CUMULATIVE_METRICS for m in metrics):
            summaries = [s for s in summaries if s.get("is_complete", True)]

        data: dict[str, list[float | None]] = {m: [] for m in metrics}
        for s in summaries:
            for m in metrics:
                data[m].append(s.get(m))

        df = pd.DataFrame(data).dropna()
        if len(df) < 3:
            return {"error": "Not enough data points", "n": len(df)}

        # Off-diagonal pairs, each with a two-sided p-value. With k metrics there
        # are k(k-1)/2 pairs tested at once, so a bare r over-reports — we attach
        # a Benjamini-Hochberg FDR-corrected 'significant' flag across the set.
        pairs = []
        raw_p: list[float | None] = []
        for i, m1 in enumerate(metrics):
            for j, m2 in enumerate(metrics):
                if i < j:
                    r, p, n = pearson_r_p(df[m1].to_numpy(), df[m2].to_numpy())
                    if r is None:
                        continue
                    raw_p.append(p)
                    pairs.append({
                        "metric_a": m1,
                        "metric_b": m2,
                        "correlation": round(float(r), 3),
                        "p_value": round(p, 4) if p is not None else None,
                        "n": n,
                        "strength": (
                            "strong" if abs(r) > 0.7
                            else "moderate" if abs(r) > 0.4
                            else "weak"
                        ),
                    })
        for pair, sig in zip(pairs, benjamini_hochberg(raw_p)):
            pair["significant"] = sig

        return {
            "n_days": len(df),
            "pairs": pairs,
            "note": (
                "p_value is the two-sided Pearson p; 'significant' is "
                "Benjamini-Hochberg FDR-corrected (q=0.05) across all pairs. "
                "Correlation is not causation — treat non-significant pairs as noise."
            ),
        }

    def run_full_anomaly_scan(self) -> list[AnomalyResult]:
        """Run anomaly detection on all baselined metrics."""
        baselines = self._memory.get_baselines()
        all_anomalies = []
        for metric in baselines:
            anomalies = self.detect_anomalies(metric, days=3, threshold_sigma=1.5)
            all_anomalies.extend(anomalies)
        return all_anomalies

    # ------------------------------------------------------------------
    # Multi-signal pattern detection
    # ------------------------------------------------------------------
    def detect_illness_signature(self, days: int = 5) -> dict[str, Any]:
        """Look for the RHR↑ + HRV↓ + respiration↑ pattern that precedes illness.

        Returns a verdict + per-day signal scores for the last `days` complete days.
        Based on Quer et al., 2021 (Nature Medicine).
        """
        from datetime import datetime, timedelta

        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        start = (datetime.now() - timedelta(days=days + 1)).strftime("%Y-%m-%d")

        rhr_b = self._memory.get_baseline("restingHeartRate")
        hrv_b = self._memory.get_baseline("avgOvernightHrv")
        resp_b = self._memory.get_baseline("averageRespirationValue")

        if not (rhr_b and hrv_b and resp_b):
            return {
                "verdict": "insufficient_baseline",
                "message": "Need at least 30 days of baselines for RHR, HRV, and respiration."
            }

        rhr_mean, rhr_std = rhr_b.get("avg_30d"), _baseline_scale(rhr_b)
        hrv_mean, hrv_std = hrv_b.get("avg_30d"), _baseline_scale(hrv_b)
        resp_mean, resp_std = resp_b.get("avg_30d"), _baseline_scale(resp_b)

        if not all([rhr_mean, hrv_mean, resp_mean, rhr_std, hrv_std, resp_std]):
            return {"verdict": "insufficient_baseline", "message": "Baseline statistics incomplete."}

        summaries = self._memory.get_daily_summaries_range(start, yesterday)
        summaries = [s for s in summaries if s.get("is_complete", True)]

        per_day = []
        flagged_days = 0

        for s in summaries[-days:]:
            rhr = s.get("restingHeartRate")
            hrv = s.get("avgOvernightHrv")
            resp = s.get("averageRespirationValue")
            if rhr is None or hrv is None or resp is None:
                continue

            rhr_z = (float(rhr) - rhr_mean) / rhr_std
            hrv_z = (float(hrv) - hrv_mean) / hrv_std
            resp_z = (float(resp) - resp_mean) / resp_std

            # Illness signature: RHR up, HRV down, respiration up
            triggered = (rhr_z > 0.8 and hrv_z < -0.8 and resp_z > 0.8)
            if triggered:
                flagged_days += 1

            per_day.append({
                "date": s["date"],
                "rhr": float(rhr),
                "rhr_z": round(rhr_z, 2),
                "hrv": float(hrv),
                "hrv_z": round(hrv_z, 2),
                "respiration": float(resp),
                "resp_z": round(resp_z, 2),
                "illness_signature": triggered,
            })

        # Verdict: 2+ consecutive flagged days = strong signal
        verdict = "clear"
        if flagged_days >= 2:
            verdict = "illness_likely"
        elif flagged_days == 1:
            verdict = "watch"

        return {
            "verdict": verdict,
            "flagged_days": flagged_days,
            "days_analyzed": len(per_day),
            "per_day": per_day,
            "research_citation": "Quer et al., 2021, Nature Medicine",
        }

    def detect_social_jet_lag(self, days: int = 21) -> dict[str, Any] | None:
        """Weekday vs weekend sleep-MIDPOINT shift (Wittmann 2006 definition).

        Social jet lag is the shift in the *centre* of the sleep window between
        work and free days — NOT a change in duration. Someone who sleeps 7h on
        both a 02:00→09:00 weekend and a 23:00→06:00 weekday has large social jet
        lag and zero duration variance, so the old duration-based proxy measured
        the wrong construct. We reconstruct the midpoint from each night's wake
        time (``sleep_summary.time``) minus half the sleep duration. The
        dashboard's ``LifestyleService.social_jet_lag`` computes this same way.
        """
        import sqlite3
        from datetime import datetime, timedelta

        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        start = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")

        try:
            db_path = self._memory.db_path
        except AttributeError:
            return None
        rows: list[tuple] = []
        try:
            conn = sqlite3.connect(db_path, timeout=10)
            try:
                rows = conn.execute(
                    "SELECT date, time, sleep_time_seconds FROM sleep_summary "
                    "WHERE date >= ? AND date <= ? ORDER BY date",
                    (start, yesterday),
                ).fetchall()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            logger.debug("social jet lag sleep query failed: %s", exc)
            return None

        weekday_mids: list[float] = []
        weekend_mids: list[float] = []
        for date_str, wake_time, sleep_secs in rows:
            if not wake_time or not sleep_secs:
                continue
            try:
                wake = datetime.fromisoformat(str(wake_time).replace("Z", "").split(".")[0])
                bed = wake - timedelta(seconds=int(sleep_secs))
                mid = bed + (wake - bed) / 2
                # Hour-of-day on a wrap-safe scale where 02:00 reads as 26.
                h = mid.hour + mid.minute / 60
                if h < 12:
                    h += 24
                dow = datetime.strptime(date_str, "%Y-%m-%d").weekday()
            except (ValueError, TypeError):
                continue
            (weekend_mids if dow >= 5 else weekday_mids).append(h)

        if len(weekday_mids) < 3 or len(weekend_mids) < 2:
            return None

        weekday_mid = float(np.mean(weekday_mids))
        weekend_mid = float(np.mean(weekend_mids))
        diff_hours = abs(weekend_mid - weekday_mid)

        return {
            "weekday_midpoint_h": round(weekday_mid, 2),
            "weekend_midpoint_h": round(weekend_mid, 2),
            "diff_hours": round(diff_hours, 2),
            "n_weekdays": len(weekday_mids),
            "n_weekends": len(weekend_mids),
            "social_jet_lag": diff_hours > 1.0,
            "interpretation": (
                "Sleep midpoint shifts >1h between weekdays and weekends — "
                "social jet lag associated with metabolic and mood impact"
                if diff_hours > 1.0
                else "Sleep timing is consistent across the week"
            ),
        }
