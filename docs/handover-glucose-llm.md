# LLM Handover — Glucose (Libre CGM) + Food + Garmin

For an AI coding agent picking up this workstream cold. Read this **whole
file**, then `CLAUDE.md` (repo-wide conventions), then
[`handover-glucose.md`](handover-glucose.md) (the human-facing Pi setup +
internals) and [`glucose.md`](glucose.md) (the product roadmap).

---

## 0. TL;DR

- **Goal:** combine FreeStyle Libre glucose data, a food log, and the
  existing Garmin data so the app can tell the user (a) their peak time of
  day, (b) which foods leave them sluggish or feeling worse, and (c) **what
  to change and test next**.
- **Done (phases 1–4):** glucose ingestion with quality filtering, `GLUCOSE_UNITS` (`mmol`/`mgdl`), meal log (photo / barcode / staples / `log_meal` chat tool), per-meal glucose responses + time-of-day splits + sluggishness link, energy/focus/hunger/mood check-ins with post-meal nudge, Peak Time of Day curve, late-dinner vs sleep analysis, ranked "What to test next" hypotheses with one-tap `POST /api/experiments/start` (`source='meals'`), 14-day sensor planner / prep checklist, cycle-phase glucose context, per-user response model, 6 CGM KB rules (70 total), `InsightScanner.scan_glucose()`, portable-prompt meal snapshot, 6 agent tools (41 total), Dashboard + Journal UI, and docs.
- **Where it lives:** branch `ccr-41f0f8c2-0gtqri`, **PR #85**
  (`dandwhelan/garmin-stats-ai`). It's a draft; **not merged.** Only the user merges.
- **Next:** see §7. Real-data shakedown on the Pi (Phase 2.9: Juggluco / Libre sensor live data, compression-low tuning, live photo estimate) and remaining polish items (T-1, T-2, T-4..T-7).
- **Live verifications completed:** Open Food Facts barcode lookup (R8) verified live; `activity_summary.time` confirmed UTC on Pi (R11 / T-8). Juggluco, a real LibreView export, and live Claude vision remain to be verified with real hardware/data (see §6).

---

## 1. The user and how to work with them

- **Owner:** Dan (repo `dandwhelan/garmin-stats-ai`). A second user, Helen,
  runs on the same Pi (multi-user mode; Helen's env owns the web server).
- **Style preferences** (from the user's settings): keep explanations
  **brief and to the point**, **offer options**, and **work autonomously**
  once a task is agreed. End a turn with a short A/B/C list of next steps.
- **Hardware:** an Android phone, plus spare **Libre sensors left over from
  a ZOE test**. The user reports they "seem NFC-style". They're most likely
  Libre 2 (NFC to start, then Bluetooth), possibly Libre 1 (NFC only). This
  hasn't been confirmed; the box label decides. The sensors may be past
  their expiry date.
- The app runs on a **Raspberry Pi 5** at `/home/dan/garmin-data` (venv
  `.venv`), started by cron via `scripts/run-user.sh`, and the dashboard is
  at `http://pi5:8081`. There's also an MCP server per user under systemd.
- **Git rules for this repo/session:** develop on the designated branch,
  open **draft** PRs, never merge, never force-push, and add the commit
  trailers given by the harness. Don't put model names in commits or PRs.

---

## 2. Current state

| Item | State |
|---|---|
| Branch | `ccr-41f0f8c2-0gtqri` (3 commits on top of `main` @ `067d5c6`) |
| PR | #85, draft, title "Libre CGM glucose ingestion + meal log with per-meal glucose response" |
| CI | `.github/workflows/tests.yml`: pytest on 3.11 and 3.12, green on head `9938bf8` |
| Tests | `garmin-insights/tests/test_glucose.py` (24), `test_meals.py` (18); full suite passes |
| Commits | `43c7542` phase 1 · `6a1f5ec` lifestyle-cache thread-safety fix (an unrelated intermittent CI failure) · `9938bf8` phase 2 + Pi handover doc |
| After this doc | `docs/handover-glucose-llm.md` (this file) and `scripts/dev/glucose_demo.py` |

If the PR has been merged by the time you read this, follow the harness
rules: restart the branch from the latest `main` and open a **new** PR.

---

## 3. Architecture

```
Libre 2 ─BLE→ Juggluco (Android) ─HTTP /api/v1/entries.json→ garmin_fetch loop (every 5 min)
                                                              └ garmin_grafana/glucose_fetch.py
LibreView CSV ─→ POST /api/glucose/import ────────────────────→ glucose_readings  (mg/dL, UTC)
Journal "Log a Meal" (manual / photo / barcode / staple) ─────→ meals             (local wall-clock)

insights/glucose.py : load → dedupe → flag_quality → day_metrics / summary / intraday_series
insights/meals.py   : get_meals → meal_response (per meal) → food_summary, unlogged_rises
          │
          ├→ db/cache.py CacheBuilder._load_range/_compose → daily_summaries (glucose_*, meals_*)
          ├→ tools/query_tools.py  get_glucose_data, get_meal_responses  (agent + MCP)
          └→ web/app.py  /api/glucose, /api/glucose/import, /api/meals*, → static/app.js
```

### 3.1 Files added or changed

| File | What it does / what changed |
|---|---|
| `garmin-grafana/src/garmin_grafana/glucose_fetch.py` | **New.** Nightscout-style pull. `entries_url()`, `parse_entries()` (keeps SGV 40–500 mg/dL; reads `date` ms or `dateString`), `fetch_entries()` (sends `count` + `find[date][$gte]`, then filters client-side too), `upsert()`, `fetch_from_env()` (no-op without `NIGHTSCOUT_URL`; resumes from `MAX(time)` minus 30 min; first run goes back `GLUCOSE_BACKFILL_DAYS`). Keeps its own copy of the DDL, because the two packages don't import each other. |
| `garmin-grafana/src/garmin_grafana/garmin_fetch.py` | Calls `glucose_fetch.fetch_from_env()` at the end of each bulk cycle, next to the environment / HA fetches. Failures are non-fatal. |
| `garmin-insights/src/garmin_insights/insights/glucose.py` | **New.** `SCHEMA_SQL`, `upsert_readings`, `load_readings` (dedupe: one reading per minute, preferring `nightscout`; a CSV point within 5 min of a Nightscout point is dropped), `parse_libreview_csv` (+ `GlucoseImportError`), `flag_quality` (sessions / `early_sensor` / `compression_low`), `day_metrics`, `daily_metrics`, `load_flagged` (loads 15 extra days before the window so session starts are correct), `intraday_series` (resamples to 5 / 15 / 60 min), `summary`. Reuses `_system_zone` / `_to_local_naive` from `insights/overnight.py` (DST-aware). |
| `garmin-insights/src/garmin_insights/insights/meals.py` | **New.** `SCHEMA_SQL`, `save_meal` / `get_meal` / `get_meals` / `delete_meal`, `recent_staples`, `daily_meal_metrics`, `lookup_barcode` (Open Food Facts v2), `estimate_from_photo` (Claude vision with a forced tool `record_meal_estimate`), `meal_response`, `analyse`, `food_summary`, `unlogged_rises` (5-min resample + `searchsorted`, linear time), `_activity_windows` (reads `activity_summary.time` as GMT). |
| `garmin-insights/src/garmin_insights/db/memory.py` | `_SCHEMA_SQL` now has `GLUCOSE_SCHEMA_SQL + MEALS_SCHEMA_SQL` appended. |
| `garmin-insights/src/garmin_insights/db/cache.py` | `_load_range` loads `glucose_daily_metrics` and `daily_meal_metrics`; `_compose` merges the keys listed in `GLUCOSE_SUMMARY_KEYS` plus the meal metrics. `_BASELINE_METRICS` gains `glucose_mean_mmol`, `glucose_cv_pct`, `glucose_overnight_mmol`. |
| `garmin-insights/src/garmin_insights/tools/query_tools.py` | `get_glucose_data` (36th tool) and `get_meal_responses` (37th), with handlers and schemas. The tool-list cache marker stays on the last definition. |
| `garmin-insights/src/garmin_insights/agent.py` | One new `_SYSTEM_PROMPT` bullet, "Glucose (CGM)": mmol/L, personal trend only, no diabetes wording, no single-meal verdicts, use dips to explain slumps. |
| `garmin-insights/src/garmin_insights/web/app.py` | `GlucoseImportRequest`, `MealRequest`, `MealEstimateRequest`; `_rebuild_days()`; endpoints `GET /api/glucose`, `POST /api/glucose/import`, `GET/POST /api/meals`, `DELETE /api/meals/{id}`, `POST /api/meals/estimate`, `GET /api/meals/barcode/{code}`. |
| `garmin-insights/src/garmin_insights/web/lifestyle_viz.py` | `_load_lock` around `_load_cache`. This fixed an intermittent "OrderedDict mutated during iteration" from `/api/lifestyle`'s parallel analytics. Unrelated to glucose, but it was blocking CI. |
| `web/static/index.html` | Sections `#glucose-section` and `#meal-response-section`; Journal `#meal-form` and `#glucose-import`. |
| `web/static/app.js` | `loadGlucose` (fetches `/api/glucose` and `/api/meals` in parallel), `renderGlucose` (meal ▼ markers, excluded-point dataset, tight-range band), `renderMealResponses`, the meal-form functions (`loadMealLog`, `saveMeal`, `_shrinkImage`, `estimateMealPhoto`, `lookupMealBarcode`, `scanBarcodePhoto`, `initMealForm`), `importGlucoseCsv`. Both sections are registered in `CHART_CATEGORIES` under **fitness**. |
| `web/static/style.css` | `.glucose-*`, `.meal-*`, `.resp-chip` styles, tokens only. |
| `users/*.env.example` | A commented `NIGHTSCOUT_*` / `GLUCOSE_BACKFILL_DAYS` block. |
| `CLAUDE.md` | Key-files rows, env vars, tables, endpoints, tool count 37. |
| `docs/glucose.md` | Plan + roadmap (phase 2 marked ✅). |
| `docs/handover-glucose.md` | Human handover: Pi setup, daily use, internals, tuning, troubleshooting. |
| `scripts/dev/glucose_demo.py` | Offline demo server with synthetic glucose and meals (see §5). |

### 3.2 Tables

```sql
glucose_readings(time TEXT /*UTC ...Z*/, source TEXT /*nightscout|libreview_csv*/, mg_dl REAL,
                 trend TEXT, device TEXT, sensor_id TEXT, record_type TEXT /*cgm|historic|scan*/,
                 PRIMARY KEY(time, source))
meals(id INTEGER PK, eaten_at TEXT /*local YYYY-MM-DDTHH:MM*/, date TEXT, description TEXT,
      carbs_g, sugar_g, protein_g, fat_g, fibre_g, kcal REAL, tags TEXT /*comma list*/,
      source TEXT /*manual|photo|barcode|repeat*/, estimate_json TEXT, created_at TEXT)
```

### 3.3 Keys added to `daily_summaries`

`glucose_mean_mmol, glucose_sd_mmol, glucose_cv_pct, glucose_tir_pct,
glucose_above_pct, glucose_below_pct, glucose_min_mmol, glucose_max_mmol,
glucose_overnight_mmol, glucose_fasting_mmol, glucose_coverage_pct`, plus
`meals_logged, meal_carbs_g, first_meal_hour, last_meal_hour` (decimal local
hours).

Two quirks:
- Only `SUMMARY_KEYS` are merged. `glucose_readings`,
  `glucose_compression_lows` and `glucose_early_sensor` stay out of the
  summaries.
- `last_meal_hour` sits on the date the meal was eaten. Sleep is keyed to the
  **wake** date, so dinner on day D pairs with the `sleep_summary` row dated
  D+1.

### 3.4 Key thresholds (all module-level constants)

| Constant | Value | File |
|---|---|---|
| `TIGHT_LOW_MMOL` / `TIGHT_HIGH_MMOL` | 3.9 / 7.8 | glucose.py |
| `EARLY_SENSOR_HOURS` | 24 | glucose.py |
| `_SWAP_MIN_GAP_MIN` / `_SWAP_MIN_SESSION_DAYS` / `_NEW_SESSION_GAP_H` | 55 / 13 / 24 | glucose.py |
| `_COMPRESSION_HOURS` / `_DROP_MMOL` / `_MIN_RATE` / `_MAX_MIN` / `_RECOVER_MMOL` | (22, 8) / 1.5 / 0.04 per min / 120 / 0.6 | glucose.py |
| `MIN_DAY_COVERAGE_PCT` | 50 | glucose.py |
| `_BASELINE_MIN` / `_PEAK_WINDOW_MIN` / `_DIP_WINDOW` | 30 / 120 / (120, 240) | meals.py |
| `_MIN_WINDOW_COVERAGE` / `_DIP_MIN_MMOL` / `RELIABLE_SERVINGS` | 0.6 / 0.3 / 3 | meals.py |
| `_UNLOGGED_RISE_MMOL` / `_WITHIN_MIN` / `_MEAL_GAP_MIN` / `_HOURS` | 2.0 / 60 / 60 / (6, 23) | meals.py |

---

## 4. Design decisions (and why). Don't undo these without a reason.

1. **Store mg/dL + UTC, show mmol/L + local time.** mg/dL is Nightscout's
   native unit and UTC is unambiguous. The user is in the UK, so everything
   user-facing (and the agent) uses mmol/L. There is **no units setting
   yet** (see §7, P3-9).
2. **Pull from the phone, not push to the Pi.** Juggluco and xDrip+ already
   serve a Nightscout API, and Juggluco keeps its history, so a pull
   backfills on its own after the phone has been away from home. A push
   receiver would need an authenticated public write endpoint.
3. **Artefacts are flagged, not deleted.** The raw data stays and the chart
   shows excluded points in grey. Metrics, responses and baselines use only
   clean readings.
4. **Meals use local wall-clock time.** That's how people log meals. Glucose
   is converted to local time with the DST-aware helper before comparing.
5. **Single-meal responses are never verdicts.** A food is `reliable` only
   from 3 clean servings, because responses to identical meals vary a lot
   (Hall 2018; Berry 2020). Responses flagged `overlap` or `exercise` are
   kept out of the food ranking.
6. **The photo estimate is never auto-saved.** It fills the form; the user
   corrects it and saves. It uses a forced tool call for structured output
   and passes no `thinking` param (forced `tool_choice` doesn't combine with
   extended thinking). The raw estimate is kept in `estimate_json`.
7. **Unlogged-rise detection excludes activities**, because hard training
   raises glucose too.
8. **Wording follows the repo's evidence-tier ethos:** "personal trend",
   never diabetes or prediabetes; the 3.9–7.8 band is described as typical
   non-diabetic physiology.
9. **Zero new Python dependencies.** `requests`, `pandas` and `numpy` were
   already present. The `np.trapezoid` → `np.trapz` fallback is there for
   numpy < 2.

---

## 5. How to develop and verify

### 5.1 Setup in a fresh container

```bash
pip install -e "garmin-insights[dev]"
pip install --no-deps -e garmin-grafana     # full install fails building fitparse in some sandboxes
pip install python-dotenv pytz              # garmin-grafana deps skipped by --no-deps
cd garmin-insights && python -m pytest -q   # all should pass
```

### 5.2 Test conventions

- The whole suite runs in UTC whatever the machine's zone: `conftest.py`
  pins it in `pytest_configure` and an autouse `_utc_zone` fixture resets it
  around every test. To test another zone, take the `set_tz` fixture and call
  `set_tz("Europe/London")`: it sets `$TZ`, calls `time.tzset()` (without it
  `datetime.astimezone()` keeps the old zone) and clears the `lru_cache`d
  `overnight._system_zone()`. Don't set `TZ` by hand.
- Use `api_client` / `sample_settings` from `tests/conftest.py` for API and
  cache tests. The stub agent has no `_client`, so inject a fake with
  `.messages.create()` for estimate tests (see `test_meals.py::_FakeClient`).
- Network calls (Open Food Facts, Nightscout) are monkeypatched; there are
  no live calls in tests.

### 5.3 Verifying the UI

```bash
cd garmin-insights && python ../scripts/dev/glucose_demo.py   # http://127.0.0.1:8099
```

In this cloud sandbox the CDNs (`cdn.jsdelivr.net`, `unpkg.com`) are
**blocked**, so the page loads without Chart.js. To get around it, fetch the
libraries from npm and route the requests in Playwright:

```bash
mkdir cdn && cd cdn && npm pack chart.js@4.4.0 marked@9.1.6 dompurify@3.1.6 leaflet@1.9.4
for f in *.tgz; do mkdir -p "${f%.tgz}" && tar -xzf "$f" -C "${f%.tgz}"; done
```

```js
await page.route(/(jsdelivr|unpkg)/, r => {
  const u = r.request().url();
  const map = { 'chart.umd': 'chart.js-4.4.0/package/dist/chart.umd.js',
                'marked.min': 'marked-9.1.6/package/marked.min.js',
                'purify.min': 'dompurify-3.1.6/package/dist/purify.min.js',
                'leaflet.js': 'leaflet-1.9.4/package/dist/leaflet.js' };
  const k = Object.keys(map).find(k => u.includes(k));
  return k ? r.fulfill({ path: 'cdn/' + map[k], contentType: 'application/javascript' })
           : r.fulfill({ body: '', contentType: 'text/css' });
});
// Category groups may be collapsed: remove the 'collapsed' class from .chart-group, then
// screenshot #glucose-section, #meal-response-section and (Journal tab) #meal-form.
```

The scripts are pinned by SRI `integrity` hashes, so the stubbed files must be
exactly the versions `index.html` names (a different version is blocked and the
page loads without it). The leaflet CSS integrity error that appears in the
console comes from the empty CSS body above and is harmless.

### 5.4 Repo conventions you must keep

- Write every chart colour in `app.js` as `tc('#hex')`, never a bare literal.
  CSS uses tokens only.
- A new dashboard section must be added to `CHART_CATEGORIES` by element id,
  or it falls into "More".
- A new agent tool needs a handler method plus a schema in
  `get_all_tools_anthropic()`. MCP picks it up automatically. A **write**
  tool must be hidden by `mcp_server.filter_tool_defs` unless `--allow-writes`
  is passed (check the write-tool list there).
- Update `CLAUDE.md` (key files, tables, endpoints, tool count) in the same
  PR as any change to those things.
- A UI string that the zh-CN catalog (PR #83) can't translate because it's
  built from numbers should follow the bilingual-renderer pattern from
  commit `0ef4705`. **The glucose and meal UI is English-only right now**
  (see §7, T-4).

---

## 6. Known gaps and unverified assumptions (the risk list)

| # | Risk | How to check / fix |
|---|---|---|
| R1 | **Juggluco endpoint path/format unverified.** The code assumes `GET /api/v1/entries.json` on port 17580 returning `[{sgv, date, direction, device}]`. | On the Pi: `curl "http://<phone>:17580/api/v1/entries.json?count=3"`. If the path differs, `NIGHTSCOUT_URL` can hold a full `.json` URL. |
| R2 | **xDrip+ web-service port/path unverified** (needed for Libre 1). | Check xDrip+ docs or settings; the same URL override applies. |
| R3 | **Sensor model unconfirmed** (Libre 1 vs 2) and expiry unknown. | Ask the user to read the box. |
| R4 | **Serial number probably absent from the Nightscout feed**, so sensor-swap detection relies on the gap rule. | After the first swap, check `summary()["sensors"]`. If it's wrong, consider Juggluco's sensor endpoint, or a manual "new sensor" button that writes a session marker. |
| R5 | **Compression-low thresholds are literature-plausible guesses**, never tuned on real nights. | Inspect grey dips after 3–5 nights; tune the `_COMPRESSION_*` constants; add a regression test from real data. |
| R6 | **LibreView CSV parsing was tested only on hand-written samples** (UK and US layouts). Real exports can have extra header lines or locale separators. | Import a real file; extend `parse_libreview_csv` and add a fixture from it with values anonymised. |
| R7 | **Photo estimate never called live.** Model id comes from `CLAUDE_MODEL`; image limits are 5 MB, jpeg/png/webp/gif. | Do one real call. Confirm the forced tool works on the configured model and check the latency on the Pi. |
| R8 | ✅ **Open Food Facts live verified.** `lookup_barcode` verified against live `world.openfoodfacts.org` v2 API. | Keep an eye on rate limits / field changes; regression tests cover mocked payloads. |
| R9 | **`BarcodeDetector` may need a secure context.** The dashboard is plain `http://pi5:8081`. | If the Scan button never appears on the phone, the typed-digits fallback still works. Tailscale-serve HTTPS (already used for Web Bluetooth) also fixes it. |
| R10 | **The glucose chart uses a category x-axis,** so time gaps aren't drawn to scale. Meal markers snap to the next plotted point and are approximate for windows over 30 days (hourly buckets). | Move to a time scale (needs a Chart.js date adapter from an allowed CDN) or insert null points at gaps. |
| R11 | ✅ **`activity_summary.time` verified UTC on Pi.** Matches `meals._activity_windows` GMT/UTC handling (T-8 closed). | No change needed. |
| R12 | **Response timing assumes `eaten_at` is when eating started.** Late logging moves the baseline window onto the rise. | Phase 2.5: snap the meal to the detected rise onset when it is within ±30 min, or warn when the peak is under 10 min after the logged time. |
| R13 | ✅ **Glucose KB rules + `InsightScanner.scan_glucose()` implemented** (P3-6 / P3-7; 70 total KB rules). | Tune thresholds against real sensor data during shakedown. |
| R14 | ✅ **Portable prompt embeds recent meals & food summary** (P3-8). | Keep compact within prompt budget. |
| R15 | **A single-process web server** runs the photo-estimate call in the default executor; a slow API call takes a thread. | Fine at this scale; note it if adding more blocking calls. |

---

## 7. To-do list (priority order)

Each item has its acceptance criteria. Mark items done in `docs/glucose.md`
and update `CLAUDE.md` as you go.

### Phase 2.9: real-data shakedown (do first, with the user)
- **S-1** The user follows `handover-glucose.md` §2 on the Pi. Collect: the
  `curl` output from the phone, the `dan-fetch.log` lines, and
  `SELECT COUNT(*), MIN(time), MAX(time) FROM glucose_readings`.
  *Done when readings land every fetch cycle.*
- **S-2** Fix whatever R1, R2, R6 and R8 reveal, and add a regression test
  for each fix.
- **S-3** After 3–5 nights, tune the compression-low rule against real dips
  (R5) and confirm the sensor count after a swap (R4).
- **S-4** Do one live photo estimate and one barcode look-up from the phone
  (R7, R8, R9).

### Phase 3: check-ins and analytics ✅
- **P3-1 Energy check-ins.** ✅ Implemented (`insights/checkins.py`, `checkins` table, Journal widget + post-meal nudge banner, `GET/POST /api/checkins`, `DELETE /api/checkins/{id}`, `daily_summaries` keys `checkin_energy_mean` / `afternoon_energy`, `get_checkins` tool).
- **P3-2 Sluggishness link.** ✅ Implemented (meals attached to 90–240 min check-ins, Spearman r + BH-FDR via `stats_utils`, foods ranked by post-meal energy in `meals.analyse` and Meal Responses `#meal-sluggishness`).
- **P3-3 Peak-time-of-day curve.** ✅ Implemented (`insights/peak_time.py`, `GET /api/peak-time`, `get_peak_time_of_day` tool, Overview `#peak-time-section` chart with 95% CI band + peak/slump badges).
- **P3-4 Same food at different times of day.** ✅ Implemented (`food_summary` breakfast/lunch/dinner splits + `time_of_day_delta`, overall `time_of_day` summary + `#meal-tod` sub-block).
- **P3-5 Late meals and sleep.** ✅ Implemented (dinner→sleep gap paired with next-night `sleep_summary` & `overnight_cache`, surfaced in `GET /api/glucose/insights` and `#meal-late-sleep`).
- **P3-6 KB rules.** ✅ Implemented (6 evidence-tier glucose rules added to `knowledge/medical.py`, bringing total from 64 → 70).
- **P3-7 Scanner findings.** ✅ Implemented (`InsightScanner.scan_glucose()`).
- **P3-8 Portable prompt.** ✅ Implemented (recent meals + food medians embedded in `build_portable_prompt`).
- **P3-9 Units setting.** ✅ Implemented (`GLUCOSE_UNITS=mmol|mgdl` per user; API & UI respect `units`).

### Phase 4: "What to test next" engine ✅
- **P4-1 Hypothesis generator.** ✅ Implemented (`insights/suggestions.py`, `GET /api/glucose/insights`, `get_meal_suggestions` tool, `#meal-suggestions` cards).
- **P4-2 One-tap experiment.** ✅ Implemented (`POST /api/experiments/start`, `source='meals'` behaviour resolver, live "Start experiment" buttons on suggestion cards).
- **P4-3 Sensor planner.** ✅ Implemented (14-day schedule + staples to repeat + pre-sensor prep checklist in `GET /api/glucose/insights` and Journal `#sensor-plan-panel`).
- **P4-4 Per-user response model.** ✅ Implemented (regularised regression once ≥30 clean responses exist; status surfaced in `GET /api/glucose/insights`).
- **P4-5 Cycle-phase context.** ✅ Implemented (female users only; per-phase glucose & follicular-vs-luteal context in `GET /api/glucose/insights` and `#glucose-cycle`).

### Tech debt / polish
- **T-1** Time-scale glucose chart (R10).
- **T-2** Snap meals to rise onset, or warn about late logging (R12).
- **T-3** ✅ Agent write tool `log_meal` implemented (hidden from MCP unless `--allow-writes`).
- **T-4** zh-CN strings for the new UI, using the `0ef4705` pattern, once PR #83's catalog lands.
- **T-5** Show a meal photo thumbnail. Photos aren't stored today; storing them would need a size cap and a cleanup policy.
- **T-6** Handle LibreView export variants as they turn up (R6).
- **T-7** A "new sensor applied" button that writes an explicit session boundary (R4).
- **T-8** ✅ Confirmed `activity_summary.time` is UTC on the Pi (R11).

---

## 8. Ops cheat-sheet (the Pi)

```bash
cd /home/dan/garmin-data && git pull && .venv/bin/pip install -e garmin-grafana -e garmin-insights
pkill -f garmin_grafana.garmin_fetch; pkill -f "garmin-insights web"
bash scripts/run-dan.sh; bash scripts/run-helen.sh
sudo systemctl restart garmin-insights-mcp@dan garmin-insights-mcp@helen
tail -f logs/dan-fetch.log | grep -i glucose
```

The env vars per user are `NIGHTSCOUT_URL`, `NIGHTSCOUT_API_SECRET` or
`NIGHTSCOUT_TOKEN` (optional), and `GLUCOSE_BACKFILL_DAYS`. The photo
estimate uses the existing `ANTHROPIC_API_KEY` and `CLAUDE_MODEL`. Full
steps and troubleshooting are in `handover-glucose.md`.

## 9. Research references used

- Wyatt P. et al. 2021, *Nature Metabolism*: post-meal glucose dips predict
  hunger and energy intake (PREDICT 2).
- Berry S. et al. 2020, *Nature Medicine*: large person-to-person variation
  in meal responses (PREDICT 1).
- Zeevi D. et al. 2015, *Cell*: personalised glycaemic responses.
- Hall H. et al. 2018, *PLoS Biology*: "glucotypes"; variability in people
  without diabetes.
- Tsereteli N. et al. 2022, *Diabetologia*: sleep and next-day glucose
  response.
- Buffey A. et al. 2022, *Sports Medicine*: light walking after meals
  lowers glucose.
- Battelino T. et al. 2023 consensus / Shah V. et al. 2019: CGM metrics and
  normative non-diabetic ranges (time in tight range 3.9–7.8).

Verify any citation before putting it into the KB. The KB requires exact
author / year / journal.
