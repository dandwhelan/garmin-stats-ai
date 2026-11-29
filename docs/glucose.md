# Glucose (FreeStyle Libre) + Food + Garmin

Goal: combine CGM glucose, a food log and Garmin recovery data to answer
*what's my peak time of day?*, *which foods leave me sluggish?*, and *what
should I change and test next?*

Glucose is treated as a **personal trend**, never a diagnosis. The ranges used
(3.9–7.8 mmol/L, "time in tight range") describe typical non-diabetic
physiology; the sensor reads tissue fluid ~5–15 min behind blood, roughly
±10 % (worse when low).

## Getting readings in

| Route | When | Setup |
|---|---|---|
| **Juggluco** (Android, recommended) | Libre 2 | Install Juggluco, scan the sensor once with NFC; it then reads over Bluetooth every minute. Settings → *Web server* → enable (port 17580). Give the phone a fixed LAN IP and set `NIGHTSCOUT_URL=http://<phone-ip>:17580` in `users/<name>.env`. |
| **xDrip+** (Android) | Libre 1 (NFC-only) or Libre 2 | Enable its local web service, point `NIGHTSCOUT_URL` at it. With a Libre 1, scan at least every 8 h (the sensor only holds 8 h of 15-min history). |
| **Nightscout site** | Any uploader | `NIGHTSCOUT_URL=https://…` plus `NIGHTSCOUT_TOKEN` or `NIGHTSCOUT_API_SECRET`. |
| **LibreView CSV** | Official LibreLink app | libreview.com → Glucose History → *Download glucose data* → Journal tab → *Import Glucose*. Re-importing overlaps is safe. |

The fetcher pulls every cycle and resumes from the newest stored reading, so
time away from home Wi-Fi is backfilled once the phone is back (Juggluco
keeps its own history).

Notes on spare sensors: check the expiry date on the box. Scanning a sensor
with Juggluco stops LibreLink connecting to it — pick one app per sensor.

## Data quality (built in)

- **First 24 h of each sensor** — flagged and excluded from daily metrics.
- **Compression lows** — fast, deep, short overnight dips from lying on the
  sensor arm — flagged and excluded.
- **Coverage gate** — a day's metrics are reported only with ≥50 % sensor coverage.
- **Source dedupe** — a CSV point within 5 min of a 1-min Nightscout reading is dropped.

Pi setup and internals: [`handover-glucose.md`](handover-glucose.md). Agent/LLM handover + full to-do list: [`handover-glucose-llm.md`](handover-glucose-llm.md).

## Roadmap

1. **Glucose ingestion** ✅ — `glucose_readings`, Nightscout pull, CSV import,
   quality flags, daily metrics in `daily_summaries`, dashboard chart,
   `get_glucose_data` agent tool.
2. **Meal log** ✅ — photo → Claude vision macro estimate, Open Food Facts barcode
   lookup, one-tap staple meals. Per-meal response: peak rise, 2 h iAUC,
   time-to-peak, and the 2–4 h **post-meal dip** (Wyatt 2021, *Nat Metab* —
   predicts hunger / energy slumps). Unlogged-rise detection ("meal at 15:40?")
   and non-food rises labelled from Garmin activities (hard training) and the
   journal (alcohol, stress).
3. **Check-ins + analytics** ✅ — 2–3 h post-meal energy / focus / hunger / mood
   sliders (`checkins`, post-meal nudge banner, `get_checkins` tool). Food
   ranking only for foods eaten ≥3 times (responses to identical meals vary —
   Hall 2018; PREDICT). Same food at different times of day; last-meal-to-sleep
   gap vs overnight HR nadir / HRV (ties into `insights/overnight.py`);
   sluggishness link (dips vs energy ratings, Spearman r + BH-FDR); personal
   **peak-time-of-day** curve (`insights/peak_time.py`, `get_peak_time_of_day`
   tool, Overview chart) from energy ratings, glucose stability, Body Battery
   and stress by hour; 6 CGM KB rules + `InsightScanner.scan_glucose()` +
   portable prompt meals block + `GLUCOSE_UNITS` (`mmol` / `mgdl`).
4. **"What to test next" engine** ✅ — `insights/suggestions.py` +
   `GET /api/glucose/insights` + `get_meal_suggestions` tool. Ranks hypotheses
   by effect size × confidence × ease × sensor days left, with one-tap
   `POST /api/experiments/start` (`source='meals'`) protocols. 14-day sensor
   planner (repeat staples, standard test windows, or pre-sensor prep checklist
   in the Journal tab). Cycle-phase glucose context for menstruating users.
   Per-person regularised response model once ≥30 clean meals exist, plus
   `log_meal` chat write tool.

## Prior art reused / considered

- Juggluco, xDrip+, Nightscout — collection (reused via the Nightscout entries API).
- LibreView CSV export format — import.
- `cgmquantify` (Python) — glycaemic-variability formulas (MAGE etc.) for phase 3.
- Open Food Facts — barcode → macros for phase 2.
- ZOE, Levels, Lingo, Veri, January AI do glucose + food; none combine it with
  Garmin recovery data or n-of-1 statistics.
