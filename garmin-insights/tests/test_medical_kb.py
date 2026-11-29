"""Tests for the medical-KB relevance subsetting used by the portable prompt."""

from __future__ import annotations

from garmin_insights.knowledge.medical import (
    INSIGHT_RULES,
    count_visible_rules,
    get_rules_summary_for_llm,
    select_relevant_rule_names,
)

_ALWAYS = {"multi_cause_recovery_strain", "baseline_reliability_guard"}
_ENV = {
    "heat_recovery_confounder",
    "air_quality_recovery_confounder",
    "high_pollen_sleep_confounder",
    "allergy_next_day_rhr_systemic",
    "asthma_environmental_hr_marker",
}


def test_select_keeps_always_rules_even_with_no_signals():
    keep = select_relevant_rule_names(biological_sex="Male")
    assert keep == _ALWAYS


def test_select_matches_by_metric():
    keep = select_relevant_rule_names(metrics={"restingHeartRate"}, biological_sex="Male")
    # Every RHR-triggered rule visible to a male user should be present —
    # EXCEPT needs-log behaviour rules (requires_user_context + trigger_behavior),
    # which ride on their behaviour actually being logged, not on a bare metric
    # match (otherwise an RHR deviation pulls in e.g. the DOMS/allergy rules
    # with nothing in the journal to support them).
    rhr_rules = {
        r.name for r in INSIGHT_RULES
        if r.trigger_metric == "restingHeartRate" and r.sex_specific != "female"
        and not (r.requires_user_context and r.trigger_behavior)
    }
    assert rhr_rules
    assert rhr_rules <= keep
    assert _ALWAYS <= keep
    # and the needs-log RHR rules are excluded without their behaviour logged
    assert "doms_rhr_elevation" not in keep
    # ...but come back when the behaviour IS logged
    doms_rule = next(r for r in INSIGHT_RULES if r.name == "doms_rhr_elevation")
    keep_with_log = select_relevant_rule_names(
        metrics={"restingHeartRate"},
        behaviors={doms_rule.trigger_behavior},
        biological_sex="Male",
    )
    assert "doms_rhr_elevation" in keep_with_log


def test_select_matches_behavior_case_insensitive():
    keep = select_relevant_rule_names(behaviors={"aLcOhOl"}, biological_sex="Male")
    alcohol_rules = {
        r.name for r in INSIGHT_RULES
        if (r.trigger_behavior or "").lower() == "alcohol"
    }
    assert alcohol_rules
    assert alcohol_rules <= keep


def test_select_matches_explicit_rule_name():
    keep = select_relevant_rule_names(rule_names={"vo2_max_plateau"}, biological_sex="Male")
    assert "vo2_max_plateau" in keep


def test_environmental_cluster_gated_on_flag():
    without = select_relevant_rule_names(metrics={"totalSteps"}, biological_sex="Male")
    assert not (_ENV <= without)
    with_env = select_relevant_rule_names(
        metrics={"totalSteps"}, include_environmental=True, biological_sex="Male"
    )
    assert _ENV <= with_env


def test_sex_filter_excludes_cycle_rules_for_male():
    # A female-only behaviour cannot pull a cycle rule into a male user's set.
    keep = select_relevant_rule_names(behaviors={"Period Day"}, biological_sex="Male")
    female_rule_names = {r.name for r in INSIGHT_RULES if r.sex_specific == "female"}
    assert keep.isdisjoint(female_rule_names)


def test_count_visible_rules_respects_sex():
    male = count_visible_rules("Male")
    female = count_visible_rules("Female")
    assert female == len(INSIGHT_RULES)
    assert male < female  # cycle rules dropped for male


def test_subset_render_only_includes_kept_rules_and_note():
    keep = {"alcohol_rem_sleep", "rhr_elevated", "multi_cause_recovery_strain"}
    out = get_rules_summary_for_llm("Male", only_rules=keep, subset_note=True)
    assert "Filtered to the rules relevant" in out
    assert "**alcohol_rem_sleep**" in out
    assert "**rhr_elevated**" in out
    # a rule NOT in the keep set must be absent
    assert "**late_caffeine_sleep**" not in out
    # subset is materially smaller than the full KB
    assert len(out) < len(get_rules_summary_for_llm("Male"))


def test_full_render_is_unchanged_by_default():
    """Regression guard: the default render (what the live agent caches) must not
    gain the subset note and must include every visible rule."""
    full = get_rules_summary_for_llm("Male")
    assert "Filtered to the rules relevant" not in full
    assert full.count("\n- **") == count_visible_rules("Male")


_EXPECTED_GLUCOSE_RULES = {
    "post_meal_glucose_dip",
    "personal_glycaemic_variability",
    "sleep_glucose_response",
    "post_meal_walking_glucose",
    "late_eating_glucose_sleep",
    "cgm_accuracy_caveats",
}


def test_glucose_rules_present_with_valid_tiers_and_citations():
    by_name = {r.name: r for r in INSIGHT_RULES}
    for name in _EXPECTED_GLUCOSE_RULES:
        assert name in by_name, f"missing glucose rule {name}"
        rule = by_name[name]
        assert rule.category == "glucose"
        assert rule.evidence_tier in {"A", "B", "C"}
        assert rule.research_citation.strip()
        assert rule.research_summary.strip()


def test_personal_glycaemic_variability_strips_luteal_phase_for_male():
    rule = next(r for r in INSIGHT_RULES if r.name == "personal_glycaemic_variability")
    assert "luteal_phase" in rule.confounders

    male_block = get_rules_summary_for_llm("Male", only_rules={"personal_glycaemic_variability"})
    female_block = get_rules_summary_for_llm("Female", only_rules={"personal_glycaemic_variability"})
    assert "luteal_phase" not in male_block
    assert "luteal_phase" in female_block


def test_male_kb_prompt_size_stays_lean():
    full_male = get_rules_summary_for_llm("Male")
    assert len(full_male) < 20_000
