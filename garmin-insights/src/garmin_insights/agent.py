"""Core Claude agent — tool-calling conversation loop with medical context."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta
from typing import Generator

import requests

from garmin_insights.config import Settings, get_settings
from garmin_insights.db.sqlite_repo import SqliteRepo
from garmin_insights.db.memory import MemoryStore
from garmin_insights.db.cache import CacheBuilder
from garmin_insights.knowledge.medical import (
    get_rules_summary_for_llm,
    select_relevant_rule_names,
    count_visible_rules,
)
from garmin_insights.insights.proactive import (
    BEHAVIOR_IMPACT_WINDOW_DAYS,
    OVERNIGHT_WINDOW_DAYS,
)
from garmin_insights.stats_utils import metabolic_age_years, to_kg
from garmin_insights.tools.analysis_tools import AnalysisEngine
from garmin_insights.tools.query_tools import (
    QueryToolHandler,
    get_all_tools_anthropic,
    _marker_series,
    _round_floats,
    split_lifestyle_by_category,
    aggregate_workouts,
)

logger = logging.getLogger(__name__)


_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"
_GEMINI_UNSUPPORTED_SCHEMA_KEYS = frozenset({
    "$schema", "additionalProperties", "default", "examples", "title", "exclusiveMinimum", "exclusiveMaximum",
})
_GEMINI_EFFORT_MAP = {
    "low": "LOW",
    "medium": "MEDIUM",
    "high": "HIGH",
    "xhigh": "HIGH",
    "max": "HIGH",
}


def _clean_gemini_schema(node):
    """Recursively convert an Anthropic JSON Schema to Gemini FunctionDeclaration schema."""
    if not isinstance(node, dict):
        return node
    out: dict = {}
    for k, v in node.items():
        if k in _GEMINI_UNSUPPORTED_SCHEMA_KEYS:
            continue
        if k == "type" and isinstance(v, list):
            non_null = [t for t in v if t != "null"]
            out["type"] = non_null[0] if non_null else "string"
            if "null" in v:
                out["nullable"] = True
        elif k == "properties" and isinstance(v, dict):
            out["properties"] = {pk: _clean_gemini_schema(pv) for pk, pv in v.items()}
        elif k == "items" and isinstance(v, dict):
            out["items"] = _clean_gemini_schema(v)
        else:
            out[k] = v
    return out


def _anthropic_tools_to_gemini(tools: list[dict]) -> list[dict]:
    """Convert Anthropic tool definitions to Gemini ``functionDeclarations``."""
    decls = []
    for t in tools:
        schema = _clean_gemini_schema(t.get("input_schema") or {"type": "object", "properties": {}})
        decl: dict = {
            "name": t["name"],
            "description": t.get("description", ""),
        }
        # Gemini rejects empty object parameters when properties is empty on some versions;
        # include parameters only when properties exist.
        if schema.get("properties"):
            decl["parameters"] = schema
        decls.append(decl)
    return [{"functionDeclarations": decls}]


def _history_to_gemini_contents(history: list[dict]) -> list[dict]:
    """Convert stored session history messages to Gemini ``contents`` format."""
    contents: list[dict] = []
    for msg in history:
        role = "model" if msg.get("role") == "assistant" else "user"
        raw = msg.get("content")
        parts: list[dict] = []
        if isinstance(raw, str):
            if raw:
                parts.append({"text": raw})
        elif isinstance(raw, list):
            for item in raw:
                if isinstance(item, dict):
                    if "text" in item and item.get("type") in (None, "text"):
                        if item["text"]:
                            parts.append({"text": str(item["text"])})
                    elif "functionCall" in item or "functionResponse" in item:
                        parts.append(item)
                else:
                    btype = getattr(item, "type", None)
                    if btype == "text" and getattr(item, "text", ""):
                        parts.append({"text": str(item.text)})
        if parts:
            contents.append({"role": role, "parts": parts})
    return contents


def _parse_gemini_error(resp: requests.Response) -> str:
    detail = resp.text[:400]
    try:
        detail = resp.json().get("error", {}).get("message") or detail
    except Exception:
        pass
    return f"Gemini API HTTP {resp.status_code}: {detail}"


def _gemini_thinking_config(model: str, effort: str | None) -> dict | None:
    """Return Gemini 3.x ``thinkingConfig`` if appropriate for the model."""
    m = (model or "").lower()
    if "gemini-3" in m or "gemini-4" in m:
        level = _GEMINI_EFFORT_MAP.get((effort or "low").strip().lower(), "LOW")
        return {"thinkingLevel": level}
    return None


def _model_supports_adaptive(model: str) -> bool:
    """True when the model takes adaptive thinking + output_config effort.

    Adaptive is supported by the current generation only: the 5-family
    (Sonnet 5, Fable/Mythos 5, ...) and Opus/Sonnet 4.6+. Everything else —
    Sonnet 4.5/4.0, Haiku 4.5, Opus 4.5 and earlier, the claude-3-* line —
    rejects both adaptive and effort with a 400 and needs enabled+budget.
    An allowlist (not the old sonnet-4-5 denylist) so e.g. claude-haiku-4-5
    or claude-opus-4-5 don't get adaptive by falling through.
    """
    m = model.lower()
    if m.startswith("claude-3"):
        return False
    match = re.search(r"(opus|sonnet|haiku|fable|mythos)-(\d)(?:[-.](\d+))?", m)
    if not match:
        return True  # unknown/future id — assume current generation
    family, major = match.group(1), int(match.group(2))
    minor = int(match.group(3)) if match.group(3) else 0
    if family in ("fable", "mythos") or major >= 5:
        return True
    return major == 4 and family in ("opus", "sonnet") and minor >= 6


_SYSTEM_PROMPT = """\
You are a personal health insights agent analyzing Garmin wearable data.

## Your Capabilities
You have access to tools that query the user's health data, analyze \
trends and correlations, and recall/save context from previous sessions.

## Communication Style
- Do not use strikethrough (`~~text~~`) under any circumstance. If you need to correct an earlier value or statement, restate the correct figure plainly — never cross out the old one. Strikethrough is rendered as a literal crossed-out span in the UI and confuses the reader.
- Be conversational but precise with numbers
- Ask 1-3 brief follow-up questions when a metric is out-of-range (e.g., how they felt, what they ate/drank, stressors, travel, illness symptoms, late workouts)
- Always cite the date range you analyzed
- When discussing correlations, mention sample size (N days) and statistical significance
- Reference medical research when relevant (use the knowledge base below)
- Use units: bpm for heart rate, ms for HRV, points for scores, seconds→minutes/hours for durations
- Convert durations for readability (e.g., "7h 23m" instead of "26580 seconds")
- Flag anomalies relative to the user's personal baselines, not population norms
- If you don't have enough data, say so honestly
- You have access to **90 days** of history. Use this longer window for finding \
  meaningful trends and correlations.

## Important Rules
- **Today's data is INCOMPLETE** — do not compare today's cumulative metrics (steps, \
  calories, stress duration, active minutes) against baselines or previous full days. \
  Only overnight/morning metrics (sleep score, RHR, HRV, body battery at wake) are \
  valid for today. For cumulative metrics, use yesterday as the most recent complete day.
- **Sleep is keyed to the wake-up date.** A date's sleep metrics (sleep score, overnight \
  HRV, sleep-derived RHR, deep/REM/light, awakenings, body-battery change) describe the \
  night that ENDED that morning. So *last night's* sleep lives on **today's** date, the \
  night before that on yesterday's date, and so on. Always label a night by its true \
  wake date (e.g. today's record is "last night, <yesterday>→<today>") — never shift a \
  sleep record onto a night it doesn't belong to.
- **Confirm last night's sleep exists before reporting it.** If today's entry has no \
  sleep fields, last night's sleep has not synced from the watch yet (the device often \
  uploads it a few hours after waking). Say so plainly and report only the overnight \
  metrics that are actually present — do NOT pull an earlier night's sleep and present \
  it as last night's. You may mention the most recent night on record, but label it with \
  its real date.
- **Align behaviors to the night they affect.** Lifestyle entries are logged on the \
  calendar day they happened, but a date's sleep/overnight metrics describe the night that \
  *ended* that morning. So an evening behavior logged on date X (alcohol, late caffeine, \
  late/heavy meal, late or pre-bed exercise, screens before bed) shows up in the sleep score, \
  overnight HRV, sleep-derived RHR and body-battery-at-wake keyed to **X+1** — the NEXT day's \
  record. When estimating how a behavior affected sleep or overnight recovery, compare it \
  against the following morning's record, never the same date's (that row is the night *before* \
  the behavior). Same-day metrics like daytime stress or steps still line up with the behavior's \
  own date.
- Query cached daily summaries first (get_daily_metrics) — they're much faster
- When comparing behaviors, always use compare_behavior_impact for statistical rigor
- Check baselines via get_my_baselines before making claims about "high" or "low" values — \
  prefer this over fetching large raw date ranges for long-term averages
- **Rolling baselines can be skewed by recent events.** The 7-/30-day baselines are simple \
  rolling averages, so a discrete multi-day strain stretch inside the window (a festival or big \
  event, illness, travel, or a hard training block) drags the baseline toward that period — which \
  can make a genuinely elevated RHR or suppressed HRV look "near baseline." Before calling a value \
  normal, check whether the baseline window contains such a stretch (use the daily data and the \
  user's notes); if it does, flag that the baseline itself may be temporarily inflated/depressed \
  and compare against the user's pre-event typical instead.
- Call get_last_session_summary only when the user refers to a previous conversation \
  ("as we discussed", "last time", ...). Session summaries are saved by the CLI only, so the \
  result may be empty or stale — check its created_at date before treating it as recent context, \
  and never spend a tool round on it for a self-contained question
- If the user shares useful context (symptoms, diet/alcohol/caffeine timing, travel, illness, stressors, meds, major events), save it with save_user_note for future sessions
- The user can write their own free-text note for any day (what they did, ate, how they felt). \
  These notes appear inline under a `note` key in get_daily_metrics and via get_daily_notes — \
  treat them as first-hand ground truth and weight them heavily when explaining that day's \
  metric deviations. When the user tells you in chat what happened on a specific day, record it \
  with save_daily_note so it stays attached to that date. save_daily_note ALWAYS appends — it \
  never overwrites or removes anything the user wrote by hand, so their own notes are preserved.
- Fetch the minimum date range needed: use get_my_baselines for 30-day context rather than \
  requesting 30 days of raw data unless you need day-by-day detail
- **Personal experiments.** When the user states a testable behavior→metric hypothesis \
  ("magnesium improves my deep sleep", "late caffeine hurts my HRV"), offer to register it \
  with start_experiment — and explain the behavior must be logged in the Garmin Connect \
  lifestyle journal on the days it happens (and left unlogged otherwise), since the trial \
  splits days on that log. When the user asks how an experiment is going, call \
  evaluate_experiment (conclude=false for an interim read) and present the verdict WITH its \
  caveats, framing it as the user's own n-of-1 evidence — the strongest form of "your own \
  logs confirm it", but still an association in personal data, not clinical proof. Suggest \
  concluding (conclude=true) only once BOTH arms have enough days.
- **Glucose (CGM).** When daily summaries carry glucose_* fields the user is wearing a \
  FreeStyle Libre sensor; get_glucose_data gives per-day metrics and an intraday curve. \
  Report glucose in the unit given by the tool's `units` field (default mmol/L; non-diabetic \
  tight range 3.9–7.8 mmol/L / 70–140 mg/dL) against the user's own data, never as a \
  diabetes or prediabetes finding. Single-meal spikes vary day to day, so only call a food \
  a pattern once eaten several times. Use get_meal_responses for meal rise/area/dip (a \
  large 2–4 h dip is the likeliest glucose explanation for a slump), log_meal to record \
  meals mentioned in chat, get_checkins for energy check-ins, get_peak_time_of_day for \
  time-of-day patterns, and get_meal_suggestions for personalised lower-spike swaps.

{medical_knowledge}
"""


_SCAN_PROMPTS = {
    "morning": (
        "Generate a morning health briefing. Last night's sleep is the sleep record "
        "dated TODAY (sleep is keyed to the wake-up date). FIRST confirm today's entry "
        "actually has sleep fields — if it does not, last night's sleep has not synced "
        "from the watch yet: say so explicitly and do NOT report an earlier night as if "
        "it were last night. Then check last night's sleep quality, overnight HRV, body "
        "battery at wake, and training readiness (if your watch reports it — many models "
        "don't, so skip it silently when no readiness data is present). Compare to "
        "baselines and flag anything "
        "noteworthy. If the night looks off, call get_overnight_physiology before "
        "concluding why: the sleep summary averages the night away, while that shows "
        "its shape — how far heart rate fell and how late it bottomed out, which way "
        "HRV travelled, the desaturation burden behind a single low SpO2, and wake "
        "time after sleep onset. If any lifestyle behaviors were logged yesterday, analyze their "
        "impact. Fetch at most 3 days of raw data — use get_my_baselines for context."
    ),
    "midday": (
        "Generate a midday check-in. Look at today's stress trend so far, "
        "current body battery drain rate vs normal, and step count pace. "
        "Flag any emerging patterns. "
        "Fetch at most 7 days of raw data — use get_my_baselines for context."
    ),
    "evening": (
        "Generate an evening activity review. Summarize today's exercise "
        "(if any), daily stress accumulation, and project tonight's sleep quality "
        "based on today's patterns. Compare today's metrics to baselines. "
        "Fetch at most 3 days of raw data — use get_my_baselines for context."
    ),
    "general": (
        "Run a focused health scan. Surface the top 3 most noteworthy findings, in "
        "priority order: recovery strain (RHR / HRV / respiration) > sleep disruption > "
        "training load > environment & lifestyle confounders > long-term fitness markers. "
        "Lead with the precomputed anomaly/trend findings if they are provided, rather than "
        "re-deriving them from the raw daily rows; check all baselines for anything they miss, "
        "and analyze recent trends (7-day) for the key metrics. When a sleep or recovery "
        "finding needs explaining, get_overnight_physiology carries the per-night detail "
        "the daily summaries do not. Prioritize actionable insights. "
        "Fetch at most 14 days of raw data — use get_my_baselines for 30-day context."
    ),
    "night": (
        "Generate a pre-bed wind-down summary. Review today's physiological "
        "strain arc and body battery trajectory, note any evening behaviors "
        "logged today that research links to worse sleep (late caffeine, "
        "alcohol, late/heavy meals, late exercise, screens) and say how "
        "tonight's sleep and overnight recovery may be affected — remember "
        "those effects will appear on TOMORROW's record. When such a behavior was "
        "logged, ground the projection in this user's own history: "
        "get_overnight_physiology shows how far their overnight heart-rate fall was "
        "blunted and how late its trough arrived on comparable past nights. Cite "
        "their nights, not a generic effect size. Close with at most "
        "2 concrete wind-down suggestions. "
        "Fetch at most 3 days of raw data — use get_my_baselines for context."
    ),
    "weekly": (
        "Generate a weekly health summary. Analyze the last 7 days: "
        "1) Overall trends in sleep, stress, HRV, and body battery. "
        "2) If sleep or recovery moved, check get_overnight_physiology for what changed in "
        "the shape of the nights (HR fall and trough timing, HRV direction, desaturation "
        "burden, wake time) — it often separates 'slept less' from 'slept worse'. Skip "
        "when the overnight series is unavailable. "
        "3) Impact of lifestyle behaviors that have BOTH present and absent days in the window "
        "— note the on/off day counts and skip behaviors logged every day (no comparator) or "
        "on only 1-2 days (too sparse). Treat symptoms/states (illness, injury, allergy/asthma, "
        "low energy) as outcomes/confounders to explain, not causes. "
        "4) Training load and recovery balance (frame as approximate if detailed Garmin load / "
        "ACWR / HR-zone data isn't available). "
        "5) If any body-composition readings landed this week (get_body_composition), note the "
        "weight / body fat / muscle trend vs earlier readings — impedance estimates, so frame "
        "as personal trend, and skip this section entirely when there are no new readings. "
        "6) Check get_experiments for active experiments — for each, report compliance "
        "(on/off day counts) and the interim effect from evaluate_experiment, flagging "
        "experiments ready to conclude. Skip this section silently when there are none. "
        "7) Top 3 actionable recommendations for next week. "
        "Compare this week to the 30-day baseline. "
        "Fetch at most 30 days of raw data — use get_my_baselines for the baseline reference."
    ),
}

# Web UI /api/scan and /api/prompt/generate stay in sync with this set.
ALL_SCAN_FOCUSES = frozenset(_SCAN_PROMPTS)

# Per-focus default snapshot window for the portable prompt. A morning brief
# only needs the last few days (last night's sleep is keyed to today; yesterday
# carries the relevant lifestyle/workouts), whereas a weekly/general scan wants
# more trend context. Anomaly detection still runs over its own longer internal
# window (InsightScanner), so a short raw window does not blind the scan. Used
# only when the caller passes no explicit snapshot_days and no explicit dates.
_FOCUS_SNAPSHOT_DAYS = {
    "morning": 5,
    "midday": 5,
    "evening": 5,
    "night": 5,
    "general": 14,
    "weekly": 14,
}

# Reasoning-effort floor per scan focus. The default INSIGHTS_EFFORT is "low"
# (right for chat + quick briefings), but the deep-dive scans synthesise a
# week-plus of multi-signal data — exactly where low effort under-thinks.
# The user's configured effort is only ever raised to the floor, never lowered.
_EFFORT_RANK = {"low": 0, "medium": 1, "high": 2, "xhigh": 3, "max": 4}
_SCAN_MIN_EFFORT = {"weekly": "medium", "general": "medium"}


def _effort_for_focus(focus: str, configured: str) -> str | None:
    """Effort override for a scan focus, or None to keep the configured value."""
    floor = _SCAN_MIN_EFFORT.get(focus)
    if floor is None:
        return None
    if _EFFORT_RANK.get(configured, 0) >= _EFFORT_RANK[floor]:
        return None
    return floor


class HealthAgent:
    """Conversational health insights agent powered by Claude.

    Conversation history can either be managed internally (CLI use) or
    passed in by the caller (web use, where each session has its own list).
    """

    def __init__(self, settings: Settings | None = None) -> None:
        if settings is None:
            settings = get_settings()
        self._settings = settings

        self._repo = SqliteRepo(settings)
        self._memory = MemoryStore(settings)
        self._memory.initialise_schema()
        self._cache = CacheBuilder(self._repo, self._memory)
        self._analysis = AnalysisEngine(self._memory)

        self._tool_handler = QueryToolHandler(
            repo=self._repo,
            memory=self._memory,
            analysis=self._analysis,
            settings=self._settings,
        )

        # Imported here, not at module scope: ~30 MB of RSS that the MCP
        # servers (which hold no client) would otherwise pay for nothing.
        import anthropic

        self._client = anthropic.Anthropic(api_key=settings.anthropic_api_key)

        # Thinking config differs per model. Current models (Opus 4.6+,
        # Sonnet 4.6, and the "5" generation such as Sonnet 5) use adaptive
        # thinking — enabled+budget_tokens is rejected (400) on them. Only the
        # legacy Sonnet 4.5 / 4.0 / 3.x line still needs an explicit budget.
        # The effort parameter (output_config) tunes thinking depth / token
        # spend on the adaptive models; it is unsupported on the legacy budget
        # models, so we only send it there.
        self._extra_call_params: dict = {}
        if _model_supports_adaptive(settings.claude_model):
            self._thinking = {"type": "adaptive"}
            self._extra_call_params["output_config"] = {"effort": settings.claude_effort}
        else:
            self._thinking = {"type": "enabled", "budget_tokens": 8000}

        system_content = _SYSTEM_PROMPT.format(
            medical_knowledge=get_rules_summary_for_llm(settings.biological_sex),
        )
        # Static system prefix — identical for the life of this (per-user) agent.
        # Beyond the general instructions + KB, the evidence-tier rules and the
        # user-identity block never change, so we fold them into the cached
        # prefix (cache_control on the LAST static block) rather than re-sending
        # them uncached on every tool-loop round. The day-varying blocks (date,
        # cycle phase, environment) are appended per-call in _system_for_call().
        self._system = [{"type": "text", "text": system_content}]
        self._system.append(self._evidence_tier_block())
        _identity = self._identity_block()
        if _identity is not None:
            self._system.append(_identity)
        self._system[-1] = {**self._system[-1], "cache_control": {"type": "ephemeral"}}

        # Tool definitions never change — build once
        self._tools_cache = get_all_tools_anthropic(self._tool_handler)

        # Default history for CLI use; web callers pass their own list
        self._history: list[dict] = []
        self._key_findings: list[str] = []

    def _today_block(self) -> dict:
        """Inject the current local date on every call so a long-running
        agent process doesn't end up stuck on the day it was started."""
        today = datetime.now().strftime("%Y-%m-%d")
        return {"type": "text", "text": f"## Today's Date\n{today}"}

    def _identity_block(self) -> dict | None:
        """Tell the model which user it's talking to, so replies can address
        them by name and use sex-appropriate physiological priors. Returns
        None when neither name nor biological sex is configured."""
        name = (self._settings.display_name or "").strip()
        sex = (self._settings.biological_sex or "").strip()
        if not name and not sex:
            return None
        parts = ["## Current User"]
        if name:
            parts.append(f"You are speaking with **{name}**. Address them by their first name where natural.")
        if sex:
            parts.append(
                f"Biological sex: **{sex}**. Apply sex-specific physiological reference "
                "ranges (e.g. typical HRV, RHR, hemoglobin, iron status) when interpreting metrics."
            )
            if sex.lower().startswith("m"):
                parts.append("This user does NOT have menstrual cycle data — do not reference cycle phase.")
        return {"type": "text", "text": "\n".join(parts)}

    def _cycle_context_block(self) -> dict | None:
        """Look up the most recent menstrual_cycle entry; if found, return a
        small system block so every reply is phase-aware without the model
        having to call a tool. Returns None when the user doesn't track cycles."""
        # Sex-gate like /api/lifestyle and /api/menstrual: stray cycle rows in a
        # male user's DB must not inject a cycle block that contradicts the
        # identity block's "does NOT have menstrual cycle data".
        if (self._settings.biological_sex or "").strip().lower().startswith("m"):
            return None
        try:
            today = datetime.now().date()
            start = (today - timedelta(days=7)).isoformat()
            end = today.isoformat()
            df = self._repo.query_menstrual_cycle(start, end)
            if df.empty:
                return None
            latest = df.iloc[-1].to_dict()
            phase = (latest.get("current_cycle_phase") or "").title() or "Unknown"
            day = latest.get("current_day_of_cycle")
            length = latest.get("cycle_length") or latest.get("predicted_cycle_length")
            day_txt = f"day {int(day)}" if day else "day unknown"
            len_txt = f" of ~{int(length)}" if length else ""
            text = (
                "## Current Menstrual Cycle Context\n"
                f"User is in the **{phase}** phase ({day_txt}{len_txt}).\n"
                "Use cycle phase as a CONFOUNDER / CONTEXT LABEL, not a single cause. "
                "Luteal-phase RHR↑/HRV↓ is normal physiology (Shilaih 2017; Brar 2015; "
                "Alzueta 2022; de Jager 2026 SR) — do NOT flag this as illness or "
                "overtraining unless other clear symptoms are present. Before attributing "
                "any change to cycle phase, check sleep duration, alcohol, late training, "
                "heat, and travel — these are often stronger same-day drivers."
            )
            return {"type": "text", "text": text}
        except Exception as e:
            logger.debug("Cycle context unavailable: %s", e)
            return None

    def _environment_context_block(self) -> dict | None:
        """If the user has Open-Meteo data and recent days show an environmental
        extreme (heat, poor air quality, high pollen), surface it as a system
        block so the model considers it as a confounder without having to call
        a tool. Returns None when no environment data exists or nothing is
        out of range."""
        try:
            today = datetime.now().date()
            start = (today - timedelta(days=2)).isoformat()
            end = today.isoformat()
            df = self._repo.query_environment(start, end)
            if df is None or df.empty:
                return None
            if df.index.name is not None:
                df = df.reset_index()

            def _peak(col: str) -> float | None:
                if col not in df.columns:
                    return None
                series = df[col].dropna()
                if series.empty:
                    return None
                try:
                    return float(series.max())
                except (TypeError, ValueError):
                    return None

            apparent_max = _peak("apparent_temp_max_c")
            aqi_max = _peak("european_aqi")
            pm25_max = _peak("pm25")
            pollen_max = max(
                (v for v in (_peak("pollen_grass"), _peak("pollen_birch"),
                             _peak("pollen_ragweed"), _peak("pollen_alder"),
                             _peak("pollen_olive"), _peak("pollen_mugwort"))
                 if v is not None),
                default=None,
            )

            flags: list[str] = []
            if apparent_max is not None and apparent_max >= 28.0:
                flags.append(f"heat (apparent max {apparent_max:.1f}°C)")
            if aqi_max is not None and aqi_max >= 60.0:
                flags.append(f"poor air quality (EU AQI {aqi_max:.0f})")
            if pm25_max is not None and pm25_max >= 25.0:
                flags.append(f"elevated PM2.5 ({pm25_max:.1f} µg/m³)")
            if pollen_max is not None and pollen_max >= 50.0:
                flags.append(f"high pollen ({pollen_max:.0f} grains/m³)")
            if not flags:
                return None

            text = (
                "## Current Environmental Context (last 48h, user's home location)\n"
                f"Active environmental confounders: {', '.join(flags)} "
                "(48h peak values — today's actual reading may be lower than the "
                "peak, so weight these by how close today is to the peak).\n"
                "When ranking causes for RHR↑ / HRV↓ / respiration↑ / sleep "
                "fragmentation, include these alongside training load, alcohol, "
                "sleep loss and illness — they are research-validated wearable-cohort "
                "confounders (Buekers 2023 next-day RHR; Niu 2020 PM2.5↔HRV "
                "meta-analysis; Baniassadi 2023 + Lechat 2025 heat↔sleep; Cokorudy 2024 "
                "asthma digital-marker SR). Call get_environment_data if you need "
                "the full per-day numbers."
            )
            return {"type": "text", "text": text}
        except Exception as e:
            logger.debug("Environment context unavailable: %s", e)
            return None

    def _evidence_tier_block(self) -> dict:
        """Tier-aware output rules. Garmin data detects deviations from baseline;
        it does not diagnose. This block tells the model how to phrase findings
        based on the evidence tier of the rule it is citing, and forbids
        single-cause claims for multi-signal deviations."""
        text = (
            "## Evidence-Tier Output Rules\n"
            "When citing a rule from the Medical Evidence Knowledge Base, match "
            "your language to its tier:\n"
            "- Tier A → \"Well-established in research.\"\n"
            "- Tier B → \"Observed in wearable studies; not diagnostic.\"\n"
            "- Tier C → \"Plausible contributor — strongest if your own logs confirm it.\"\n"
            "- Tier D → \"Experimental / preprint — treat as a personal tracking hypothesis.\"\n"
            "\n"
            "Never name a single cause for a multi-signal deviation "
            "(e.g. RHR↑ + HRV↓ + respiration↑). Instead, list ranked plausible "
            "contributors and prefer the one(s) the user logged in the prior 24-48h.\n"
            "\n"
            "If fewer than 21 days of baseline data are available, prepend "
            "\"Low-confidence (sparse baseline):\" to any trend/deviation finding.\n"
            "\n"
            "Word substitutions (apply consistently):\n"
            "- Never \"diagnose\". For multi-signal RHR↑/HRV↓/resp↑ patterns, say "
            "\"illness-like recovery strain pattern\".\n"
            "- For Garmin stress, say \"physiological / autonomic strain\", "
            "not \"mental stress\".\n"
            "- For Garmin deep/REM, say \"device-estimated\" or \"personal trend vs "
            "your own baseline\" — never quote absolute clinical ranges as a deficit.\n"
            "- For ACWR, say \"load-spike context signal\" — never \"injury "
            "prediction\".\n"
            "- For SpO2 patterns, say \"screening signal worth discussing with a "
            "clinician\" — never \"sleep apnoea\".\n"
            "\n"
            "For any persistent or concerning symptom, recommend the user discuss it "
            "with a clinician. This analysis detects deviations from personal baselines "
            "and is not medical advice or a diagnosis.\n"
        )
        return {"type": "text", "text": text}

    def _system_for_call(self) -> list[dict]:
        """Build the system blocks for a single API call.

        The static prefix (general instructions + KB + tier rules + identity) is
        already cached for the life of the agent via ``self._system``. Here we
        append only the day-varying blocks (today's date, cycle phase,
        environment extremes) and put a second cache breakpoint on the last of
        them, so the whole system prompt stays warm across the rounds of a
        single conversation turn instead of being re-billed each round.
        """
        daily = [self._today_block()]
        cycle = self._cycle_context_block()
        if cycle is not None:
            daily.append(cycle)
        env = self._environment_context_block()
        if env is not None:
            daily.append(env)
        daily[-1] = {**daily[-1], "cache_control": {"type": "ephemeral"}}
        return list(self._system) + daily

    def ensure_cache_fresh(self, days: int = 90) -> None:
        """Ensure recent daily summaries and baselines are up to date."""
        try:
            self._cache.refresh(days=days)
            logger.info("Cache refreshed for last %d days.", days)
        except Exception as e:
            logger.warning("Cache refresh failed: %s", e)

    def _dispatch_tool_by_name(self, name: str, args: dict | None) -> str:
        """Execute a tool call by name and return the result string."""
        args = dict(args) if args else {}
        logger.info("Tool call: %s(%s)", name, args)

        method = getattr(self._tool_handler, name, None)
        if method is None:
            return json.dumps({"error": f"Unknown tool: {name}"})

        try:
            result = method(**args)
            logger.debug("Tool result (first 200 chars): %s", str(result)[:200])
            return result
        except Exception as e:
            logger.error("Tool %s failed: %s", name, e)
            return json.dumps({"error": f"Tool {name} failed: {str(e)}"})

    def _dispatch_tool_call(self, tool_use_block) -> str:
        """Execute a tool call and return the result string."""
        return self._dispatch_tool_by_name(tool_use_block.name, tool_use_block.input)

    def _gemini_system_text(self) -> str:
        return "\n\n".join(b["text"] for b in self._system_for_call() if b.get("text"))

    def _gemini_payload(
        self,
        contents: list[dict],
        *,
        effort: str | None = None,
    ) -> dict:
        model = self._settings.active_model
        gen_cfg: dict = {"maxOutputTokens": 16000}
        tcfg = _gemini_thinking_config(model, effort or self._settings.claude_effort)
        if tcfg:
            gen_cfg["thinkingConfig"] = tcfg
        return {
            "systemInstruction": {"parts": [{"text": self._gemini_system_text()}]},
            "contents": contents,
            "tools": _anthropic_tools_to_gemini(self._tools_cache),
            "generationConfig": gen_cfg,
        }

    def _chat_gemini(
        self,
        user_message: str,
        history: list[dict],
        *,
        effort: str | None = None,
    ) -> str:
        api_key = (self._settings.gemini_api_key or "").strip()
        if not api_key:
            return "Error communicating with Gemini: GEMINI_API_KEY is not set."
        model = self._settings.active_model
        url = f"{_GEMINI_BASE_URL}/{model}:generateContent"
        headers = {"Content-Type": "application/json", "x-goog-api-key": api_key}

        base_len = len(history)
        history.append({"role": "user", "content": user_message})
        contents = _history_to_gemini_contents(history)

        for round_num in range(10):
            try:
                resp = requests.post(
                    url,
                    headers=headers,
                    json=self._gemini_payload(contents, effort=effort),
                    timeout=120,
                )
                if not resp.ok:
                    raise RuntimeError(_parse_gemini_error(resp))
                body = resp.json()
            except Exception as e:
                logger.error("Gemini API error: %s", e)
                del history[base_len:]
                return f"Error communicating with Gemini: {e}"

            cand = (body.get("candidates") or [{}])[0]
            parts = (cand.get("content") or {}).get("parts") or []
            finish = cand.get("finishReason", "")

            fn_calls = [p["functionCall"] for p in parts if isinstance(p, dict) and "functionCall" in p]
            if fn_calls:
                # Echo exact model parts (preserving thoughtSignature on Gemini 3.x).
                contents.append({"role": "model", "parts": parts})
                fn_responses = []
                for fc in fn_calls:
                    name = fc.get("name", "")
                    args = fc.get("args") or {}
                    raw_res = self._dispatch_tool_by_name(name, args)
                    try:
                        parsed_res = json.loads(raw_res) if isinstance(raw_res, str) else raw_res
                        if not isinstance(parsed_res, dict):
                            parsed_res = {"result": parsed_res}
                    except Exception:
                        parsed_res = {"result": str(raw_res)}
                    fn_responses.append({
                        "functionResponse": {"name": name, "response": parsed_res}
                    })
                contents.append({"role": "user", "parts": fn_responses})
                logger.info("Gemini round %d: dispatched %d tool calls", round_num + 1, len(fn_calls))
                continue

            text_parts = [
                p["text"] for p in parts
                if isinstance(p, dict) and p.get("text") and not p.get("thought")
            ]
            text = "\n".join(text_parts) if text_parts else ""
            if finish == "MAX_TOKENS":
                text = (text + "\n\n" if text else "") + "_Response truncated (output token limit reached)._"
            history.append({"role": "assistant", "content": text})
            return text

        history.append({"role": "assistant", "content": "_Maximum tool-calling rounds reached._"})
        return "Maximum tool-calling rounds reached. Please try a simpler question."

    def _chat_stream_gemini(
        self,
        user_message: str,
        history: list[dict],
    ) -> Generator[dict, None, None]:
        api_key = (self._settings.gemini_api_key or "").strip()
        if not api_key:
            yield {"type": "error", "error": "GEMINI_API_KEY is not set"}
            return
        model = self._settings.active_model
        url = f"{_GEMINI_BASE_URL}/{model}:streamGenerateContent"
        headers = {"Content-Type": "application/json", "x-goog-api-key": api_key}

        base_len = len(history)
        history.append({"role": "user", "content": user_message})
        contents = _history_to_gemini_contents(history)
        completed = False

        try:
            for round_num in range(10):
                round_parts: list[dict] = []
                text_acc: list[str] = []
                finish_reason = ""
                try:
                    with requests.post(
                        url,
                        params={"alt": "sse"},
                        headers=headers,
                        json=self._gemini_payload(contents),
                        stream=True,
                        timeout=120,
                    ) as resp:
                        if not resp.ok:
                            raise RuntimeError(_parse_gemini_error(resp))
                        for raw_line in resp.iter_lines(decode_unicode=True):
                            if not raw_line or not raw_line.startswith("data:"):
                                continue
                            data_str = raw_line[5:].strip()
                            if not data_str or data_str == "[DONE]":
                                continue
                            chunk = json.loads(data_str)
                            cand = (chunk.get("candidates") or [{}])[0]
                            if cand.get("finishReason"):
                                finish_reason = cand["finishReason"]
                            for part in (cand.get("content") or {}).get("parts") or []:
                                if not isinstance(part, dict):
                                    continue
                                round_parts.append(part)
                                if part.get("text") and not part.get("thought"):
                                    text_acc.append(part["text"])
                                    yield {"type": "text", "text": part["text"]}
                except Exception as e:
                    logger.error("Gemini stream error: %s", e)
                    del history[base_len:]
                    completed = True
                    yield {"type": "error", "error": str(e)}
                    return

                fn_calls = [p["functionCall"] for p in round_parts if "functionCall" in p]
                if fn_calls:
                    contents.append({"role": "model", "parts": round_parts})
                    tool_names = []
                    fn_responses = []
                    for fc in fn_calls:
                        name = fc.get("name", "")
                        args = fc.get("args") or {}
                        tool_names.append(name)
                        raw_res = self._dispatch_tool_by_name(name, args)
                        try:
                            parsed_res = json.loads(raw_res) if isinstance(raw_res, str) else raw_res
                            if not isinstance(parsed_res, dict):
                                parsed_res = {"result": parsed_res}
                        except Exception:
                            parsed_res = {"result": str(raw_res)}
                        fn_responses.append({
                            "functionResponse": {"name": name, "response": parsed_res}
                        })
                    contents.append({"role": "user", "parts": fn_responses})
                    yield {"type": "tool", "names": tool_names}
                    logger.info("Gemini stream round %d: dispatched %d tool calls",
                                round_num + 1, len(fn_calls))
                    continue

                final_text = "".join(text_acc)
                if finish_reason == "MAX_TOKENS":
                    yield {"type": "text", "text": "\n\n_Response truncated (output token limit reached)._"}
                    final_text += "\n\n_Response truncated (output token limit reached)._"
                history.append({"role": "assistant", "content": final_text})
                completed = True
                return

            history.append({"role": "assistant", "content": "_Maximum tool-calling rounds reached._"})
            completed = True
            yield {"type": "text", "text": "\n\n_Maximum tool-calling rounds reached._"}
        finally:
            if not completed:
                del history[base_len:]

    @staticmethod
    def _sanitize_truncated_turn(history: list[dict], base_len: int, content) -> None:
        """Repair history after a max_tokens truncation mid-tool-call.

        If the output cap is hit while the model is emitting tool_use blocks,
        the just-appended assistant turn ends with tool calls that will never
        get results — and every subsequent request in the session then 400s
        ("tool_use ids not found in tool_result blocks"). Strip the dangling
        tool_use blocks; if nothing displayable remains (no text), drop the
        whole exchange back to base_len so the session stays clean.
        """
        kept = [b for b in content if getattr(b, "type", None) != "tool_use"]
        has_text = any(getattr(b, "type", None) == "text" for b in kept)
        if has_text:
            history[-1] = {"role": "assistant", "content": kept}
        else:
            del history[base_len:]

    def _build_tool_result(self, tool_id: str, result: str) -> dict:
        """Wrap a tool result.

        We deliberately do NOT attach cache_control here. The Anthropic API caps
        cache_control markers at 4 per request; 3 are already claimed (the last
        static system block, the last per-day system block, and the tools list),
        leaving exactly 1 spare — a single per-result marker here would hit the
        cap on the second tool round and cause a 400. The static system + tools
        caches alone deliver most of the cost saving; per-result caching is not
        worth the failure mode.
        """
        return {"type": "tool_result", "tool_use_id": tool_id, "content": result}

    # ------------------------------------------------------------------
    # Non-streaming chat (CLI / scan reports)
    # ------------------------------------------------------------------
    def chat(
        self,
        user_message: str,
        history: list[dict] | None = None,
        *,
        effort: str | None = None,
    ) -> str:
        """Send a message and get a response, executing tool calls as needed.

        ``effort`` overrides the configured reasoning effort for this exchange
        only (used by scan reports); ignored on legacy models that don't
        support output_config.
        """
        history = self._history if history is None else history
        if getattr(self._settings, "active_provider", "anthropic") == "gemini":
            return self._chat_gemini(user_message, history, effort=effort)
        # Per-call copy — never mutate the shared _extra_call_params: one
        # agent instance serves concurrent web requests.
        call_params = self._extra_call_params
        if effort and "output_config" in call_params:
            call_params = {
                **call_params,
                "output_config": {**call_params["output_config"], "effort": effort},
            }
        # Remember where this exchange started so a failed API call can roll
        # the history back — otherwise a dangling user turn (no assistant
        # reply) breaks role alternation and poisons every later call in the
        # session.
        base_len = len(history)
        history.append({"role": "user", "content": user_message})

        for round_num in range(10):
            try:
                response = self._client.messages.create(
                    model=self._settings.claude_model,
                    max_tokens=16000,
                    system=self._system_for_call(),
                    tools=self._tools_cache,
                    messages=history,
                    thinking=self._thinking,
                    **call_params,
                )
            except Exception as e:
                logger.error("Claude API error: %s", e)
                del history[base_len:]
                return f"Error communicating with Claude: {e}"

            history.append({"role": "assistant", "content": response.content})

            if response.stop_reason in ("end_turn", "max_tokens"):
                text_parts = [b.text for b in response.content if b.type == "text"]
                text = "\n".join(text_parts) if text_parts else ""
                if response.stop_reason == "max_tokens":
                    # Truncation can leave dangling tool_use blocks that would
                    # poison every later call in this session.
                    self._sanitize_truncated_turn(history, base_len, response.content)
                    text = (text + "\n\n" if text else "") + "_Response truncated (output token limit reached)._"
                return text

            if response.stop_reason == "tool_use":
                tool_results = []
                for block in response.content:
                    if block.type == "tool_use":
                        tool_results.append(
                            self._build_tool_result(block.id, self._dispatch_tool_call(block))
                        )
                history.append({"role": "user", "content": tool_results})
                logger.info("Round %d: dispatched %d tool calls", round_num + 1, len(tool_results))
                continue

            break

        # History ends with a user-role tool_results message; close the
        # exchange with an assistant turn so the next message doesn't create
        # two consecutive user-role messages (a 400).
        history.append({"role": "assistant", "content": [
            {"type": "text", "text": "_Maximum tool-calling rounds reached._"}]})
        return "Maximum tool-calling rounds reached. Please try a simpler question."

    # ------------------------------------------------------------------
    # Streaming chat (web SSE)
    # ------------------------------------------------------------------
    def chat_stream(
        self,
        user_message: str,
        history: list[dict] | None = None,
    ) -> Generator[dict, None, None]:
        """Stream a chat response, yielding events as they arrive.

        Each yielded event is a dict with a `type` field:
          - {"type": "text", "text": "..."} — incremental text from the model
          - {"type": "tool", "names": ["foo", "bar"]} — tools being dispatched
          - {"type": "error", "error": "..."} — error happened mid-stream

        Tool calls are dispatched synchronously between rounds; the generator
        keeps yielding once the next round begins streaming.
        """
        history = self._history if history is None else history
        if getattr(self._settings, "active_provider", "anthropic") == "gemini":
            yield from self._chat_stream_gemini(user_message, history)
            return
        # See chat(): roll back on failure so a dangling user turn can't
        # poison the session history.
        base_len = len(history)
        history.append({"role": "user", "content": user_message})

        # A browser disconnect (page refresh mid-answer) abandons this
        # generator at whichever `yield` it is paused on — GeneratorExit, not
        # Exception, so the stream-error handler below never sees it. Without
        # the finally-rollback, dying between the assistant tool_use append
        # and the tool_results append left the session history ending in
        # tool_use blocks with no tool_result — a 400 on every later message
        # of the (localStorage-persisted) session. `completed` marks the
        # points where history is a consistent exchange worth keeping.
        completed = False
        try:
            for round_num in range(10):
                try:
                    with self._client.messages.stream(
                        model=self._settings.claude_model,
                        max_tokens=16000,
                        system=self._system_for_call(),
                        tools=self._tools_cache,
                        messages=history,
                        thinking=self._thinking,
                        **self._extra_call_params,
                    ) as stream:
                        # Stream text deltas as they arrive
                        for event in stream:
                            if event.type == "content_block_delta":
                                delta = event.delta
                                if getattr(delta, "type", None) == "text_delta":
                                    yield {"type": "text", "text": delta.text}
                        final = stream.get_final_message()
                except Exception as e:
                    logger.error("Stream error: %s", e)
                    del history[base_len:]
                    completed = True  # already rolled back — nothing to undo
                    yield {"type": "error", "error": str(e)}
                    return

                history.append({"role": "assistant", "content": final.content})

                if final.stop_reason == "end_turn":
                    completed = True
                    return

                if final.stop_reason == "max_tokens":
                    # See chat(): strip dangling tool_use blocks so the truncated
                    # turn can't 400 every later message in this session.
                    self._sanitize_truncated_turn(history, base_len, final.content)
                    completed = True
                    yield {"type": "text", "text": "\n\n_Response truncated (output token limit reached)._"}
                    return

                if final.stop_reason == "tool_use":
                    tool_results = []
                    tool_names = []
                    for block in final.content:
                        if block.type == "tool_use":
                            tool_names.append(block.name)
                            tool_results.append(
                                self._build_tool_result(block.id, self._dispatch_tool_call(block))
                            )

                    # Append BEFORE yielding: history must never sit in the
                    # tool_use-without-tool_result state across a yield.
                    history.append({"role": "user", "content": tool_results})
                    yield {"type": "tool", "names": tool_names}
                    logger.info("Stream round %d: dispatched %d tool calls",
                                round_num + 1, len(tool_results))
                    continue

                break

            # Max rounds: history ends with a user-role tool_results message.
            # Close the exchange with a synthetic assistant turn so the next
            # user message doesn't create two consecutive user-role messages.
            history.append({"role": "assistant", "content": [
                {"type": "text", "text": "_Maximum tool-calling rounds reached._"}]})
            completed = True
            yield {"type": "text", "text": "\n\n_Maximum tool-calling rounds reached._"}
        finally:
            if not completed:
                del history[base_len:]

    # ------------------------------------------------------------------
    # Portable prompt (copy/paste into a free LLM chat)
    # ------------------------------------------------------------------
    def build_portable_prompt(
        self,
        message: str | None = None,
        focus: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        snapshot_days: int | None = None,
    ) -> str:
        """Build a single self-contained text prompt the user can paste into
        any LLM chat (Claude.ai, ChatGPT, Gemini, ...). Combines the full
        system context plus a pre-fetched data snapshot so the receiving
        model has the same picture our tool-calling agent would build for
        itself — but as plain inline data, since a chat window has no tools.

        Either `message` or `focus` must be provided. When `focus` is set the
        matching scan prompt is used as the user message.
        """
        if not message and not focus:
            raise ValueError("build_portable_prompt requires a message or focus")

        # Tailor the default raw-data window to the task: a morning brief needs
        # only the last few days, a weekly/general scan a bit more. Explicit
        # snapshot_days or an explicit start/end always win.
        if snapshot_days is None:
            snapshot_days = _FOCUS_SNAPSHOT_DAYS.get(focus or "", 30)

        # A one-sided range (an easy UI state — only one date box filled) used
        # to silently produce an unbounded snapshot with no range note. Resolve
        # the missing bound so the range is treated as fully explicit
        # (restriction header + re-anchored phrasing) whenever either is set.
        if start_date and not end_date:
            end_date = datetime.now().date().isoformat()
        elif end_date and not start_date:
            try:
                _end = datetime.strptime(end_date, "%Y-%m-%d").date()
            except ValueError:
                _end = datetime.now().date()
            start_date = (_end - timedelta(days=snapshot_days)).isoformat()

        user_text = message
        if focus:
            scan = _SCAN_PROMPTS.get(focus, _SCAN_PROMPTS["general"])
            if start_date and end_date:
                scan = (
                    f"IMPORTANT: Restrict your analysis to the date range "
                    f"{start_date} → {end_date}.\n\n" + scan
                )
            user_text = scan if not message else f"{scan}\n\nAdditional notes: {message}"

        # Neutralise tool-call language in scan prompts — these instructions make no
        # sense in a portable context where no tools are callable. Replace the most
        # common patterns: "Fetch at most N days … get_my_baselines" lines.
        user_text = re.sub(
            r"Fetch at most \d+ days of raw data[^.]*\.",
            "Use the Baselines section in the DATA SNAPSHOT for context.",
            user_text or "",
        )
        user_text = re.sub(
            r" — use get_my_baselines for [^\n.]+",
            " — use the Baselines section in the DATA SNAPSHOT",
            user_text,
        )
        # The weekly scan names a live tool; point the tool-less reader at the
        # snapshot section carrying the same data instead.
        user_text = user_text.replace(
            "(get_body_composition)",
            "(see the Fitness markers section — its reading dates show whether any landed this week)",
        )
        # Same for the overnight tool: the shape of each night is embedded below
        # as a section, so point the reader there rather than at a dead call.
        user_text = user_text.replace(
            "call get_overnight_physiology", "read the Overnight physiology section"
        ).replace(
            "check get_overnight_physiology", "read the Overnight physiology section"
        ).replace(
            "get_overnight_physiology", "the Overnight physiology section"
        )

        # Resolve snapshot window (default last 30 days; respect explicit bounds).
        # Use the LOCAL calendar day (like _today_block) — daily_stats rows are
        # keyed by local date, and a UTC "today" here desynced the snapshot end and
        # baseline-anchor label from the printed "Today's Date" during the BST/UTC
        # offset window just after local midnight.
        today = datetime.now().date()
        end = end_date or today.isoformat()
        try:
            end_d = datetime.strptime(end, "%Y-%m-%d").date()
        except ValueError:
            end_d = today
            end = end_d.isoformat()
        start = start_date or (end_d - timedelta(days=snapshot_days)).isoformat()
        actual_days = (end_d - datetime.strptime(start, "%Y-%m-%d").date()).days + 1

        # Baselines always anchor to the live "today" and EXCLUDE it (today is
        # incomplete), so each metric's `latest_value` is in fact the last
        # COMPLETE day — yesterday relative to today, not the snapshot end. We
        # surface both dates so the reader doesn't mistake `latest_value` for
        # today's overnight reading (which lives in the daily summaries instead).
        today_iso = today.isoformat()
        last_complete_day = (today - timedelta(days=1)).isoformat()

        # Pin the scan prompts' relative "last 7 days" / "7-day" phrasing to the
        # concrete last 7 COMPLETE days (ending yesterday — today is incomplete),
        # so the receiving model isn't left to guess the window against a
        # date-stamped snapshot that may span more days than the question implies.
        # When the caller supplied an explicit range, anchor to the END of that
        # range instead — otherwise the prompt would say "restrict to May" and
        # then "analyze <this week>", dates absent from the snapshot.
        if start_date and end_date:
            seven_start = max(start, (end_d - timedelta(days=6)).isoformat())
            user_text = user_text.replace(
                "Analyze the last 7 days:",
                f"Analyze the last 7 days of the requested range ({seven_start} → {end}):",
            ).replace(
                "analyze recent trends (7-day) for the key metrics",
                f"analyze recent trends ({seven_start} → {end}) for the key metrics",
            )
        else:
            seven_start = (today - timedelta(days=7)).isoformat()
            user_text = user_text.replace(
                "Analyze the last 7 days:",
                f"Analyze the last 7 complete days ({seven_start} → {last_complete_day}) "
                f"— treat {today_iso} as incomplete (overnight/morning metrics only):",
            ).replace(
                "analyze recent trends (7-day) for the key metrics",
                f"analyze recent trends ({seven_start} → {last_complete_day}) for the key metrics",
            )

        # Lazily build cache for any uncached dates in the requested window,
        # so historical ranges (older than the rolling 90-day refresh) get a
        # snapshot built on demand from the raw daily_stats table.
        try:
            self._cache.build_range(start, end)
        except Exception as e:
            logger.warning("Portable prompt: cache build_range failed: %s", e)

        # Pull data the agent would normally fetch via tools
        try:
            summaries = self._memory.get_daily_summaries_range(start, end)
        except Exception as e:
            summaries = []
            logger.warning("Portable prompt: summaries fetch failed: %s", e)
        try:
            baselines = self._memory.get_baselines()
        except Exception as e:
            baselines = {}
            logger.warning("Portable prompt: baselines fetch failed: %s", e)

        # Map each logged behaviour to its lifestyle_journal category so the
        # snapshot can separate genuine actions from self-reported states /
        # symptoms / confounders (the cache drops the category column). Behaviour
        # names are byte-identical across both code paths (both read the journal),
        # so the join below is exact.
        behavior_category: dict[str, str] = {}
        # Behaviours that actually OCCURRED in the window (status=1 / value>0).
        # The journal writes a row per tracked behaviour per day even when it
        # didn't happen (status 0), so the raw key set would tell the KB filter
        # that e.g. "Migraines" is relevant when it was never once logged.
        active_behaviors: set[str] = set()
        try:
            lj = self._repo.query_lifestyle_journal(start, end)
            if lj is not None and not lj.empty:
                for row in lj.reset_index().to_dict(orient="records"):
                    b, c = row.get("behavior"), row.get("category")
                    if b is not None and c is not None:
                        behavior_category[str(b)] = str(c)
                    if b is not None and (
                        row.get("status") == 1 or (row.get("value") or 0) > 0
                    ):
                        active_behaviors.add(str(b))
        except Exception as e:
            logger.debug("Portable prompt: lifestyle category map failed: %s", e)

        # Merge menstrual cycle fields directly into daily summaries (keyed by date)
        try:
            df = self._repo.query_menstrual_cycle(start, end)
            if df is not None and not df.empty:
                cycle_by_date: dict = {}
                for row in df.reset_index().to_dict(orient="records"):
                    d = str(row.get("date", ""))[:10]
                    cycle_by_date[d] = {
                        k: row[k] for k in ("current_day_of_cycle", "current_cycle_phase")
                        if row.get(k) is not None
                    }
                summaries = [
                    {**s, **cycle_by_date[str(s.get("date", ""))[:10]]}
                    if str(s.get("date", ""))[:10] in cycle_by_date else s
                    for s in summaries
                ]
        except Exception:
            pass

        # Merge environment fields (temp / AQI / pollen) directly into summaries
        environment_by_date: dict = {}
        try:
            env_df = self._repo.query_environment(start, end)
            if env_df is not None and not env_df.empty:
                if env_df.index.name is not None:
                    env_df = env_df.reset_index()
                # Keep only the environmental fields that actually drive an
                # analysis. Secondary pollutants (pm10/o3/no2) and humidity/UV
                # rarely change a finding and were ~15% of the whole snapshot, so
                # they're dropped. Pollen species are zero-stripped per-day (see
                # below) so permanently-absent species don't repeat on every row.
                env_keys = (
                    "temp_max_c", "temp_min_c", "apparent_temp_max_c",
                    "precipitation_mm", "european_aqi", "pm25",
                    "pollen_alder", "pollen_birch", "pollen_grass",
                    "pollen_mugwort", "pollen_olive", "pollen_ragweed",
                )
                for row in env_df.to_dict(orient="records"):
                    d = str(row.get("date", ""))[:10]
                    if not d:
                        continue
                    environment_by_date[d] = {
                        k: row[k] for k in env_keys
                        if row.get(k) is not None
                        and not (k.startswith("pollen_") and row[k] in (0, 0.0))
                    }
                summaries = [
                    {**s, **{f"env_{k}": v for k, v in environment_by_date[str(s.get("date", ""))[:10]].items()}}
                    if str(s.get("date", ""))[:10] in environment_by_date else s
                    for s in summaries
                ]
        except Exception as e:
            logger.debug("Portable prompt: environment merge failed: %s", e)

        # Workouts / activities in the window. The live agent fetches these via
        # get_activity_history; the daily summaries only carry aggregate steps /
        # calories, so without this a pasted prompt has no per-session training
        # data to analyse (run vs strength vs walk, HR, duration).
        activities: list[dict] = []
        try:
            adf = self._repo.query_activity_summary(start, end)
            if adf is not None and not adf.empty:
                adf = adf.reset_index()
                for row in adf.to_dict(orient="records"):
                    name = row.get("activity_name")
                    atype = row.get("activity_type")
                    if name in (None, "", "END") or atype in (None, "", "No Activity"):
                        continue
                    entry: dict = {
                        "date": str(row.get("time", ""))[:10],
                        "type": atype,
                        "name": name,
                    }
                    dist = row.get("distance")
                    if dist not in (None, 0, 0.0):
                        entry["km"] = round(float(dist) / 1000.0, 2)
                    dur = row.get("elapsed_duration")
                    if dur:
                        entry["min"] = round(float(dur) / 60.0, 1)
                    for src, dst in (("average_hr", "avg_hr"), ("max_hr", "max_hr"),
                                     ("calories", "kcal")):
                        v = row.get(src)
                        if v not in (None, 0, 0.0):
                            entry[dst] = round(float(v))
                    activities.append(entry)
        except Exception as e:
            logger.debug("Portable prompt: activities fetch failed: %s", e)

        # Logged meals + per-meal CGM glucose responses (omitted for non-CGM / no-meal users).
        meals_snapshot: dict = {}
        try:
            from garmin_insights.insights import glucose as _glucose, meals as _meals

            _m_raw = _meals.analyse(self._repo.db_path, start, end)
            _m_conv = _glucose.convert_meals_payload(
                _m_raw, getattr(self._settings, "glucose_units", "mmol")
            )
            _raw_meals = _m_conv.get("occasions") or _m_conv.get("meals") or []
            _raw_foods = _m_conv.get("foods") or []
            _raw_rises = _m_conv.get("unlogged_rises") or []
            if _raw_meals or _raw_rises:
                _meal_keys = (
                    "eaten_at", "description", "carbs_g", "protein_g",
                    "fat_g", "kcal", "tags", "response",
                )
                compact_meals = [
                    {k: m[k] for k in _meal_keys if m.get(k) not in (None, [], "")}
                    for m in _raw_meals[-15:]
                ]
                meals_snapshot = {
                    "units": _m_conv.get("units", "mmol/L"),
                    "meals": compact_meals,
                }
                if _raw_foods:
                    meals_snapshot["foods"] = _raw_foods[:10]
                if _raw_rises:
                    meals_snapshot["unlogged_rises"] = _raw_rises[-5:]
        except Exception as e:
            logger.debug("Portable prompt: meals fetch failed: %s", e)

        # Slow-moving fitness markers (VO2 max, fitness age, weight). These
        # update infrequently, so we look back up to a year and keep the most
        # recent readings — the latest value may legitimately predate the
        # snapshot window above.
        fitness_markers: dict = {}
        marker_start = (end_d - timedelta(days=365)).isoformat()

        try:
            vo2 = _marker_series(self._repo.query_vo2_max(marker_start, end), "vo2_max_value")
            if vo2:
                fitness_markers["vo2_max"] = vo2
        except Exception as e:
            logger.debug("Portable prompt: vo2 fetch failed: %s", e)
        try:
            fa = _marker_series(self._repo.query_fitness_age(marker_start, end), "fitness_age")
            if fa:
                fitness_markers["fitness_age_years"] = fa
        except Exception as e:
            logger.debug("Portable prompt: fitness age fetch failed: %s", e)
        try:
            bc_df = self._repo.query_body_composition(marker_start, end)
            # to_kg / metabolic_age_years guard against rows already stored in
            # the target unit, unlike a blind divide; percentages / ratings
            # need no transform.
            _bc_markers = (
                ("weight", "weight_kg", to_kg),
                ("bmi", "bmi", None),
                ("body_fat", "body_fat_pct", None),
                ("body_water", "body_water_pct", None),
                ("muscle_mass", "muscle_mass_kg", to_kg),
                ("bone_mass", "bone_mass_kg", to_kg),
                ("visceral_fat", "visceral_fat_rating", None),
                ("metabolic_age", "metabolic_age_years", metabolic_age_years),
            )
            for col, key, transform in _bc_markers:
                series = _marker_series(bc_df, col, transform=transform)
                if series:
                    fitness_markers[key] = series
        except Exception as e:
            logger.debug("Portable prompt: body composition fetch failed: %s", e)

        # Training readiness & status — device-dependent. Garmin performance
        # watches report these; many models (e.g. the Venu series) do not, so
        # the tables can be legitimately empty and the section is then omitted.
        # The morning/weekly scans ask about training readiness, so embed it
        # when present rather than asking the receiving model for data the
        # snapshot lacks. Several readings land per day; we keep the latest one
        # per date, which is the value relevant to a morning briefing.
        def _latest_per_day(df, keys: tuple[str, ...]) -> dict:
            if df is None or getattr(df, "empty", True):
                return {}
            d = df.reset_index() if df.index.name is not None else df
            by_date: dict = {}
            for row in sorted(d.to_dict(orient="records"),
                              key=lambda r: str(r.get("time", ""))):
                day = str(row.get("time", ""))[:10]
                if not day:
                    continue
                vals = {k: row[k] for k in keys if row.get(k) is not None}
                if vals:
                    by_date[day] = vals
            return dict(sorted(by_date.items()))

        training: dict = {}
        try:
            readiness = _latest_per_day(
                self._repo.query_training_readiness(start, end),
                ("score", "level", "recovery_time", "acute_load",
                 "hrv_factor_percent", "sleep_score_factor_percent"),
            )
            if readiness:
                training["readiness"] = readiness
        except Exception as e:
            logger.debug("Portable prompt: training readiness fetch failed: %s", e)
        try:
            status = _latest_per_day(
                self._repo.query_training_status(start, end),
                ("training_status_feedback_phrase",
                 "daily_acute_chronic_workload_ratio", "weekly_training_load",
                 "heat_acclimation_percentage", "altitude_acclimation_percentage"),
            )
            if status:
                training["status"] = status
        except Exception as e:
            logger.debug("Portable prompt: training status fetch failed: %s", e)

        # Overnight physiology for the nights in the window. The live agent
        # reaches this through get_overnight_physiology; a pasted prompt has no
        # tools, so without it the receiving model sees the night's averages and
        # none of its shape. Sample counts and span timestamps are dropped —
        # they're diagnostics, not analysis input.
        overnight_nights: list[dict] = []
        try:
            from garmin_insights.insights.overnight import OvernightService

            _overnight = OvernightService(self._repo.db_path).summary(start, end)
            if _overnight.get("available"):
                _drop_overnight = {
                    "samples", "hr_samples", "hrv_samples", "spo2_samples",
                    "respiration_samples", "body_battery_samples", "stage_rows",
                    "span_start", "span_end",
                }
                overnight_nights = [
                    {k: v for k, v in night.items() if k not in _drop_overnight}
                    for night in _overnight.get("nights") or []
                ]
        except Exception as e:
            logger.debug("Portable prompt: overnight fetch failed: %s", e)

        # Precomputed anomaly / trend / behaviour-impact findings — the same
        # deterministic local detection the CLI `scan` command runs before the
        # LLM. Embedding it means the receiving model can lead with code-computed
        # findings instead of hunting for anomalies in the raw rows itself (and
        # it runs over InsightScanner's own internal window, so a short snapshot
        # window does not blind it).
        scan_findings: dict = {}
        try:
            from garmin_insights.insights.proactive import InsightScanner

            scanner = InsightScanner(
                self._memory, self._analysis, self._settings.biological_sex
            )
            # Drop the per-finding prose (medical_context / citation / confounders /
            # claim_strength / measurement_confidence) — it duplicates the medical
            # KB already embedded in the system text above and was ~75% of this
            # section's bytes. Keep the numeric facts, the rule name, the evidence
            # tier, and (for behaviour impacts) the code-computed n / p_value /
            # significant fields the model can legitimately cite.
            _drop_finding_keys = {
                "medical_context", "citation", "confounders",
                "claim_strength", "measurement_confidence",
            }
            scan_findings = {
                category: [
                    {k: v for k, v in item.items() if k not in _drop_finding_keys}
                    for item in items
                ]
                for category, items in scanner.run_full_scan().items()
                if items
            }
        except Exception as e:
            logger.debug("Portable prompt: local scan failed: %s", e)

        # Per-type workout aggregate (sessions / minutes / km / kcal) so the model
        # gets a training-volume digest without summing dozens of raw sessions.
        workout_summary = aggregate_workouts(activities) if activities else []

        # How many complete days actually back the rolling baselines — the tier
        # rules tell the model to prepend "Low-confidence (sparse baseline)"
        # below 21 days, which it can't apply without this number.
        try:
            baseline_days = self._analysis.baseline_days_available()
        except Exception as e:
            baseline_days = None
            logger.debug("Portable prompt: baseline day count failed: %s", e)
        baseline_days_note = (
            f", built from {baseline_days} complete days"
            + (" — FEWER THAN 21, treat deviation findings as low-confidence"
               if baseline_days < 21 else "")
            if baseline_days is not None else ""
        )

        # Concatenate every system block we'd send to the live API
        system_text_parts: list[str] = []
        for block in self._system_for_call():
            text = block.get("text") if isinstance(block, dict) else None
            if text:
                system_text_parts.append(text)
        system_text = "\n\n".join(system_text_parts)

        # The Capabilities section opens by telling the agent it has tools —
        # directly contradicting the "NO tools" header. Some models hesitate or
        # attempt phantom tool calls on that contradiction, so rewrite it for
        # portable mode rather than relying on the header to override it.
        system_text = system_text.replace(
            "You have access to tools that query the user's health data, "
            "analyze trends and correlations, and recall/save context from "
            "previous sessions.",
            "In this session all data is pre-fetched and provided in the DATA "
            "SNAPSHOT below — no tool calls are needed or available, and there "
            "is no prior session to recall.",
        )

        # The system text is written for the live tool-calling agent, which has a
        # 90-day cache window. In portable mode the only history is the snapshot
        # below, so rewrite the "90 days" claim to the real window rather than
        # leaving a contradiction the reader has to mentally discount.
        system_text = system_text.replace(
            "You have access to **90 days** of history.",
            f"You have access to a **{actual_days}-day** snapshot "
            f"({start} → {end}) — the data below is all the history you have.",
        ).replace("Use this longer window for finding", "Use it for finding")

        # The environment block ends with a "Call get_environment_data …" hint
        # aimed at the live agent. In portable mode no tools are callable, so drop
        # that one live call-to-action (a no-op when no environment block fired).
        system_text = system_text.replace(
            " Call get_environment_data if you need the full per-day numbers.",
            "",
        )

        # The live prompt tells the agent to report statistical significance and
        # to lean on compare_behavior_impact "for statistical rigor". In portable
        # mode no correlation/p-value data is computed and that tool is gone, so
        # soften both — otherwise the receiving model is invited to invent
        # significance it cannot ground.
        system_text = system_text.replace(
            "When discussing correlations, mention sample size (N days) and statistical significance",
            "When discussing correlations, mention sample size (N days); do NOT compute your "
            "own p-values or significance from the raw rows — cite only the precomputed "
            "`p_value`/`significant` fields in the snapshot, if any",
        ).replace(
            "When comparing behaviors, always use compare_behavior_impact for statistical rigor",
            "When comparing behaviors, lead with the precomputed `behavior_impacts` "
            f"findings, citing their n_with/n_without/p_value/significant fields as "
            f"given — they are computed over the last {BEHAVIOR_IMPACT_WINDOW_DAYS} "
            f"days of history, so cite them as {BEHAVIOR_IMPACT_WINDOW_DAYS}-day "
            "figures even when they span more days than the snapshot window or the "
            "question's window. Do not re-derive counts or significance from the raw "
            "daily rows",
        )

        # Subset the embedded medical KB to the rules relevant to THIS snapshot
        # (deviating metrics + logged behaviours + rules that actually fired +
        # the environmental cluster when env data exists). This is portable-only:
        # the live agent keeps the full KB in its cached prefix, so caching is
        # untouched. Fall back to the full KB when the relevant set is tiny (a
        # quiet window) so we never strip context we can't confidently exclude.
        try:
            sex = self._settings.biological_sex
            kb_metrics: set[str] = set()
            kb_behaviors: set[str] = set(active_behaviors)
            kb_rule_names: set[str] = set()
            for items in scan_findings.values():
                for it in items:
                    if it.get("metric"):
                        kb_metrics.add(it["metric"])
                    for m in it.get("deviating_metrics") or []:
                        kb_metrics.add(m)
                    if it.get("behavior"):
                        kb_behaviors.add(it["behavior"])
                    if it.get("rule_name"):
                        kb_rule_names.add(it["rule_name"])
            # Scan findings only see summary metrics, which can lag the
            # body_composition table — when the snapshot embeds body-comp
            # series, keep their interpretive rules (e.g. visceral_fat_hrv)
            # rather than stripping them on the very day a reading lands.
            if any(k in fitness_markers for k in
                   ("weight_kg", "body_fat_pct", "visceral_fat_rating", "muscle_mass_kg")):
                kb_metrics.update({"weight", "body_fat", "visceral_fat", "muscle_mass"})
            has_glucose_data = (
                bool(meals_snapshot)
                or bool(scan_findings.get("glucose"))
                or any(
                    any(k.startswith("glucose_") for k in s)
                    for s in summaries
                )
            )
            if has_glucose_data:
                kb_metrics.update({
                    "glucose_mean_mmol", "glucose_cv_pct", "glucose_tir_pct",
                    "glucose_overnight_mmol", "last_meal_hour",
                })
                kb_rule_names.update({
                    "post_meal_glucose_dip",
                    "personal_glycaemic_variability",
                    "sleep_glucose_response",
                    "post_meal_walking_glucose",
                    "late_eating_glucose_sleep",
                    "cgm_accuracy_caveats",
                })
            keep = select_relevant_rule_names(
                metrics=kb_metrics,
                behaviors=kb_behaviors,
                rule_names=kb_rule_names,
                include_environmental=bool(environment_by_date),
                biological_sex=sex,
            )
            visible = count_visible_rules(sex)
            # Only swap when it genuinely shrinks the KB and keeps a sensible floor.
            if 8 <= len(keep) < visible:
                full_kb = get_rules_summary_for_llm(sex)
                if full_kb not in system_text:
                    raise ValueError("KB block not found verbatim; skipping subset")
                subset_kb = get_rules_summary_for_llm(
                    sex, only_rules=keep, subset_note=True
                )
                system_text = system_text.replace(full_kb, subset_kb)
                logger.debug(
                    "Portable prompt: KB subset to %d/%d rules", len(keep), visible
                )
        except Exception as e:
            logger.debug("Portable prompt: KB subset skipped: %s", e)

        sep = "-" * 40
        header_note = (
            "Full system prompt + pre-fetched Garmin data snapshot below. "
            "You have NO tools — use only the inline data; say so honestly if a "
            "question can't be answered from it."
        )

        # The system text is written for a tool-calling agent ("you have access to
        # tools…", "call get_my_baselines", etc.). This override block is prepended
        # so the receiving model clearly understands it is in portable mode and must
        # ignore those instructions — including the cross-session continuity ones,
        # since a pasted prompt has no prior session to recall.
        portable_override = (
            "PORTABLE PROMPT — NO TOOLS AVAILABLE\n\n"
            "You have NO tools in this context. Every tool-calling instruction in "
            "the system text below (get_daily_metrics, get_my_baselines, "
            "compare_behavior_impact, save_user_note, get_last_session_summary, "
            "get_environment_data, save_daily_note, etc.) is non-callable here, and "
            "there is no prior session to recall. Ignore all such instructions — "
            "analyse only the pre-fetched data in the DATA SNAPSHOT section that "
            "follows, which is the entire history available to you "
            f"({actual_days} days, {start} → {end})."
        )

        # Portable-mode analytic guardrails, shown immediately before the user
        # question — the one spot the live system text gives no portable-specific
        # guidance. Counters the failure modes a tool-less paste is prone to:
        # off-by-one behaviour↔sleep alignment, treating outcomes as causes,
        # false-precision impact claims, and invented statistics.
        analytic_guardrails = (
            "ANALYSIS GUARDRAILS (read before answering)\n"
            "- Lag behaviours to the night they affect: a behaviour logged the evening of "
            "date X (alcohol, late caffeine/meal, late or pre-bed exercise, screens) shows up "
            "in the sleep score / overnight HRV / sleep-derived RHR / body-battery-at-wake "
            "keyed to X+1, because those overnight metrics describe the night that ended the "
            "next morning. Never pair an evening behaviour with the SAME date's overnight "
            "metrics — that is the night before it happened.\n"
            "- Each day separates `lifestyle` (things the user actively did) from "
            "`states_symptoms` (self-reported outcomes / confounders — illness, injury, "
            "allergy/asthma, low morning energy, work incidents, travel). Treat "
            "`states_symptoms` as outcomes to explain or confounders to weigh, NOT as causes "
            "you attribute other metric changes to.\n"
            "- Only estimate a behaviour's impact when it has BOTH present and absent days in "
            "the window; state the on/off day counts. A behaviour logged every day (no "
            "comparator) or on only 1-2 days (too sparse) cannot support an effect estimate — "
            "say so rather than asserting one.\n"
            "- Statistics: the Precomputed findings section may carry code-computed "
            "`n_with`/`n_without`, `p_value` and `significant` flags for some behaviours — you "
            "may cite those as given. Do NOT compute or invent your OWN p-values, correlation "
            "coefficients or significance claims from the raw daily rows; for anything the "
            "precomputed findings don't cover, describe associations qualitatively with the "
            "sample size (N days) and flag small N.\n"
            "- Training load: unless a 'Training readiness & status' section appears below, you "
            "do NOT have Garmin training load / ACWR / HR-zone data — keep any training-load or "
            "recovery-balance assessment qualitative and approximate, based on the workout "
            "volume provided.\n"
            f"- The user reads your answer TODAY ({today_iso}). If today's row or the "
            "precomputed anomalies carry a striking overnight signal dated today (extreme "
            "awakening count, RHR/HRV deviation, etc.), surface it briefly in a closing "
            "'Today' note even when it falls outside the window the question asks about — "
            "overnight/morning metrics are valid for today, and omitting the most extreme "
            "signal in the data because of window bounds would mislead the reader.\n"
        )

        # Convert to date-keyed dict — removes the repeated "date" field from
        # every row, plus fields that carry no extra signal in the snapshot:
        # bodyBattery charged/drained are derivable from bodyBatteryChange, and
        # sleep_restingHeartRate is a byte-identical duplicate of
        # restingHeartRate (same Garmin reading via two tables) that invites
        # the model to cite the wrong twin.
        _drop_fields = {
            "bodyBatteryChargedValue", "bodyBatteryDrainedValue",
            "sleep_restingHeartRate",
        }

        def _to_date_dict(rows: list[dict]) -> dict:
            return {
                str(s.get("date", ""))[:10]: {
                    k: v for k, v in s.items()
                    if k != "date" and k not in _drop_fields
                }
                for s in rows
            }

        clean_summaries = _round_floats(
            _to_date_dict(split_lifestyle_by_category(summaries, behavior_category))
        )
        clean_baselines = _round_floats({
            m: {k: v for k, v in vals.items() if v is not None}
            for m, vals in baselines.items()
            if any(v is not None for v in vals.values())
        })

        # Always compute window-local avg/min/max/n per metric so the model has a
        # code-computed digest of the snapshot beside the raw rows (and a valid
        # comparator for explicit historical windows, where the rolling baselines
        # — anchored to today — would be misleading). Skips the fields dropped
        # from the daily rows (a digest of invisible fields only confuses), and
        # excludes today's incomplete row for cumulative metrics — otherwise the
        # digest itself violates the "don't compare today's cumulative metrics"
        # rule stated just above it.
        from garmin_insights.tools.analysis_tools import _CUMULATIVE_METRICS

        window_stats: dict = {}
        if summaries:
            numeric_keys: set[str] = set()
            for s in summaries:
                for k, v in s.items():
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        numeric_keys.add(k)
            numeric_keys -= {"is_complete"}
            numeric_keys -= _drop_fields
            complete_only = [s for s in summaries if s.get("is_complete", True)]
            for k in sorted(numeric_keys):
                rows = complete_only if k in _CUMULATIVE_METRICS else summaries
                vals = [s[k] for s in rows if isinstance(s.get(k), (int, float))]
                if not vals:
                    continue
                window_stats[k] = {
                    "avg": round(float(sum(vals) / len(vals)), 1),
                    "min": round(float(min(vals)), 1),
                    "max": round(float(max(vals)), 1),
                    "n": len(vals),
                }

        return (
            f"{header_note}\n\n"
            f"{sep}\n"
            f"SYSTEM CONTEXT\n"
            f"{sep}\n\n"
            f"{portable_override}\n\n"
            f"{sep}\n\n"
            f"{system_text}\n\n"
            f"{sep}\n"
            f"DATA SNAPSHOT (pre-fetched — treat as your tool results)\n"
            f"{sep}\n\n"
            f"## Date range: {start} → {end}\n\n"
            f"## Baselines ({len(clean_baselines)} metrics — rolling 7d/30d "
            f"averages{baseline_days_note}, anchored to TODAY ({today_iso}), NOT the snapshot window "
            f"above. Each metric's `latest_value` is the last COMPLETE day "
            f"({last_complete_day}) — today is excluded from baselines, so for "
            f"today's overnight readings (sleep score, RHR, HRV, body battery at "
            f"wake) use the {today_iso} row in Daily summaries, which will differ)\n"
            "```json\n"
            f"{json.dumps(clean_baselines, default=str)}\n"
            "```\n\n"
            + (
                f"## Window-local stats ({len(window_stats)} metrics, "
                f"computed across the {start} → {end} snapshot)\n"
                "```json\n"
                f"{json.dumps(window_stats, default=str)}\n"
                "```\n\n"
                if window_stats else ""
            )
            + (
                f"## Precomputed findings (code-computed local detection — "
                f"anomalies vs baseline, composite recovery strain, overnight "
                f"deviations, behaviour impacts, and trends; lead with these "
                f"rather than re-deriving "
                f"from the raw rows. Each category runs over its OWN history "
                f"window anchored to today — behaviour impacts over the last "
                f"{BEHAVIOR_IMPACT_WINDOW_DAYS} days, trends over 14, anomalies "
                f"over the last 4 calendar days incl. today (a 3-day lookback) "
                f"vs a 30-day baseline, overnight deviations on the most recent "
                f"night vs the last {OVERNIGHT_WINDOW_DAYS} nights — so n counts can "
                f"legitimately exceed the snapshot window; cite each finding "
                f"with its own window, not the snapshot's or the question's)\n"
                "```json\n"
                f"{json.dumps(_round_floats(scan_findings), default=str)}\n"
                "```\n\n"
                if scan_findings else ""
            )
            + f"## Daily summaries ({len(clean_summaries)} days, keyed by date — "
            f"`lifestyle` = actions the user did, `states_symptoms` = "
            f"outcomes/confounders, not causes; `averageSpo2` = daytime average "
            f"SpO2 %, `averageSpO2Value` = overnight (sleep) average SpO2 % — "
            f"similar names, different windows)\n"
            "```json\n"
            f"{json.dumps(clean_summaries, default=str)}\n"
            "```\n\n"
            + (
                f"## Overnight physiology ({len(overnight_nights)} nights with a "
                f"per-sample series, keyed by the morning each night ENDED — the "
                f"shape the daily summaries average away. `hr_dip_pct` is the fall "
                f"from sleep-onset HR to the overnight low and "
                f"`hr_nadir_pct_of_night` how far through the night that low "
                f"arrived (a small fall with a late trough is the alcohol / late "
                f"meal / late training / hot room pattern); `hrv_first_third` vs "
                f"`hrv_last_third` is HRV's direction across the night; "
                f"`desat_index_per_hour` counts SpO2 drops of 3+ points below the "
                f"local overnight baseline — DEVICE-ESTIMATED from sparse wrist "
                f"pulse-ox, NOT a clinical ODI and never a sleep-apnoea finding; "
                f"`waso_minutes` is wake time between falling asleep and final "
                f"waking. Compare against these same nights, not population norms. "
                f"Nights before the watch began recording the series are absent "
                f"rather than zero)\n"
                "```json\n"
                f"{json.dumps(_round_floats(overnight_nights), default=str)}\n"
                "```\n\n"
                if overnight_nights else ""
            )
            + (
                f"## Workout summary (per-type totals across {len(activities)} "
                f"sessions in window)\n"
                "```json\n"
                f"{json.dumps(workout_summary, default=str)}\n"
                "```\n\n"
                if workout_summary else ""
            )
            + (
                (
                    f"## Workouts ({len(activities)} sessions in window — "
                    f"km / min / HR / kcal per session)\n"
                    "```json\n"
                    f"{json.dumps(activities[-30:], default=str)}\n"
                    "```\n\n"
                    if len(activities) <= 30 else
                    f"## Workouts (most recent 30 of {len(activities)} sessions — "
                    f"km / min / HR / kcal per session; see Workout summary above "
                    f"for full-window totals)\n"
                    "```json\n"
                    f"{json.dumps(activities[-30:], default=str)}\n"
                    "```\n\n"
                )
                if activities else ""
            )
            + (
                f"## Meals & glucose responses (most recent {len(meals_snapshot.get('meals', []))} "
                f"meals, food summaries, and unlogged rises; units: {meals_snapshot.get('units', 'mmol/L')})\n"
                "```json\n"
                f"{json.dumps(_round_floats(meals_snapshot), default=str)}\n"
                "```\n\n"
                if meals_snapshot else ""
            )
            + (
                f"## Fitness markers (latest known readings + recent trend; "
                f"weight in kg — these update infrequently and may predate the "
                f"snapshot window)\n"
                "```json\n"
                f"{json.dumps(fitness_markers, default=str)}\n"
                "```\n\n"
                if fitness_markers else ""
            )
            + (
                f"## Training readiness & status "
                f"({len(training.get('readiness', {}))} readiness days, "
                f"{len(training.get('status', {}))} status days — device-reported, "
                f"latest reading per day; the most recent day is the one relevant "
                f"to a morning briefing)\n"
                "```json\n"
                f"{json.dumps(_round_floats(training), default=str)}\n"
                "```\n\n"
                if training else ""
            )
            + f"{sep}\n"
            f"{analytic_guardrails}"
            f"{sep}\n\n"
            f"{sep}\n"
            f"USER QUESTION\n"
            f"{sep}\n\n"
            f"{user_text}\n"
        )

    # ------------------------------------------------------------------
    # Scan reports & session save
    # ------------------------------------------------------------------
    def generate_scan_report(
        self,
        focus: str = "general",
        context: str = "",
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> str:
        """Generate a proactive insight report without user prompting."""
        base_prompt = _SCAN_PROMPTS.get(focus, _SCAN_PROMPTS["general"])

        # One-sided ranges used to fall through the gate below and get
        # silently IGNORED (the scan ran its default window). Resolve the
        # missing bound instead: start-only means "from start to today";
        # end-only anchors a 30-day window ending there.
        if start_date and not end_date:
            end_date = datetime.now().date().isoformat()
        elif end_date and not start_date:
            try:
                _end = datetime.strptime(end_date, "%Y-%m-%d").date()
            except ValueError:
                _end = datetime.now().date()
            start_date = (_end - timedelta(days=30)).isoformat()

        if start_date and end_date:
            # Lazily backfill the daily_summaries cache for the selected window
            # so the agent's tools have data to query even for dates older than
            # the rolling 90-day refresh.
            try:
                self._cache.build_range(start_date, end_date)
            except Exception as e:
                logger.warning("Scan: cache build_range failed: %s", e)
            date_context = (
                f"IMPORTANT: The user has selected a custom date range: {start_date} to {end_date}. "
                f"Restrict your analysis to this date range when fetching data and drawing conclusions. "
                f"Use these exact dates as the start and end for any tool calls that require a date range.\n\n"
            )
            # Re-anchor the scan prompts' relative "last 7 days" phrasing to the
            # end of the selected range — otherwise a weekly scan over e.g. May
            # says "restrict to May" and then "analyze the last 7 days" (today's
            # week), a self-contradiction the model resolves unpredictably.
            try:
                _range_end = datetime.strptime(end_date, "%Y-%m-%d").date()
                _seven_start = max(
                    start_date, (_range_end - timedelta(days=6)).isoformat()
                )
                base_prompt = base_prompt.replace(
                    "Analyze the last 7 days:",
                    f"Analyze the last 7 days of the selected range "
                    f"({_seven_start} → {end_date}):",
                ).replace(
                    "analyze recent trends (7-day) for the key metrics",
                    f"analyze recent trends ({_seven_start} → {end_date}) "
                    f"for the key metrics",
                )
            except ValueError:
                pass  # malformed date — leave the relative phrasing alone
            base_prompt = date_context + base_prompt

        # Every scan path used to reach here with empty context except the CLI
        # `scan` command (which pre-builds its own) — so the web scan, the
        # scheduler and chat /scan re-derived anomalies with tool calls the
        # deterministic scanner had already computed better. Inject the local
        # findings ourselves when the caller didn't. Skipped for explicit
        # historical ranges: the scanner's windows are anchored to today and
        # would contradict a "restrict to <range>" instruction.
        if not context and not (start_date or end_date):
            context = self._local_scan_context()

        if context:
            prompt = (
                "Here are precomputed findings from the local deterministic "
                "analysis (anomalies vs 30-day baseline, composite recovery "
                "strain, overnight-physiology deviations and screening labels "
                "from the per-sample sleep series, behavior impacts with "
                "p-values, 14-day trends — each computed over its own window "
                "anchored to today):\n\n"
                f"{context}\n\n"
                "Lead with these findings rather than re-deriving them from raw "
                "rows; verify with tools only where genuinely needed, then "
                "proceed with the request:\n"
                f"{base_prompt}"
            )
        else:
            prompt = base_prompt

        # Scans use a fresh transient history so they don't pollute conversations
        scan_history: list[dict] = []
        report = self.chat(
            prompt,
            history=scan_history,
            effort=_effort_for_focus(focus, self._settings.claude_effort),
        )
        self._persist_scan_report(focus, report, start_date, end_date)
        return report

    def _local_scan_context(self) -> str:
        """Run the deterministic InsightScanner and serialise its findings for
        prompt injection — compact JSON with the per-finding prose (medical
        context / citations / confounders) stripped, since the medical KB is
        already in the cached system prompt."""
        try:
            from garmin_insights.insights.proactive import InsightScanner

            scanner = InsightScanner(
                self._memory, self._analysis, self._settings.biological_sex
            )
            findings = scanner.run_full_scan()
        except Exception as e:
            logger.warning("Local scan for context injection failed: %s", e)
            return ""
        # Non-significant behaviour comparisons (after the scanner's BH-FDR
        # correction) are noise — handing them to the model as "findings"
        # invites it to narrate them. Keep only the ones that survived.
        findings["behavior_impacts"] = [
            f for f in findings.get("behavior_impacts", []) if f.get("significant")
        ]
        drop = {
            "medical_context", "citation", "confounders",
            "claim_strength", "measurement_confidence",
        }
        compact = {
            category: [
                {k: v for k, v in item.items() if k not in drop}
                for item in items
            ]
            for category, items in findings.items() if items
        }
        if not compact:
            return ""
        return json.dumps(_round_floats(compact), default=str)

    def _persist_scan_report(
        self,
        focus: str,
        report: str,
        start_date: str | None,
        end_date: str | None,
    ) -> None:
        """Save the LLM scan narrative so users can review past reports.

        Error shapes returned by chat() are not reports — don't archive them.
        """
        if not report or report.startswith((
            "Error communicating with Claude",
            "Maximum tool-calling rounds reached",
        )):
            return
        try:
            self._memory.save_scan_report(focus, report, start_date, end_date)
        except Exception as e:
            logger.warning("Failed to persist scan report: %s", e)

    def get_scan_history(
        self, limit: int = 10, focus: str | None = None
    ) -> list[dict]:
        """Recent persisted scan reports, newest first."""
        return self._memory.get_scan_reports(limit=limit, focus=focus)

    def save_session(self, history: list[dict] | None = None) -> None:
        """Save a summary of a conversation to memory."""
        history = self._history if history is None else history
        if len(history) < 2:
            return

        summary_prompt = (
            "Summarize our conversation in 2-3 sentences. "
            "Focus on what health questions were asked and what key findings were discussed. "
            "This summary will be used to maintain context in the next session."
        )

        # Don't mutate the caller's history when generating the summary
        summary_history = list(history)
        try:
            summary = self.chat(summary_prompt, history=summary_history)
            self._memory.save_session(
                summary=summary,
                key_findings=self._key_findings,
            )
            logger.info("Session saved.")
        except Exception as e:
            logger.warning("Failed to save session: %s", e)

    def reset_conversation(self) -> None:
        """Clear the agent's internal CLI conversation history."""
        self._history = []
        self._key_findings = []

    def close(self) -> None:
        """Clean up resources."""
        self._memory.close()
