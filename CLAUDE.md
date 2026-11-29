# Garmin Stats AI — Claude Code Guide

## Project Overview

Two-module Python monorepo:

- **`garmin-grafana/`** — Data ingestion: fetches Garmin Connect metrics → SQLite
- **`garmin-insights/`** — AI analysis agent: FastAPI web server + CLI, powered by Claude (default `claude-sonnet-5`; set `CLAUDE_MODEL=claude-opus-4-8` for Opus)
- **`users/`** — Per-user `.env` files for multi-user mode (`*.env` git-ignored; `*.env.example` templates checked in)
- **`scripts/`** — Launchers for multi-user mode (`run-user.sh <username>`, `run-dan.sh`, `run-helen.sh`)

## Commands

### Setup
```bash
pip install -e garmin-grafana
pip install -e garmin-insights
pip install -e "garmin-insights[dev]"   # adds pytest for the test suite
```

### Tests
```bash
cd garmin-insights && python -m pytest   # stats_utils, DB maintenance, query-tool helpers, fitness markers
```

### Fetch Garmin data
```bash
python -m garmin_grafana.garmin_fetch
```

### Run the web interface (primary way to use the app)
```bash
garmin-insights web
# or
garmin-web
# Open http://localhost:8080 (single-user)
# In multi-user mode the consolidated dashboard runs at WEB_PORT of the
# user whose env has START_WEB=true — e.g. http://localhost:8081
```

### Multi-user mode (one web server, N fetchers)
```bash
# Each user has users/<name>.env with their own SQLITE_DB_PATH, TOKEN_DIR.
# Exactly ONE user's env sets START_WEB=true and supplies the WEB_PORT for
# the shared dashboard. All other users set START_WEB=false — their fetcher
# still runs every 5 min, but they share the single web server via the
# user-picker dropdown in the header.
bash scripts/run-dan.sh    # dan.env: START_WEB=false → fetcher only
bash scripts/run-helen.sh  # helen.env: START_WEB=true, WEB_PORT=8081 → fetcher + web

# Generic launcher (used by the per-user wrappers):
bash scripts/run-user.sh <username>

# Cron — @reboot starts both users, */10 minutes self-heals if anything died.
# run-user.sh is idempotent: checks /proc/<pid>/environ for SQLITE_DB_PATH and
# skips relaunching what's already alive. Safe to invoke as often as you like.
# @reboot      sleep 20 && bash /home/dan/garmin-data/scripts/run-dan.sh
# @reboot      sleep 25 && bash /home/dan/garmin-data/scripts/run-helen.sh
# */10 * * * * bash /home/dan/garmin-data/scripts/run-dan.sh
# */10 * * * * bash /home/dan/garmin-data/scripts/run-helen.sh
```

### MCP server (per-user, for Cursor / Claude Desktop / Antigravity)
```bash
pip install -e "garmin-insights[mcp]"
garmin-insights-mcp --user dan            # stdio
# Always-on on the Pi: garmin-insights-mcp@dan (:8765) / @helen (:8766)
sudo systemctl restart garmin-insights-mcp@dan garmin-insights-mcp@helen   # after any Python change
```
Full guide: `docs/mcp.md`.

### CLI tools
```bash
garmin-insights chat          # interactive terminal chat
garmin-insights scan          # one-off AI health scan
garmin-insights scan --weekly # weekly summary
garmin-insights status        # check DB + API connectivity (incl. quick integrity check)
garmin-insights maintain      # PRAGMA integrity_check + rotated online backup
garmin-insights maintain --check-only   # integrity check only, no backup
```

Run `maintain` from cron nightly given the Pi's power-instability corruption risk, e.g.:
```bash
# 0 4 * * * cd /home/dan/garmin-data && .venv/bin/garmin-insights maintain --backup-dir /home/dan/garmin-backups
```

## Key Files

| File | Purpose |
|------|---------|
| `garmin-insights/src/garmin_insights/agent.py` | Core Claude agent — tool-calling loop, prompt caching, streaming, per-model thinking config. Dynamic system blocks (`_identity_block`, `_cycle_context_block`, `_environment_context_block`, `_evidence_tier_block`) inject the active user's name + biological sex, current cycle phase (for menstruating users), today's environmental extremes (heat / poor AQ / high pollen, when above thresholds), and the evidence-tier output rules that govern how confidently the model phrases findings. The portable prompt merges per-day environment fields (`env_*`) directly into the daily summaries dict so paste-into-ChatGPT inherits the same context. `generate_scan_report` self-injects the deterministic `InsightScanner` findings when the caller passes no context (so web scans, the scheduler and chat `/scan` lead with code-computed anomalies instead of re-deriving them — skipped for explicit historical ranges, whose windows would contradict the today-anchored scanner), raises reasoning effort to a per-focus floor (`_SCAN_MIN_EFFORT`: weekly/general → medium; never lowers a higher configured effort), and persists every successful report via `MemoryStore.save_scan_report`. Scan foci: morning / midday / evening / night / general / weekly. The weekly scan checks `get_experiments` for active personal experiments and reports each one's compliance + interim effect (silently skipped when there are none); the `_SYSTEM_PROMPT` "Personal experiments" rule tells the agent to offer `start_experiment` when the user states a testable behavior→metric hypothesis and to frame verdicts as the user's own n-of-1 evidence, not clinical proof. |
| `garmin-insights/src/garmin_insights/tools/query_tools.py` | 41 tool definitions (Anthropic JSON schema) + handler methods. Token-efficiency helpers: `_round_floats` (1 d.p.), `_clean_records` (strips nulls + rounds), `_strip_zero_lifestyle` (drops zero-status entries, compacts to `["Behavior: N"]` strings), `_truncate_long_lists` (caps chronological lists, keeps the tail). `get_daily_metrics` returns a date-keyed dict `{"YYYY-MM-DD": {...}}` (not an array) to remove repeated `"date"` fields. `get_my_baselines` strips null sub-fields. `get_environment_data` exposes Open-Meteo weather/AQ/pollen so the agent can quantify environmental confounders for RHR/HRV/respiration/sleep deviations. `get_fitness_markers` surfaces the slow-moving VO2 max / fitness age / race predictions / endurance / hill score (both date args optional, year-long default look-back). `get_activity_history` includes hr_time_in_zone_1..5, speed, power and running dynamics (nulls stripped). Bridging tools reuse dashboard/local analytics in chat: `get_training_status` (load / ACWR / fitness trend, latest per day, 2 d.p.), `get_intraday_data` (hourly digest + peak/low of intraday HR / stress / body battery / steps / respiration for one local day), `get_lifestyle_analytics` (16 whitelisted LifestyleService analytics), `get_behavior_root_cause` (per-event 48h confounder scan), `get_bedroom_environment` (HA sensors), `get_environment_forecast` (planning-only Open-Meteo forecast — clearly labelled, never for explaining past metrics), `scan_all_anomalies` (one-call anomaly sweep over every baselined metric). The **personal experiment engine** adds three n-of-1 tools: `start_experiment` (register a testable behavior→metric hypothesis, validates the metric + fuzzily resolves the behavior, warns when it isn't logged yet), `get_experiments` (list active/completed/abandoned with interim results), and `evaluate_experiment` (Welch t-test + Cohen's d on behavior-days vs non-behavior-days since the start date, via `AnalysisEngine.evaluate_experiment` reusing the date-based lag join — returns a verdict with honest n-of-1 caveats; `conclude`/`abandon` flags close it out). The tool-list cache marker is applied programmatically to the LAST definition so appending tools can't strand it mid-list. `get_scale_readings` (34th tool) surfaces locally-recorded Bluetooth-scale readings — weight + bio-impedance-estimate composition fields, flagging `adapter="manual"` rows as hand-entered rather than scanned. `get_overnight_physiology` (35th) returns the per-night SHAPE of the overnight series (see `insights/overnight.py`) — the shape the nightly averages hide. `get_glucose_data` (36th) returns quality-filtered CGM day metrics + an optional 15-min intraday curve (see `insights/glucose.py`); `get_meal_responses` (37th) returns logged meals with their glucose rise / iAUC / post-meal dip + flags, per-food medians, sluggishness link, time-of-day comparison and unlogged rises (see `insights/meals.py`); `get_checkins` (38th) returns subjective energy/focus/hunger/mood check-ins + post-meal nudge state (`insights/checkins.py`); `get_peak_time_of_day` (39th) returns the hourly composite peak/slump profile (`insights/peak_time.py`); `get_meal_suggestions` (40th) returns ranked "what to test next" hypotheses, late-meal sleep links, sensor plan, cycle context and personal response model (`insights/suggestions.py`); `log_meal` (41st, write tool — hidden in MCP unless `--allow-writes`) lets the user log meals directly from chat. |
| `garmin-insights/src/garmin_insights/scales/` | Server-side Bluetooth-scale decoding + body-composition maths — the browser is a dumb BLE pipe (discover, handshake, relay notify frames as hex); everything that can be wrong is decided and unit-tested here. `base.py` (`AdapterDescriptor`, `ScaleReading`, `ScaleAdapter` protocol, `parse_hex_frames` — tolerant hex decoding that never raises on untrusted browser input), `fitdays.py` (`FitdaysAdapter`, the **default** adapter — the full-BIA protocol of the Fitdays/Lefu `JEETIF` 8-electrode scale: frame codec + 5-bit checksum, `A2` live weight (BE u24 grams), `A7` result with ten segmental impedances, and `plan_writes()`, which decides the handshake from what the scale has sent so far since it needs a fresh timestamp and must arrive while the user is standing on the scale; a result is only accepted after an `A2` status-`03` settle, because the scale replays its previous result on connect; protocol documented publicly at `dandwhelan/fitdays-lefu-scale`), `wla37.py` (`compute_wla37` — Fitdays' own body-composition model, run from the proprietary `libICBodyFatAlgorithms.so` under Unicorn emulation; the `.so` is **never committed** and is looked up at `WLA37_SO_PATH` or `<repo>/vendor/` (gitignored), with optional deps `garmin-insights[scale-engine]`; returns `None` when unavailable so the scan falls back to `composition.py`), `lefu.py` (`LefuAdapter` — older weight-only Lefu layouts `lefu_ac02` / `lefu_offset`, kept for other units), `registry.py` (`ADAPTERS` dict + `get_adapter`/`descriptors` — the one-line spot to register a new scale family), `composition.py` (`compute_body_composition` — the impedance-based BMI/fat/water/muscle/bone/visceral/metabolic-age/fat-mass/fat-free-mass/BMR formulas, ported verbatim from the old client-side JS; formulas trace to lswiderski/WebBodyComposition ← wiecosystem/Bluetooth). |
| `garmin-insights/src/garmin_insights/stats_utils.py` | Shared correlation rigor: `pearson_r_p` (r + two-sided p + n), `benjamini_hochberg` (FDR control), `correlate_pair` / `finalize_correlations`. Used by every Pearson-r pair table (`environment_recovery`, `behavior_environment_impact`, `bedroom_temp_sleep` in visualizations.py) and the agent's `compute_correlation_matrix` so r values carry n, p, and a `significant` flag (BH q=0.05) — guarding against multiple-comparison false positives. SciPy when present, graceful `p=None` fallback otherwise. |
| `garmin-insights/src/garmin_insights/db/maintenance.py` | SQLite `integrity_check` / `quick_check`, WAL checkpoint, and `backup_db` via the online backup API (safe with the concurrent fetcher) + N-backup rotation. `run_maintenance` ties them together. Exposed as the `garmin-insights maintain` CLI command and a quick check in `status`. Addresses the Pi power-instability corruption risk. |
| `garmin-insights/src/garmin_insights/mcp_server.py` | MCP server — one process per user (`--user`), named `garmin-insights-<user>`. `AgentContext` holds the same data stack as `HealthAgent` minus the Anthropic client, so the agent's prompt-block methods are called unbound (`HealthAgent._identity_block(ctx)` etc.) and stay identical: the static system prompt (base rules + KB + evidence-tier rules + identity) becomes the MCP instructions; the day-varying blocks + `_local_scan_context` findings are served per call by the `get_current_context` tool / `garmin://context/today` resource and prepended to every scan prompt. `get_evidence(rule)` / `garmin://knowledge/{rule}` return one KB rule's citation, tier, confounders (sex-filtered). Write tools are hidden unless `--allow-writes`. systemd template `deploy/garmin-insights-mcp@.service`, ports in `deploy/mcp-<user>.env`. |
| `garmin-insights/src/garmin_insights/web/app.py` | FastAPI server — SSE chat, dashboard (auto cache-refresh + date params + cycle-field enrichment), scan endpoints (with optional date range), user/sync identity, `/api/visualizations`, `/api/lifestyle`, `/api/intraday/heatmap`, `/api/menstrual`, `/api/environment`, `/api/environment/recovery`, `/api/activities/{id}/export`, `/api/scale/adapters`, `/api/scale/frames`, `/api/scale-readings`, `/api/checkins`, `/api/peak-time`, `/api/glucose/insights`, `/api/experiments/start`. The Bluetooth-scale flow keeps an in-memory `_scale_sessions` buffer keyed by `(user, session_id)`, bounded (`_SCALE_SESSION_MAX_FRAMES`, `_SCALE_SESSION_MAX_LIVE`, `_SCALE_SESSION_TTL`) and evicted (`_evict_scale_sessions`) ahead of every request since the input is an untrusted browser relaying an unknown-firmware scale's raw frames. |
| `garmin-insights/src/garmin_insights/insights/glucose.py` | FreeStyle Libre CGM. Storage (`glucose_readings`, mg/dL + UTC, deduped across sources preferring the 1-min Nightscout feed), `parse_libreview_csv` (UK day-first / US month-first, mmol or mg/dL header, historic + scan rows), `flag_quality` (sensor sessions by serial change, a ≥24 h gap, or a ≥55 min gap after ≥13 days; `early_sensor` = first 24 h; `compression_low` = overnight 22-08h dip ≥1.5 mmol/L below the prior hour's median at ≥0.04 mmol/L/min that recovers within 2 h), `day_metrics` (mean / SD / CV / time in 3.9-7.8 / above / below / min / max / overnight 00-06 / fasting proxy 04-06 — artefacts excluded, gated at ≥50% coverage; coverage is time-weighted per reading via `_reading_minutes` so 15-min CSV days and 1-min Nightscout days in one window are each judged on their own spacing), `summary` (window stats + chart series, resampled to 5/15/60 min, unit conversion via `GLUCOSE_UNITS`). Daily metrics merge into `daily_summaries` as `glucose_*` keys (mean / CV / overnight baselined). Plan + roadmap: `docs/glucose.md`. |
| `garmin-insights/src/garmin_insights/insights/meals.py` | Meal log (`meals` table, local wall-clock `eaten_at`) + per-meal CGM response: baseline (median 30 min before), rise / time-to-peak (0-120 min), iAUC (mmol/L·h), post-meal dip below baseline at 120-240 min (Wyatt 2021), flags `overlap` / `exercise` (Garmin activity during the rise) / `partial` / `late_log` (peak ≤10 min after logging) / `dip_overlap` (another meal 2-4 h later — dip dropped, rise kept); the per-meal expected point count uses the spacing of the readings around that meal, not the window-wide median. `CONFOUNDING_FLAGS` (overlap / exercise / late_log) excludes a response from food medians, `reliable`, correlations, the dip finding and the response model. `daily_meal_metrics` omits `meal_carbs_g` (and sets `meals_missing_carbs`) when any meal that day has no carbs. `food_summary` (clean responses only, `reliable` from 3 servings, plus per-food time-of-day splits & deltas), sluggishness link (Spearman r + BH-FDR vs post-meal check-in energy), `unlogged_rises` (daytime ≥2 mmol/L in 60 min, no meal ±60 min, no activity), `recent_staples` (one-tap re-log chips), `daily_meal_metrics` (`meals_logged` / `meal_carbs_g` / `first_meal_hour` / `last_meal_hour` merged into daily summaries), `lookup_barcode` (Open Food Facts v2, per-100 g), `estimate_from_photo` (Claude vision with a forced `record_meal_estimate` tool — nothing saved until the user confirms). Pi setup + internals: `docs/handover-glucose.md`; agent handover, risk list + prioritised to-do: `docs/handover-glucose-llm.md`; offline demo server: `scripts/dev/glucose_demo.py`. |
| `garmin-insights/src/garmin_insights/insights/checkins.py` | Subjective energy / focus / hunger / mood check-ins (`checkins` table, 1–5 scales, local wall-clock `checked_at`). CRUD, post-meal nudge detection (meal 2–3.5 h ago with no subsequent check-in), and daily summary keys (`checkin_energy_mean`, `afternoon_energy`). |
| `garmin-insights/src/garmin_insights/insights/peak_time.py` | Personal **Peak Time of Day** hourly profile (local waking hours): z-scores intraday Garmin stress (inverted), Body Battery, check-in energy and CGM time-in-range against the user's own history, blends into a 0–100 index with 95% CI across days, and reports the top 2-hour peak window and slump window. |
| `garmin-insights/src/garmin_insights/insights/suggestions.py` | Phase 4 **"What to test next"** engine: late-dinner vs next-night sleep / overnight HR analysis, ranked n-of-1 experiment hypothesis generator (scored by effect size × confidence × ease × sensor days left, wired to `POST /api/experiments/start` with `source='meals'` date resolver), 14-day sensor planner / pre-sensor prep checklist, cycle-phase glucose context (female users only), and per-user regularised response prediction model (once ≥30 clean meals exist). |
| `garmin-grafana/src/garmin_grafana/glucose_fetch.py` | Nightscout-style pull (`NIGHTSCOUT_URL` → `/api/v1/entries.json`; works with Juggluco's / xDrip+'s on-phone web server or a real Nightscout) into `glucose_readings`, resuming from the newest stored reading minus 30 min. Runs every fetch cycle; no-op without the env var; failures (phone away from home) are non-fatal. |
| `garmin-grafana/src/garmin_grafana/environment_fetch.py` | Open-Meteo daily pipeline — pulls weather (temp / precip / humidity / UV), air quality (PM2.5/PM10/O₃/NO₂ + European AQI), and pollen (alder/birch/grass/mugwort/olive/ragweed) for the user's `HOME_LAT`/`HOME_LON`. Idempotent upsert into `environment_daily`. Runs at the end of each `fetch_write_bulk` cycle when `environment` is in `FETCH_SELECTION`. No-ops silently when lat/lon are not set. |
| `garmin-insights/src/garmin_insights/web/user_context.py` | Per-user agent + viz pool — one `HealthAgent` / `VisualizationService` / `LifestyleService` per `users/<id>.env`, lazily constructed |
| `garmin-insights/src/garmin_insights/web/visualizations.py` | `VisualizationService` — intraday heatmap, sleep timeline, anomaly z-score calendar, correlation matrix, 90-day behavior impact, environment↔recovery overlay (same-day heat/AQ/PM2.5 + next-day pollen vs RHR/HRV/respiration/sleep, with per-pair Pearson r) |
| `garmin-insights/src/garmin_insights/web/lifestyle_viz.py` | `LifestyleService` — 15 research-backed lifestyle analytics (SRI, social jet lag, illness-like recovery strain pattern, recovery debt, etc.) |
| `garmin-insights/src/garmin_insights/knowledge/medical.py` | 70 evidence-tier-graded insight rules (`InsightRule` with `evidence_tier`, `claim_strength`, `measurement_confidence`, `confounders`, `requires_user_context`). Includes the `multi_cause_recovery_strain` meta-rule, `baseline_reliability_guard`, `travel_circadian_disruption`, an environmental cluster (`heat_recovery_confounder`, `air_quality_recovery_confounder`, `high_pollen_sleep_confounder`, `allergy_next_day_rhr_systemic` per Buekers 2023, `asthma_environmental_hr_marker` per Cokorudy 2024), an overnight-physiology cluster keyed to `insights/overnight.py` rather than the daily cache (`blunted_nocturnal_hr_fall` per Ben-Dov 2007, `delayed_overnight_hr_nadir` per Pietilä 2018, `overnight_desaturation_burden` per Kapur 2017 + Khosla 2018, `overnight_hrv_trajectory` per Boudreau 2013, `sleep_fragmentation_waso` per Ohayon 2017), an activity-dose / training-guidance cluster scored by `insights/fitness.py` (`daily_steps_dose_response` per Ding 2025 Lancet Public Health, `weekend_warrior_mvpa` per Khurshid 2023 JAMA, `vigorous_intermittent_activity` per Stamatakis 2022 Nat Med, `muscle_strengthening_weekly` per Momma 2022 BJSM + WHO 2020, `hrv_guided_training` per Plews 2013 + Manresa-Rocamora 2021, `walking_cadence_intensity` per Tudor-Locke 2018 + del Pozo Cruz 2022, `rhr_fitness_trend` per Reimers 2018 + Zhang 2016), and a 6-rule CGM/meal glucose cluster (Wyatt 2021 post-meal dip, Berry 2020 / Zeevi 2015 personal variability, Tsereteli 2022 sleep→glucose, Buffey 2022 post-meal walking, late-eating glucose/sleep, and CGM accuracy caveats). |
| `garmin-insights/src/garmin_insights/insights/proactive.py` | `InsightScanner` — local anomaly + behavior + trend detection, enriched with tier metadata. `scan_composite_strain()` collapses concurrent strain-direction anomalies (RHR↑ / HRV↓ / respiration↑ only — deviations the "good" way never trigger it) into a single ranked-contributor finding. `scan_overnight()` adds the overnight-physiology deviations and screening labels, so they ride into `generate_scan_report`'s injected context, the portable prompt's precomputed findings, and the CLI `scan` from one pass. `scan_fitness_guidelines()` (category `fitness`) emits the evidence-based activity findings from `insights/fitness.py`. |
| `garmin-insights/src/garmin_insights/insights/fitness.py` | Pure functions over cached daily summaries + recorded activities: `steps_dose` (median complete-day steps vs the ~7k knee), `weekly_mvpa` (last 7 complete days, vigorous ×2, pattern `below_guideline` / `weekend_warrior` (≥50% in ≤2 days) / `regular`), `strength_volume` (recorded `strength_training` days + minutes per week vs ≥2 days and 30-60 min; `None` when nothing was recorded — unknown, not zero), `hrv_readiness` (7-day rolling ln-HRV vs own baseline ± 0.5 SD → `within_normal` / `below_normal` / `above_normal`; today's row counts since it holds last night), `best_30min_cadence` / `cadence_summary` (best CONTINUOUS 30-min step rate per local day from `steps_intraday`; refuses buckets coarser than 15 min and non-contiguous windows — reads lower than the research's peak-30, flagged low-confidence), `rhr_trend` (median RHR last 30 complete days vs 61-90 days ago; ±2 bpm = falling/rising). Each finding names its KB rule. Served to the dashboard by `GET /api/fitness`. |
| `garmin-insights/src/garmin_insights/insights/overnight.py` | `OvernightService` — per-night physiology from the `sleep_intraday` per-sample series, which every other analytic ignores in favour of the one-row-per-night summary. Computes the **shape** of a night the averages hide: `hr_dip_pct` (fall from sleep-onset HR to the overnight low) and `hr_nadir_pct_of_night` (how far through the night the low arrived — a small fall with a late trough is the alcohol / late-meal / late-training signature), the HRV trajectory (`hrv_first_third` vs `hrv_last_third`), the SpO2 **desaturation burden** (`desat_index_per_hour` — device-estimated from sparse wrist pulse-ox, explicitly **not** a clinical ODI and never a sleep-apnoea finding), respiration CV, body-battery recharge rate, and stage fragmentation / `waso_minutes`. Baselines are the user's own nights (robust median/MAD); deviations fire only in each metric's concern direction (`CONCERN_DIRECTIONS`, mirroring the proactive scanner) so an unusually good night is never narrated as a worry. Nights are split at **local noon** to stay aligned with `sleep_summary`'s wake-date keying, converted per timestamp so a window spanning a DST change carries both offsets. Results are cached per night in `overnight_cache`, invalidated by sample count via an index-only census — the two newest nights always recompute. |
| `garmin-insights/src/garmin_insights/web/static/` | Frontend: `index.html`, `style.css`, `app.js` (date range toolbar, customize panel, info-icon tooltips, user/sync badges, Entities tab, ~18 secondary chart renderers). **Soft Bento theme**: light silver canvas by default (`:root` tokens), the original dark palette under `:root[data-theme="dark"]`; an inline script in `index.html` applies the saved `garmin-theme` pref (light / dark / auto) before first paint and the header's theme button cycles it (reloads). **Every chart colour literal in `app.js` goes through `tc()`** — dark theme returns it untouched, light theme maps chrome colours (ticks/grid/tooltip/empty cells, `LIGHT_CHROME`) to light tokens and deepens series hues for contrast on white; hex in → 6-digit hex out, so `color + '22'` suffixes and gradient interpolation keep working. Write new chart colours as `tc('#hex')`, never a bare literal. CSS colours come from tokens only (`--shell`/`--hair` draw the double-bezel ring via `box-shadow`). The Bluetooth-scale scan (`scanScale`) is a dumb BLE pipe — it fetches the adapter descriptor from `GET /api/scale/adapters`, connects, subscribes to the descriptor's notify **and** `indicate_uuid` characteristics, and relays every frame to `POST /api/scale/frames` as hex (for `server_writes` adapters such as Fitdays there is no fixed handshake — it writes the frames returned in each response's `writes` list, strictly in order ~150 ms apart via a promise queue); it contains no protocol constants and no body-composition maths (both live server-side in `scales/`). An optional **debug capture** checkbox timestamps and logs every handshake/keepalive write (↑) and notification (↓) as hex to a capped 500-entry `<pre>`, copyable via a "Copy raw log" button — for diagnosing an unmatched Lefu firmware layout. |
| `garmin-insights/src/garmin_insights/db/sqlite_repo.py` | SQLite query layer (pandas DataFrames) |
| `garmin-insights/src/garmin_insights/db/memory.py` | Memory store — baselines, insights, session history, and user-authored `daily_notes` (free-text note per day, merged into `get_daily_summaries_range`/`get_daily_summary` under a `note` key so it rides into the dashboard, the AI's `get_daily_metrics` tool, and the portable prompt) |
| `garmin-insights/src/garmin_insights/db/cache.py` | Daily summary + baseline cache builder |
| `garmin-insights/src/garmin_insights/config.py` | Settings via pydantic-settings + `.env`. `settings_for_user(user_id)` overlays `display_name`, `garminconnect_email`, and `biological_sex` from `users/<id>.env` so each user gets their own UI badge + AI persona |
| `garmin-grafana/src/garmin_grafana/garmin_fetch.py` | Garmin Connect poller — daily stats, intraday, activities, etc. Token-store ownership guard: after every token login it verifies the tokens in `TOKEN_DIR` belong to `GARMINCONNECT_EMAIL` (via the profile `userName` when email-form, else an `account_owner.txt` marker written at credential login) and re-authenticates as the configured account on mismatch **or when ownership cannot be verified at all** (fail-closed) — so a shared/misconfigured `TOKEN_DIR` can never silently download another user's data into this user's DB. |
| `garmin-grafana/src/garmin_grafana/sqlite_manager.py` | SQLite write layer for the fetcher |
| `users/*.env.example` | Per-user env templates for multi-user mode |
| `scripts/run-user.sh` | Generic launcher (sources `users/<name>.env`, starts fetcher + web) |

## Environment Variables (.env / users/<name>.env)

```bash
# Garmin fetcher
GARMINCONNECT_EMAIL=your@email.com
GARMINCONNECT_PASSWORD=your_password
SQLITE_DB_PATH=/path/to/garmin.db
TOKEN_DIR=/home/you/.garminconnect   # MUST be a distinct directory per user — the fetcher
                                    # verifies token ownership against GARMINCONNECT_EMAIL and
                                    # refuses to download another account's data on mismatch

# Insights agent (same db as fetcher)
ANTHROPIC_API_KEY=sk-ant-...
SQLITE_DB_PATH=/path/to/garmin.db   # must match fetcher

# UI identity
DISPLAY_NAME=Alice                  # shown in header badge; derived from email if omitted
BIOLOGICAL_SEX=Female               # Male / Female — applied to AI prompt for sex-specific
                                    # reference ranges; controls menstrual cycle context
HEIGHT_CM=170                       # optional — prefills the weigh-in scale-scan profile
BIRTH_DATE=1990-01-31               # optional — age for the scan formulas, derived fresh daily

# Environmental context (optional — leave unset to skip Open-Meteo fetches)
HOME_LAT=51.5074                    # latitude for daily weather / air quality / pollen
HOME_LON=-0.1278                    # longitude
ENVIRONMENT_PAST_DAYS=92            # Open-Meteo lookback window per fetch (default 92, max 92)

# CGM glucose (optional — FreeStyle Libre via Juggluco / xDrip+ / Nightscout)
NIGHTSCOUT_URL=http://192.168.1.50:17580   # Juggluco's on-phone web server, or a Nightscout site
NIGHTSCOUT_TOKEN=                   # optional Nightscout access token
NIGHTSCOUT_API_SECRET=              # optional API secret (sent SHA-1 hashed)
GLUCOSE_BACKFILL_DAYS=14            # first-pull look-back
GLUCOSE_UNITS=mmol                  # display units: mmol (default, mmol/L) or mgdl (mg/dL)

# Model (optional)
CLAUDE_MODEL=claude-sonnet-5        # default; set claude-opus-4-8 for Opus
INSIGHTS_EFFORT=low                 # reasoning effort: low|medium|high|xhigh|max
                                    # (default low). NOT named CLAUDE_EFFORT —
                                    # Claude Code sets that to xhigh in its own
                                    # shell and would silently override this.

# Web server (optional)
WEB_HOST=0.0.0.0
WEB_PORT=8080                       # only honoured for the user whose env has START_WEB=true

# Multi-user web mode (per-user env files only)
START_WEB=true                      # exactly ONE user sets this true and owns WEB_PORT;
                                    # all other users set START_WEB=false (fetcher-only)
```

## Architecture

```
User (browser)
     │  HTTP + SSE
     ▼
FastAPI (web/app.py)
     │
     ▼
HealthAgent (agent.py)
     │  tool calls (manual loop)
     ▼
QueryToolHandler (tools/query_tools.py)
     │
     ├── SqliteRepo  → garmin.db  (raw Garmin measurements)
     └── MemoryStore → garmin.db  (daily summaries, baselines, sessions)
```

## Claude API Design

- **Model**: defaults to `claude-sonnet-5`; set `CLAUDE_MODEL=claude-opus-4-8` to opt into Opus
- **Per-model thinking**: current models (Opus 4.6+, Sonnet 4.6, and the "5" generation like Sonnet 5) → `{"type": "adaptive"}`; only the legacy Sonnet 4.5 / 4.0 / 3.x line falls back to `{"type": "enabled", "budget_tokens": 8000}` (adaptive is rejected there, and `enabled` is rejected on the current models)
- **Reasoning effort**: on the adaptive-thinking models the agent passes `output_config={"effort": settings.claude_effort}` (default `low` — the cheapest, fewest thinking/output tokens; env `INSIGHTS_EFFORT`, `low|medium|high|xhigh|max`). Not sent on the legacy budget models, which don't support `effort`. The env var is deliberately `INSIGHTS_EFFORT`, not `CLAUDE_EFFORT`, to avoid Claude Code's own `CLAUDE_EFFORT=xhigh` silently overriding it on restarts launched from a Claude Code session.
- **Prompt caching**: Two cache breakpoints. The static prefix — base instructions + medical knowledge (tier badges + confounders, **~16.7k chars** after optimisation) + the evidence-tier rules (`_evidence_tier_block`) + the user-identity block (`_identity_block`) — never changes for the life of a per-user agent, so it carries one `cache_control: {"type": "ephemeral"}` on its last block and is cached after the first call (saving ~80% of system-prompt tokens on repeat queries). The genuinely day-varying blocks (`_today_block`, `_cycle_context_block`, `_environment_context_block`) are appended per call in `_system_for_call()` with a second breakpoint on the last one, so the whole prompt stays warm across the rounds of a single turn while date, cycle phase, and environmental extremes still reflect the latest state. KB was reduced from ~27k: first-sentence summaries only, abbreviated citations (`[Author Year]`), abbreviated tier tags (`[A, strong]` not `[Tier A, strong_association]`).
- **Tool loop**: Manual (not automatic function calling) — dispatches tool calls, appends results, loops until `stop_reason == "end_turn"` (max 10 rounds)
- **Streaming**: `chat_stream()` generator used by the SSE endpoint; yields status messages during tool calls, final text when done

## Adding a New Tool

1. Add a method to `QueryToolHandler` in `query_tools.py`
2. Add its Anthropic JSON schema to `get_all_tools_anthropic()` in the same file
3. The method is automatically callable by Claude — no other registration needed

## Database Schema (SQLite)

All data lives in a single `garmin.db`. Key tables:
- `daily_stats` — RHR, steps, stress, body battery (one row per day)
- `sleep_summary` — sleep score, HRV, deep/REM/light sleep
- `activity_summary` — workouts with HR, distance, calories
- `lifestyle_journal` — user-logged behaviors (alcohol, caffeine, etc.)
- `body_composition` — weight, BMI, body fat/water %, bone/muscle mass, visceral fat, metabolic age. The latest reading per day is merged into `daily_summaries` (`weight_kg`, `bmi`, `body_fat_pct`, `body_water_pct`, `muscle_mass_kg`, `bone_mass_kg`, `visceral_fat`, `metabolic_age` — masses normalised to kg via `stats_utils.to_kg`, metabolic age from Garmin's ms duration to years via `stats_utils.metabolic_age_years`) and `weight_kg`/`body_fat_pct`/`visceral_fat` are baselined, so trend/anomaly/correlation tools, the Entities picker and the portable prompt all see scale data, not just the raw `get_body_composition` tool
- `training_readiness` — Garmin training readiness score + factors
- `training_status` — ACWR / acute & chronic training load, plus **heat & altitude acclimation** (`heat_acclimation_percentage`, `altitude_acclimation_percentage`, `heat_trend`, `altitude_trend`, `current_altitude`). Acclimation is how adapted the body is to training in heat — it builds with heat exposure and decays over ~1-2 weeks. All ride in the one Garmin training-status payload (no extra fetch); surfaced via the `get_heat_acclimation` tool and the dashboard Heat Acclimation chart.
- `menstrual_cycle` — per-day cycle phase, day-of-cycle, predicted/observed cycle length, flow intensity, symptoms (only populated for users who track cycles in Garmin Connect)
- `environment_daily` — per-day weather + air quality + pollen for the user's home location (Open-Meteo). Columns: `temp_min/mean/max_c`, `apparent_temp_max_c`, `precipitation_mm`, `wind_max_kmh`, `humidity_mean`, `uv_index_max`, `pm25`, `pm10`, `o3`, `no2`, `european_aqi`, `pollen_alder/birch/grass/mugwort/olive/ragweed`. Empty when `HOME_LAT`/`HOME_LON` not configured.
- `sleep_intraday` — overnight per-sample series (SpO2, respiration, sleep HR, stress, body battery, HRV, sleep stage, movement, restlessness). Populated going forward by the fetcher's `SleepIntraday` handler (a COALESCE merge-upsert — sample types share `(time, device)` and must not clobber each other); historical nights from before the handler existed are absent. Read by `insights/overnight.py` — columns are `spo2_reading` / `respiration_value` / `heart_rate` / `stress_value` / `body_battery` / `hrv_value` / `stage_level` / `stage_seconds` / `activity_level` / `restless_value` (Garmin writes `-1` for "no reading"; `stage_level` is 0 deep / 1 light / 2 REM / 3 awake).
- `overnight_cache` — derived per-night metrics keyed by `night_of`, with the `samples` count that invalidates them. Written by `OvernightService`; safe to delete (it rebuilds).
- `scan_reports` — persisted AI scan narratives (focus, report markdown, optional date range). Written by `generate_scan_report` on every successful scan; listed via `GET /api/scans`.
- `glucose_readings` — CGM readings, one row per `(time, source)`: `time` (UTC `...Z`), `source` (`nightscout` / `libreview_csv`), `mg_dl`, `trend`, `device`, `sensor_id`, `record_type` (`cgm` / `historic` / `scan`). Written by `glucose_fetch.py` and `POST /api/glucose/import`; analysed by `insights/glucose.py` (values shown in `GLUCOSE_UNITS`, default `mmol/L`).
- `meals` — user-logged meals: `eaten_at` (local `YYYY-MM-DDTHH:MM`), `date`, `description`, `carbs_g` / `sugar_g` / `protein_g` / `fat_g` / `fibre_g` / `kcal`, `tags`, `source` (`manual` / `photo` / `barcode` / `repeat`), `estimate_json`. Written by `POST /api/meals` (Journal tab "Log a Meal") or the `log_meal` agent tool.
- `checkins` — subjective energy / focus / hunger / mood check-ins (1–5 scales): `checked_at` (local `YYYY-MM-DDTHH:MM`), `date`, `energy`, `focus`, `hunger`, `mood`, `note`. Written by `POST /api/checkins` (Journal tab "Energy & Focus Check-in"); daily means (`checkin_energy_mean`, `afternoon_energy`) merge into `daily_summaries`.
- `daily_summaries` — pre-computed cache used by the LLM (faster than raw queries). Carries the camelCase subsets in `sqlite_repo._DAILY_STATS_COLS` / `_SLEEP_COLS` — incl. `sedentarySeconds`, `bodyBatteryDuringSleep` and overnight `lowestSpo2Value`, which the `sedentary_stress_coupling` / `overnight_spo2_disordered_breathing` rules need (both are also baselined)
- `daily_notes` — user-authored free-text note per day (one row per date). Written from the Journal tab (`GET`/`POST /api/notes`) or by the agent via `save_daily_note`. Merged into daily summaries under a `note` key, so it survives cache rebuilds and reaches the AI automatically.
- `baselines` — 7-day and 30-day rolling averages per metric
- `sessions` — conversation summaries for cross-session continuity
- `user_profile` — user notes/preferences saved by the agent
- `experiments` — n-of-1 personal behavior trials (personal experiment engine). One row per hypothesis: `name` (unique), `hypothesis`, `behavior` (the lifestyle-journal entry to split on), `metric` (target daily metric), `expected_direction`, `lag_days` (behavior→metric alignment, default 1), `min_days_per_arm`, `status` (active/completed/abandoned), `verdict`, `result_json` (last evaluation) and `started_at`/`ended_at` (space-separated UTC). Managed by `MemoryStore.create/get/record_result/conclude/abandon_experiment` and the `start_experiment`/`get_experiments`/`evaluate_experiment` tools
- `scale_readings` — one row per Bluetooth-scale scan or manual weigh-in: `taken_at`/`date`, `adapter` (`lefu` or `manual`), `weight_kg`, `impedance_ohm`, the composition fields (`bmi`, `body_fat_pct`, `body_water_pct`, `muscle_mass_kg`, `bone_mass_kg`, `visceral_fat`, `metabolic_age`), `extras_json` (fat_mass_kg/fat_free_mass_kg/bmr_kcal + adapter-specific diagnostics like impedance candidates), `raw_frames` (hex, never returned by the API), and `uploaded_to_garmin`. Written by `POST /api/scale/frames` (a completed scan) and `POST /api/weigh-in` (a manual entry, or to mark an existing scan-derived row uploaded via `reading_id`). Read via `MemoryStore.get_scale_readings`/`get_latest_scale_reading`, the `GET /api/scale-readings` endpoint, and the `get_scale_readings` agent tool

## Web UI Features

- **Today hero + bento** — the dashboard opens with a greeting and a one-sentence summary written from the data (`renderTodayHero`), then the six metric cards as an asymmetric bento (`.bento-*` grid placement; same `card-*`/`val-*`/`sub-*` ids, so `renderCards` and the Customize panel still own them). `renderCards` writes the value with a small unit, a delta-vs-7d chip classed by each metric's concern direction (`METRIC_CONFIG[k].dir`, neutral within ½ sd — `deltaVs7d`) and a threshold chip; `renderTodayExtras` adds the sleep stage bar + 14-night bars, HRV/RHR/stress sparklines, the Body Battery gauge and the steps meter. A Health Agent card holds `.chat-chip` prompts (the floating launcher hides while it is on screen). Category jump tiles (`renderCategoryTiles`, refreshed from `refreshCategoryVisibility`) expand and scroll to a chart group.
- **Journal tab** — write a free-text note for any day (what you did, ate, how you felt). Saved via `POST /api/notes`; an empty body clears the day. Notes are read back into the editor + a "recent notes" list (`GET /api/notes`) and merged into the AI's daily summaries so the agent treats them as first-hand ground truth when explaining metric deviations. A **navigable month calendar** sits above the recent-notes list: dots mark days that already have a note, clicking a day loads it into the editor, and prev/next walk between months. Notes fetches use `cache: 'no-store'` so a freshly-saved note shows immediately. Below the note editor, a **Log a Weigh-in** form (weight + optional smart-scale fields) uploads a body-composition entry straight to Garmin Connect via `POST /api/weigh-in` — a local replacement for lswiderski's mi-scale-exporter web form. A **📶 Scan scale** button reads the user's Fitdays/Lefu 8-electrode scale (vendor GATT service `0xFFB0`) over Web Bluetooth: the browser is a **dumb BLE pipe** — it fetches the adapter descriptor from `GET /api/scale/adapters`, connects, subscribes to its notify and indicate characteristics, streams every raw frame as hex to `POST /api/scale/frames`, and writes whatever handshake frames the server returns (the Fitdays protocol needs a fresh timestamp and must be sent while the user is already standing on the scale, so the server plans it). A settled scan fills the form with Fitdays' own figures (via `scales/wla37.py`) and saves the per-limb breakdown locally, since Garmin Connect has no fields for it. All GATT UUIDs, handshake bytes, frame-layout knowledge and the BIA body-composition maths (fat/water/muscle/bone/visceral/metabolic-age/fat-mass/fat-free-mass/BMR) live server-side in `garmin_insights/scales/`, computed from the user's `HEIGHT_CM`/`BIRTH_DATE`/`BIOLOGICAL_SEX` profile — the height/age/sex fields still shown in the UI are the user-visible record of what that calculation assumed, not inputs to any client-side formula. A **debug capture** checkbox logs every frame (direction + hex + timestamp) to a copyable panel, for diagnosing which of the (at least three) known Lefu FFB0 firmware layouts a given unit speaks. `reading_id` from a completed scan is threaded through the upload so it updates that scan's local `scale_readings` row instead of creating a duplicate. **Web Bluetooth needs a secure context** — over plain `http://pi5:8081` the button explains the options (tailscale serve HTTPS, localhost, or the chrome insecure-origin flag).
- **User picker** — when `USERS` is set, a dropdown in the header lets a viewer switch between configured users. Switching clears the chat session, refetches `/api/health`, reloads the dashboard against the new DB, and updates the document title.
- **User badge** — shows `DISPLAY_NAME` (or name derived from Garmin email) and the email address in the header. Resolved per-user from `users/<id>.env` so the badge always matches the active user.
- **Sync badge** — shows time since last Garmin fetch (green < 10 min, amber < 60 min, red otherwise); auto-refreshes every 30 s via `/api/health`
- **Date range toolbar** — 7 / 14 / 30 / 90-day presets plus custom from/to inputs; drives `/api/dashboard?start=&end=` (and the secondary loaders below)
- **Collapsible category groups** — on load, `initChartCustomization()` (app.js) regroups every `.chart-section` into ordered accordion panels (Overview, Sleep, Recovery & Stress, Activity & Training, Fitness & Body, Lifestyle & Behaviors, Environment, Menstrual Cycle) defined by `CHART_CATEGORIES`. Each panel header collapses/expands the whole category in one click (state persisted under `groupCollapsed:<id>`); a category auto-hides (`group-empty`) when it has no visible charts (e.g. Environment with no `HOME_LAT`, Menstrual Cycle for male users) via `refreshCategoryVisibility()` + a `MutationObserver` on gated sections. Category mapping is by section/descendant element id (`categoryForSection`), so charts are matched explicitly and a new chart falls into a `More` catch-all rather than vanishing. Top-level two-up `.charts-row` pairs are unwrapped into the category grid (`.chart-half` preserves side-by-side density); a row referenced by id (`#environment-extra-row`) is kept intact so its render-time toggle still works. The old `.section-divider` headings are removed at runtime.
- **⚙ Customize panel** — auto-discovers every `.chart-section`, renders a per-chart visibility checkbox grid **grouped by the same categories**, persists state in localStorage under `garmin-chart-prefs-v1`. "Expand/Collapse all" also toggles the category accordions.
- **Info-icon tooltips** — every metric card and most chart headers have an inline `i` icon with thresholds and a one-line research citation
- **AI Health Scan date range** — optional `start_date` / `end_date` row above the scan buttons; passed to `generate_scan_report`
- **Entities tab** — custom chart builder: pick any numeric metric(s) from `daily_summaries`, choose 7/14/30/60/90 day range and line or bar type, click Build. The dashboard endpoint enriches summaries with cycle fields (`cycleDay`, `cycleLength`, `cycleFlowIntensity`, `cyclePhaseMenstrual/Follicular/Ovulatory/Luteal`) so cycle metrics appear alongside sleep / RHR / HRV in the picker for menstruating users.
- **Dashboard chart catalogue** (~26 sections total). Every chart tooltip carries an evidence-tier chip (`[Tier A/B/C]`) so the user can see how strong the underlying research is:
  - Recovery & Activity: 14-day Trend, Sleep Architecture (Tier B, medium-confidence measurement — Garmin sleep-stage estimates differ from PSG), Recovery Signals (normalized), Activity Intensity, Stress vs Body Battery (Tier B, autonomic strain — not validated mental stress), Intraday Heatmap (stress/BB/HR toggle), Sleep Timeline (bedtime/waketime drift), Anomaly Calendar (z-score), Behavior Impact (90d, Sleep/HRV/RHR toggle), Correlation Matrix, Training Load — ACWR (Tier C, load-spike context signal, **not** an injury predictor — Impellizzeri 2020 critique cited)
  - Activity & Training: **Activity vs Current Evidence** (`#fitness-guidelines-section`, `renderFitnessGuidelines`) — one tile per `/api/fitness` finding with value, status chip (good / warn / neutral) and a tier chip whose tooltip is the citation; hidden when no finding qualifies
  - Overnight Physiology (auto-hidden per chart when the window has no per-sample series): **Overnight Heart-Rate Fall** (Tier B, medium-confidence — fall from sleep onset to the overnight low, plus how far through the night it arrived; Ben-Dov 2007, Pietilä 2018), **Overnight Desaturation & Fragmentation** (Tier C, low-confidence measurement — device-estimated SpO2 drops per hour, explicitly not a clinical ODI, against WASO minutes; Kapur 2017, Khosla 2018, Ohayon 2017)
  - Lifestyle & Health Insights: **Illness-like Recovery Strain Pattern** (Tier B, Quer 2021 + Lancet Digital Health 2022 SR — explicitly non-diagnostic), Recovery Debt, Inflammation Index (Tier C — composite physiological-strain z-score, not a measurement of inflammatory biomarkers), SRI (Tier A, Windred 2024), Social Jet Lag dual-clock (Tier B), Stress Resilience, Body Battery Decay, Behavior Recovery Cost, Dose-Response (per-behavior picker; rendered as **small multiples** — one mini-chart per metric (sleep / HRV / deep sleep / RHR) on its own scale, showing raw nights + a bold mean-per-dose line, since the four metrics share no common axis), Caffeine Cutoff (Tier A, Drake 2013 + 2023 meta-analysis), Habit Half-Life, Streak Calendar, Co-occurrence Matrix, Stress Trigger Leaderboard, Stress Hour-of-Day Fingerprint, Step-Count CDF (Tier A, Paluch 2022), WHO Activity Target (Tier A, Bull 2020), VO2 Max / Fitness Age (Tier A, Lang 2024 BJSM overview, >20M observations), **Fitness Trajectory** (Tier A — VO2 max run/cycle trend + modelled 5k/10k/half/marathon race times + endurance & hill score; auto-extends the look-back to ~180 days since these markers move slowly; auto-hidden when the device reports none), **Scale Detail** (Tier B, medium-confidence measurement — fat mass / fat-free mass / BMR from Bluetooth scale scans, decoded server-side; bio-impedance estimates, not lab measurements; auto-hidden until a scan produces a reading), **Segmental Muscle** and **Segmental Fat** (Tier B — per-limb % of standard for trunk / both arms / both legs from Fitdays' model; local-only history since Garmin Connect has no per-limb fields; segmental fat is an inferred value; auto-hidden until a Fitdays scan exists)
  - Menstrual Cycle (shown **only** for users with `BIOLOGICAL_SEX=Female` — gated server-side in `/api/lifestyle` + `/api/menstrual`, so male users never see cycle charts even if stray cycle rows exist; falls back to hidden when a female user has no cycle data in the window): Vitals by Phase (Shilaih 2017, Maijala 2019, Alzueta 2022, de Jager 2026 Sports Med SR), Cycle-Day Curve (de Jager 2026; Masuda 2025), Cycle Calendar (60-day phase grid with flow markers), Sleep Architecture by Phase (Tier B medium-confidence; Baker 2007), Stress & Body Battery by Phase. Cycle phase is framed throughout as a **confounder / context label**, not a single explanation.
  - Environmental Context (auto-hidden when no `HOME_LAT`/`HOME_LON`): Weather & Air Quality, Air Quality (EU AQI & PM2.5), Pollen by species, and **Environment ↔ Recovery** (Tier B) — overlays apparent T / EU AQI / PM2.5 / next-day pollen against RHR / HRV / respiration / sleep score with a per-pair Pearson r table (each r now carries n, a two-sided p-value, and a Benjamini-Hochberg FDR-corrected `significant` flag at q=0.05 — see `stats_utils.py`; the UI de-emphasises pairs that don't survive correction). Pollen uses next-day lag per **Buekers 2023** (n=72, 2,497 person-days, allergic-rhinitis wearable telemonitoring — +0.08 bpm next-day RHR per symptom-point); heat/AQ/PM2.5 use same-day per **Niu 2020** PM2.5↔HRV meta-analysis; complementary sources: **Lin 2022** (24-study wearable env review), **Cokorudy 2024** (asthma digital-marker SR), **Baniassadi 2023** (bedroom T & sleep), **Matzke 2024** (heat exposure & activity).

## Dashboard Data Endpoints

`loadDashboard()` in `app.js` fans out to:

| Endpoint | Returns | Default window |
|---|---|---|
| `GET /api/dashboard?start=&end=` | Daily summaries + 7/30-day baselines for the cards and primary charts | last 14 days |
| `GET /api/visualizations?start=&end=` | `sleep_timeline`, `behavior_impact`, `correlations`, `anomaly_calendar` | last 30 days |
| `GET /api/lifestyle?start=&end=` | 15 lifestyle analytics: SRI, social jet lag, illness radar, recovery debt, inflammation index, resilience, BB decay, recovery cost, dose-response, caffeine cutoff, streak calendar, habit half-life, co-occurrence, fingerprint, trigger leaderboard | last 90 days |
| `GET /api/intraday/heatmap?metric=&days=` | 24h × N-day matrix for `stress` / `body_battery` / `heart_rate` | 14 days |
| `GET /api/menstrual?start=&end=` | Raw `menstrual_cycle` rows for the window — phase, day-of-cycle, flow, predicted length | last 30 days |
| `GET /api/notes?start=&end=` | User-authored free-text daily notes as a `{date: note}` map. `POST /api/notes` (`{user, date, note}`) upserts; an empty `note` deletes the day. | last 30 days |
| `GET /api/overnight?start=&end=` | Per-night overnight physiology from `sleep_intraday`: HR fall + nadir timing, HRV trajectory, SpO2 desaturation burden, respiration CV, body-battery recharge rate, stage fragmentation / WASO — plus the user's own robust baselines, the latest night's deviations, and any screening labels. `available: false` for databases written before the fetcher began recording the overnight series. | last 30 days |
| `GET /api/fitness?user=` | Evidence-based activity findings (`InsightScanner.scan_fitness_guidelines`): steps vs ~7k, weekly MVPA + pattern, vigorous-burst suggestion, recorded strength volume, HRV readiness, walking cadence, RHR trend — each with `evidence_tier` + `citation`. Ignores the date range; each finding has its own fixed look-back anchored to today. Backs the **Activity vs Current Evidence** tiles. | fixed per finding |
| `GET /api/environment?start=&end=` | Daily weather + air quality + pollen rows from `environment_daily`. Returns `available: false` when the user has no home location configured. | last 30 days |
| `GET /api/environment/recovery?start=&end=` | Date-aligned join of `environment_daily` with `daily_summaries` for the Environment ↔ Recovery overlay. Returns per-day environmental drivers (apparent T, EU AQI, PM2.5, pollen peak) + recovery markers (RHR, HRV, respiration, sleep score) plus per-pair Pearson r values. Uses **next-day lag** for pollen↔RHR (Buekers 2023) and same-day for heat/AQ/PM2.5↔HRV (Niu 2020 meta-analysis). `available: false` when no home location is set. | last 60 days |
| `GET /api/behavior-environment?behavior=&drivers=` | Cross-tab a logged lifestyle behavior (e.g. `Allergy Symptoms`, `Asthma symptoms`) against comma-separated `environment_daily` columns. Returns per-day entries, on-/off-day mean recovery deltas (RHR/HRV/respiration/sleep), and Pearson r per (driver, marker) pair. Hidden in UI when `n_logged == 0`. | last 90 days |
| `GET /api/bedroom-temp-sleep?start=&end=` | Overnight bedroom temperature (`ha_sensor_daily.overnight_mean` where `entity_id LIKE '%bedroom%'`) joined to sleep score / HRV / awakening count / RHR. Pearson r per pair. `available: false` when no HA bedroom entity is configured. | last 60 days |
| `GET /api/behavior-root-cause?behavior=&lookback_hours=` | Per-event scan for a logged behavior (e.g. `Migraines`): prior N-hour lifestyle log + same-day environment extremes + today vs yesterday recovery. Returns one entry per logged day. | last 180 days |
| `GET /api/activities/gps?start=&end=` | Activities with GPS tracks in the window (summary + point count) | last 30 days |
| `GET /api/activities/{id}/track` | GPS polyline for one activity (lat, lon, alt, HR, speed, cadence, power, temp) | — |
| `GET /api/activities/{id}/export` | Formatted markdown stats block for one activity — all metrics except GPS coordinates. Used by the "Copy stats" clipboard button. | — |
| `POST /api/scan` (body: `focus`, optional `start_date`, `end_date`) | Markdown AI report scoped to focus + optional window. Foci: general / morning / midday / evening / night / weekly. Reports are persisted to `scan_reports`. | focus-dependent |
| `GET /api/scans?user=&limit=&focus=` | Persisted AI scan reports, newest first (max 50) | last 10 |
| `GET /api/glucose?start=&end=` | CGM glucose: per-day metrics, window mean / CV / time in tight range, `units` (`mmol/L` or `mg/dL`), excluded-artefact counts and a chart `series` (`{t, v, f}`; `f` = `early` / `compression`). `available: false` with no readings. Backs the **Glucose (CGM)** chart (Fitness & Body). | last 14 days |
| `POST /api/glucose/import` (body: `user`, `csv`) | Imports a LibreView CSV export (idempotent) and force-rebuilds the daily-summary cache for the imported days. Form in the Journal tab ("Import Glucose"). | — |
| `GET /api/glucose/insights?start=&end=` | Phase 4 glucose insights bundle: `late_meals` (dinner→sleep gap vs overnight HR/sleep), ranked `suggestions` ("what to test next" hypotheses + protocols), `sensor_plan` (14-day schedule or pre-sensor prep checklist), `cycle` (cycle-phase glucose context for female users), and `model` (per-user response predictor). | last 30 days |
| `GET /api/meals?start=&end=` | Meals with glucose `response`, `foods` medians (with per-food time-of-day splits), `sluggishness` correlations + foods by energy, `time_of_day` summary, `unlogged_rises`, `staples`. Backs **Meal Responses** (Fitness & Body), the glucose-chart meal markers and the Journal meal list. | last 14 days |
| `POST /api/meals` (body: `user`, optional `id`, `eaten_at`, `description`, macros, `tags`, `source`, `estimate`) / `DELETE /api/meals/{id}` | Create / update / delete a meal; rebuilds the affected day's summary. | — |
| `POST /api/meals/estimate` (body: `user`, `image_b64`, `media_type`, `note`) | Claude vision estimate (items + grams, macros, tags, confidence) — not saved. | — |
| `GET /api/meals/barcode/{code}` | Open Food Facts per-100 g macros + serving size. | — |
| `GET /api/checkins?start=&end=` / `POST /api/checkins` / `DELETE /api/checkins/{id}` | Subjective energy / focus / hunger / mood check-ins (1–5) plus post-meal `nudge` (meal eaten 2–3.5 h ago with no check-in yet). Backs the Journal tab check-in widget. | last 14 days |
| `GET /api/peak-time?start=&end=` | Hourly composite Peak Time of Day profile (0–100 index + 95% CI, peak window, slump window, signals used) combining Garmin stress, Body Battery, check-in energy and CGM TIR. Backs **Peak Time of Day** (Overview). | last 30 days |
| `POST /api/experiments/start` (body: `user`, `name`, `hypothesis`, `behavior`, `metric`, `expected_direction`, `lag_days`, `min_days_per_arm`, `source`) | One-tap experiment creation from a "What to test next" suggestion (returns 409 if an experiment with that name already exists). | — |
| `GET /api/scale/adapters` | Protocol descriptors for every known Bluetooth-scale family (`garmin_insights/scales/registry.py`) — GATT service/notify/write UUIDs, handshake frames, keepalive poll, name-prefix fallbacks. No user context or DB access; tells the browser what to write and where. | — |
| `POST /api/scale/frames` (body: `user`, `session_id`, `adapter`, `frames` — raw BLE notification payloads as hex) | Folds one batch of a scan's frames into a running decode via the named adapter. Every response carries `writes` (hex frames the browser must write next — the Fitdays handshake once live weight shows a person on the scale, then the result acknowledgement), planned from per-session state and built from the user's `HEIGHT_CM`/`BIOLOGICAL_SEX`/`DISPLAY_NAME`. A settled Fitdays result runs `compute_wla37` and stores the vendor figures in the columns plus `extras` (`segments` per-limb fat/muscle %, `impedance_segments_ohm`, `bmr_kcal`, `protein_pct`, `skeletal_muscle_pct`, `subcutaneous_fat_pct`, `fat_mass_kg`, `fat_free_mass_kg`, `body_score`); without the vendor engine it still saves weight + raw impedance and notes why. Untrusted input (unknown-firmware scale, flaky connection) — sessions are buffered server-side, capped, and TTL-evicted. Returns `{state: "waiting"\|"reading"\|"final", ...}`; a `"final"` response includes `reading_id`, `weight_kg`, `impedance_ohm`, computed `metrics`, and persists the reading to `scale_readings`. | — |
| `GET /api/scale-readings?user=&start=&end=` | Locally-persisted scale readings for the window (never includes `raw_frames`). Backs the Scale Detail chart and the `get_scale_readings` agent tool. | last 90 days |
| `POST /api/weigh-in` (body: `user`, `weight_kg` + optional `timestamp`, `bmi`, `body_fat_pct`, `body_water_pct`, `muscle_mass_kg`, `bone_mass_kg`, `visceral_fat`, `metabolic_age`, `physique_rating`, `basal_met_kcal`, `reading_id`) | Uploads a body-composition entry to **Garmin Connect** via `garmin_upload.py`. `basal_met_kcal` is the BMR the Fitdays scan computes, sent as Garmin's `basal_met`. `physique_rating` is deliberately **never** filled from a scan: the vendor's `body_type` enum (0-8) tracks body fat (9.4% fat -> 2, 47-60% fat -> 8), whereas Garmin's 1-9 rating is a Tanita-style code where 9 means *very muscular* — so `body_type + 1` would record the fattest reading as the most muscular. `body_type` is surfaced in the scan readout for display only. Garmin also accepts `active_met` and `visceral_fat_mass`, which this scale does not report (its visceral figure is a rating, not a mass), so those stay unset rather than being synthesised, using the OAuth tokens the fetcher maintains in the user's `TOKEN_DIR` (token-only login; verifies token ownership against the user's email before uploading). `reading_id` (from a prior `/api/scale/frames` scan) marks that existing `scale_readings` row uploaded instead of creating a duplicate; omitted/`null` for a manual entry, which creates a new row. The reading flows back into `body_composition` on the next fetch. Form lives in the Journal tab ("Log a Weigh-in"). | — |

All endpoints share the `_resolve_range(start, end, default_days)` helper so omitting either bound falls back to "ending today, going back N days".

## Evidence-Tier System

Every rule in `knowledge/medical.py` carries an `evidence_tier` (A / B / C; D is reserved). The agent matches its output language to the tier so the user can see how strong each claim is. **Garmin data detects deviations from personal baselines — it does not diagnose.**

| Tier | Meaning | What the agent says |
|---|---|---|
| **A** | Meta-analysis / guideline / strong wearable-scale cohort | "Well-established in research." |
| **B** | Wearable-validated but context-dependent | "Observed in wearable studies; not diagnostic." |
| **C** | Plausible but mixed evidence — requires personal-log confirmation | "Plausible contributor — strongest if your own logs confirm it." |
| **D** | Reserved (experimental / preprint / company source). No rules currently use D — preprints were pruned in favour of peer-reviewed alternatives. | "Experimental — treat as a personal tracking hypothesis." |

Each rule also carries:
- `claim_strength` — `causal` / `strong_association` / `weak_association` / `hypothesis`
- `measurement_confidence` — `high` / `medium` / `low` (e.g., Garmin sleep-stage estimates are `medium`)
- `confounders` — list of other plausible explanations the agent should rank against the primary cause
- `requires_user_context` — `True` when the rule only fires if the user has logged the relevant behaviour

### Mandatory wording substitutions (enforced via `_evidence_tier_block` in `agent.py`)

| Don't say | Say instead |
|---|---|
| "You are getting ill" / "diagnose" | "Illness-like recovery strain pattern" |
| Garmin "stress" as mental stress | "Physiological / autonomic strain" |
| Absolute deep/REM clinical norms | "Device-estimated" / "personal trend vs your own baseline" |
| ACWR "injury prediction" | "Load-spike context signal" |
| SpO2 "sleep apnoea" | "Screening signal worth discussing with a clinician" |

### Multi-cause confounder layer

When two or more of RHR / HRV / respiration deviate together **in strain-indicating directions** (RHR↑, HRV↓, respiration↑ — an anomalously good recovery day never triggers it), `InsightScanner.scan_composite_strain()` (in `insights/proactive.py`) emits a single `multi_cause_recovery_strain` finding with ranked plausible contributors. User-logged behaviours from the last 48h outrank generic confounders. The agent presents this as a ranked list, never a single cause.

### Baseline reliability guard

When fewer than 21 days of HRV/RHR baseline data are available, findings are tagged `baseline_low_confidence=True` and the agent prepends "Low-confidence (sparse baseline):" to deviation findings.

## Notes

- Today's data is always marked `is_complete=False` — the agent is instructed not to compare cumulative metrics (steps, calories) for today against baselines
- The dashboard rebuilds the `daily_summaries` cache automatically (throttled to once per 60 s) so fresh fetcher data appears without restarting the web server
- On startup the agent rebuilds the full 90-day cache. `CacheBuilder` loads each raw table **once per date range** (`_load_range` → `_compose` per day → one `upsert_daily_summaries` transaction) rather than ~8 queries per day. Days with no data build an empty summary that `get_uncached_dates` treats as cached for an hour (otherwise every dashboard load rebuilt them). `update_baselines` skips the recompute + write when a content fingerprint of its 30-day input is unchanged.
- Chat turns are serialised per session (`SessionManager.try_begin_turn` / `end_turn`): a second message on the same session while a reply streams gets HTTP 409 (two tabs would otherwise interleave tool blocks in one history); a stuck claim expires after 5 min.
- Activity export elevation uses a 3 m hysteresis band (`sqlite_repo.elevation_gain_loss`) — summing raw sample diffs turned altitude jitter into phantom ascent.
- The medical knowledge base (`knowledge/medical.py`) contains **70 evidence-tier-graded insight rules** injected into the system prompt (covers sleep, lifestyle, recovery, training load, illness-like patterns, body composition, menstrual cycle, travel, environmental confounders (heat / air quality / pollen + Buekers 2023 systemic allergy + Cokorudy 2024 asthma-marker), activity dose + HRV-guided training + walking cadence + long-term RHR fitness trend, CGM/meal glucose physiology (Wyatt 2021, Berry 2020, Tsereteli 2022, Buffey 2022), and a meta-rule for multi-cause attribution)
- **Portable prompt** (`build_portable_prompt`) — used by the "Copy prompt" button. Serialises the full system context + data snapshot for pasting into any external LLM. Data is minified (no indent), floats rounded to 1 d.p., baselines null-stripped, zero lifestyle entries dropped, lifestyle compacted to `["Behavior: N"]` strings, daily summaries as a date-keyed dict with menstrual cycle fields merged inline, separate cycle array eliminated. It also embeds the per-session **workouts** in the window (type / name / km / min / avg+max HR / kcal — what the live agent would otherwise fetch via `get_activity_history`) and slow-moving **fitness markers** (VO2 max, fitness age, weight in kg, body fat %, looked back up to a year and kept as recent trend lines, since the latest reading may predate the snapshot window).
- **`get_daily_metrics` tool format** — returns `{"YYYY-MM-DD": {metrics...}}` (date-keyed dict, not array). Removes the repeated `"date"` field from every row and allows O(1) date lookup by the model.
- For menstruating users the agent's system prompt also gets a dynamic "Current Menstrual Cycle Context" block listing today's phase + day. The block frames cycle phase as a **confounder / context label**, not a single explanation, and reminds the model that luteal-phase RHR↑ / HRV↓ is normal physiology — confounded by sleep loss, alcohol, late training, heat, and travel before it should be attributed to phase.
- The user identity block is dynamic too — male users are explicitly told "this user does NOT have menstrual cycle data" so the model doesn't fabricate cycle interpretations
- **BST / non-UTC timezone note**: `daily_stats.date` uses noon-UTC of the requested date as its timestamp, so rows are always labelled with the correct local calendar day regardless of timezone offset
- **Sleep is keyed to the wake-up date**: the fetcher stamps each `sleep_summary` row with `sleepEndTimestampGMT` (wake time), so a record dated `X` is the night that *ended* on the morning of `X` — i.e. **last night's** sleep lives on **today's** date, not yesterday's. The agent's system rules + the "morning" scan prompt make this explicit and tell it to confirm today's entry actually has sleep fields before reporting "last night" (if it doesn't, the overnight hasn't synced from the watch yet — the model must say so rather than present an earlier night as last night's). `get_sleep_data` also tags every record with a `night_of` (`<prev>→<wake>`) span so the raw tool can't be misaligned either.
- **Cumulative metrics exclude today**: `analysis_tools._CUMULATIVE_METRICS` (steps, sedentarySeconds, stress %, …) are filtered to complete days in anomaly / trend / comparison paths — a partial day's running total otherwise reads as a huge negative z-score.
- **Unrecorded nights**: when a complete day has < 1 h of `sleepingSeconds` (watch off overnight), `CacheBuilder.build_daily_summary` drops both `sleepingSeconds` and `sedentarySeconds` — Garmin books the unrecorded night as ~21 h sedentary, which would inflate the baseline.
- **Journal activity window**: Garmin writes a status-0 row for every tracked behaviour every day, so "logged no" ≡ "didn't log". `compare_metric_with_behavior` and the dashboard's `behavior_impact` count a day in the *without* arm only if it is within ±3 days of any logged-present behaviour (`journal_active_dates`), so days after a user stops journaling don't bias comparisons. `evaluate_experiment` deliberately skips this gate (its protocol has off-days left unlogged). Scan context injects only FDR-significant behaviour impacts.
- **Rolling-baseline priming for short windows**: lifestyle analytics that z-score against a `rolling(30, min_periods=7)` baseline (`stress_resilience`, `illness_radar`, `inflammation_index`, `behavior_recovery_cost`) fetch ~35 days of history *before* the requested `start` (`_prime_start()` in `lifestyle_viz.py`), compute over the full series, then trim back to `[start, end]`. Without this, the 7-day preset only had enough rows for a valid baseline on its final day, so those charts collapsed to a single point.
