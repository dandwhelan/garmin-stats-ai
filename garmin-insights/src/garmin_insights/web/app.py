"""FastAPI web server — dashboard, per-session chat, and AI scans.

Multi-user aware: each request specifies a `user` parameter selecting which
user's database to query. Agent and visualization service instances are
pooled per-user inside UserContext.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import time
from typing import Any
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import AsyncGenerator

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from pydantic import BaseModel

from garmin_insights.config import get_settings
from garmin_insights.scales.base import parse_hex_frames
from garmin_insights.scales.composition import compute_body_composition
from garmin_insights.scales.registry import descriptors as scale_descriptors
from garmin_insights.scales.registry import get_adapter as get_scale_adapter
from garmin_insights.web.sessions import SessionManager
from garmin_insights.web.user_context import UserBundle, UserContext

logger = logging.getLogger(__name__)

_STATIC_DIR = Path(__file__).parent / "static"

_users: UserContext | None = None
_sessions: SessionManager | None = None

# Throttle the dashboard cache rebuild to at most once per 60 s PER USER so
# the UI always reflects fresh fetcher data without hammering SQLite on every
# poll. Keyed by user id — a single shared timestamp would let one user's
# poll reset the clock and starve the other user's refresh indefinitely.
_last_cache_refresh: dict[str, datetime] = {}
_CACHE_REFRESH_INTERVAL = timedelta(seconds=60)

# In-memory buffer of in-progress Bluetooth-scale sessions, keyed by
# (user, session_id). The browser is a dumb BLE pipe that POSTs every notify
# frame it sees as it sees them — the server folds them into a running
# reading. This is untrusted browser input (an unknown-firmware scale, a
# flaky BLE connection, a stuck tab), so every dimension is bounded rather
# than left to grow: frames per session, live sessions, and time alive.
_scale_sessions: dict[tuple[str, str], dict[str, Any]] = {}
_SCALE_SESSION_MAX_FRAMES = 2000
_SCALE_SESSION_MAX_LIVE = 32
_SCALE_SESSION_TTL = timedelta(minutes=10)
_SCALE_FRAMES_PER_REQUEST_MAX = 200


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _users, _sessions
    settings = get_settings()
    _users = UserContext(settings)
    _sessions = SessionManager(ttl_seconds=3600, max_sessions=200)
    logger.info("Configured users: %s", _users.user_ids)
    # Eagerly warm up the first user so the dashboard isn't cold on first load
    if _users.user_ids:
        try:
            _users.get(_users.user_ids[0])
        except Exception as e:
            logger.warning("Failed to warm up first user: %s", e)
    yield
    if _users:
        logger.info("Closing user agents...")
        _users.close()


def _scrub_nan(obj: Any) -> Any:
    """Recursively replace NaN/Inf floats with None and coerce NumPy scalars
    to native Python types so FastAPI's jsonable_encoder / json.dumps never fail.

    pandas/numpy surface missing numeric cells as NaN and counts as numpy.int64;
    applied globally so individual endpoints don't each need to sanitise payloads.
    """
    if isinstance(obj, bool):
        return obj
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return None
        return obj
    if hasattr(obj, "item") and type(obj).__module__ == "numpy":
        return _scrub_nan(obj.item())
    if isinstance(obj, dict):
        return {k: _scrub_nan(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub_nan(v) for v in obj]
    if isinstance(obj, tuple):
        return tuple(_scrub_nan(v) for v in obj)
    return obj


class SafeJSONResponse(JSONResponse):
    def render(self, content: Any) -> bytes:
        return super().render(_scrub_nan(content))


app = FastAPI(
    title="Garmin Health Insights",
    description="Personal health analytics dashboard with AI chat",
    lifespan=lifespan,
    default_response_class=SafeJSONResponse,
)
# Compress API JSON and static assets (~600 KB of HTML/JS/CSS went out raw).
# Starlette skips text/event-stream, so chat streaming is unaffected.
app.add_middleware(GZipMiddleware, minimum_size=1024)


class _VersionedStaticFiles(StaticFiles):
    """Static files; a request carrying ``?v=`` is cached for a year.

    index.html's asset URLs carry a hash of each file's contents (see
    ``_render_index``), so any edit changes the URL and a long cache can never
    serve stale code. Unversioned requests keep the default revalidation.
    """

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if response.status_code == 200 and b"v=" in scope.get("query_string", b""):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


app.mount("/static", _VersionedStaticFiles(directory=str(_STATIC_DIR)), name="static")


# ------------------------------------------------------------------
# Request models
# ------------------------------------------------------------------

class ChatRequest(BaseModel):
    message: str
    session_id: str | None = None
    user: str = "default"


class ResetRequest(BaseModel):
    session_id: str


class ScanRequest(BaseModel):
    focus: str = "general"
    start_date: str | None = None
    end_date: str | None = None
    user: str = "default"


class PromptRequest(BaseModel):
    user: str = "default"
    message: str | None = None
    focus: str | None = None
    start_date: str | None = None
    end_date: str | None = None


class GlucoseImportRequest(BaseModel):
    user: str = "default"
    csv: str


# A LibreView export is ~100 KB per sensor; this allows years of history.
_GLUCOSE_IMPORT_MAX_CHARS = 20_000_000


class MealRequest(BaseModel):
    user: str = "default"
    id: int | None = None
    eaten_at: str
    description: str
    carbs_g: float | None = None
    sugar_g: float | None = None
    protein_g: float | None = None
    fat_g: float | None = None
    fibre_g: float | None = None
    kcal: float | None = None
    tags: list[str] | None = None
    servings: float = 1
    source: str = "manual"
    estimate: dict | None = None


class MealTextEstimateRequest(BaseModel):
    user: str = "default"
    description: str


class MealImage(BaseModel):
    image_b64: str
    media_type: str = "image/jpeg"


class MealEstimateRequest(BaseModel):
    user: str = "default"
    image_b64: str | None = None
    media_type: str = "image/jpeg"
    images: list[MealImage] | None = None
    note: str = ""


class CheckinRequest(BaseModel):
    user: str = "default"
    id: int | None = None
    checked_at: str
    energy: int
    focus: int | None = None
    hunger: int | None = None
    mood: int | None = None
    note: str | None = None


class SupplementsRequest(BaseModel):
    user: str = "default"
    names: list[str]
    taken_at: str


class ExperimentStartRequest(BaseModel):
    user: str = "default"
    name: str
    hypothesis: str
    behavior: str
    metric: str
    expected_direction: str = "increase"
    lag_days: int = 1
    min_days_per_arm: int = 5
    source: str = "meals"


class NoteRequest(BaseModel):
    user: str = "default"
    date: str
    note: str = ""


class WeighInRequest(BaseModel):
    """Manual body-composition entry uploaded to Garmin Connect."""
    user: str = "default"
    # ISO local datetime (e.g. "2026-07-10T08:15"); defaults to now.
    timestamp: str | None = None
    weight_kg: float
    body_fat_pct: float | None = None
    body_water_pct: float | None = None
    muscle_mass_kg: float | None = None
    bone_mass_kg: float | None = None
    visceral_fat: float | None = None
    metabolic_age: float | None = None
    physique_rating: float | None = None
    bmi: float | None = None
    # Basal metabolic rate. Garmin stores it as `basal_met`; the Fitdays
    # scan supplies it, a manual entry usually will not.
    basal_met_kcal: float | None = None
    # Id of a scale_readings row already saved by /api/scale/frames — set
    # when this weigh-in originated from a Bluetooth scan, so we mark that
    # row uploaded instead of creating a duplicate local reading.
    reading_id: int | None = None


class ScaleFramesRequest(BaseModel):
    """One batch of raw BLE notification frames from the browser's scan."""
    user: str = "default"
    session_id: str
    adapter: str
    frames: list[str]
    # The Journal form's scan profile. Only used when the user's env has no
    # HEIGHT_CM / BIRTH_DATE / BIOLOGICAL_SEX — without a height the scale is
    # never sent the handshake and just sits there.
    height_cm: float | None = None
    age: int | None = None
    sex: str | None = None


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------

async def _require_user(user: str) -> UserBundle:
    if _users is None:
        raise HTTPException(status_code=503, detail="Server not initialised")
    if not _users.has_user(user):
        raise HTTPException(
            status_code=404,
            detail=f"Unknown user '{user}'. Configured users: {_users.user_ids}",
        )
    try:
        # A cold bundle runs a 90-day cache rebuild; off the event loop so it
        # can't stall every other request (incl. other users) meanwhile.
        return await asyncio.get_running_loop().run_in_executor(None, _users.get, user)
    except Exception as e:
        logger.exception("Failed to load user bundle")
        raise HTTPException(status_code=500, detail=f"Failed to load user: {e}")


# Widest window any endpoint may serve. Bounds the work a single request can
# trigger — the dashboard feeds this range into build_range, which constructs
# every missing day, so an unchecked multi-year (or malformed) span meant
# thousands of per-day cache builds from one request.
MAX_RANGE_DAYS = 366


def _resolve_range(start: str | None, end: str | None, default_days: int = 30) -> tuple[str, str]:
    # Local calendar day, not UTC — daily rows are keyed by local date, and a
    # UTC "today" points at yesterday during the BST offset window after
    # local midnight (same fix as build_portable_prompt).
    def _parse(value: str, param: str) -> datetime:
        try:
            return datetime.strptime(value, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid '{param}' date '{value}' — expected YYYY-MM-DD",
            )

    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    # Allow a small future window: environment_daily carries 5 forecast days
    # (Open-Meteo forecast_days=5) that the pollen chart requests explicitly.
    max_end = today + timedelta(days=7)
    end_d = min(_parse(end, "end"), max_end) if end else today
    if start:
        start_d = _parse(start, "start")
        if start_d > end_d:
            raise HTTPException(
                status_code=400,
                detail=f"'start' ({start}) must not be after 'end' ({end_d:%Y-%m-%d})",
            )
        if (end_d - start_d).days > MAX_RANGE_DAYS:
            start_d = end_d - timedelta(days=MAX_RANGE_DAYS)
            logger.warning(
                "Requested range %s→%s exceeds %d days — clamping start to %s",
                start, end_d.strftime("%Y-%m-%d"), MAX_RANGE_DAYS,
                start_d.strftime("%Y-%m-%d"),
            )
    else:
        # Anchor the default start to the RESOLVED end, not today — an
        # end-only historical query otherwise got start > end (an empty,
        # inverted window indistinguishable from "no data").
        start_d = end_d - timedelta(days=default_days)
    return start_d.strftime("%Y-%m-%d"), end_d.strftime("%Y-%m-%d")


def _extract_chat_tags(text: str) -> list[str]:
    t = (text or "").lower()
    keyword_tags = {
        "sleep": ["sleep", "insomnia", "wake", "bed"],
        "stress": ["stress", "anxious", "anxiety", "overwhelmed"],
        "hrv": ["hrv"],
        "rhr": ["resting heart", "rhr", "pulse"],
        "illness": ["sick", "ill", "fever", "cold", "flu"],
        "nutrition": ["ate", "meal", "food", "dinner", "lunch", "breakfast"],
        "alcohol": ["alcohol", "drink", "beer", "wine"],
        "caffeine": ["coffee", "caffeine", "espresso", "tea"],
        "training": ["workout", "run", "ride", "lifting", "training", "exercise"],
        "mood": ["mood", "sad", "happy", "irritable", "depressed"],
    }
    # Whole-word matching — a plain substring test tags "I will" as illness
    # ("ill"), "late" as nutrition ("ate"), "grumpy" as training ("run").
    tags = [
        k for k, words in keyword_tags.items()
        if any(re.search(rf"\b{re.escape(w)}\b", t) for w in words)
    ]
    return tags[:8]


def _extract_assistant_text(history: list[dict]) -> str:
    """Latest assistant text from history, tolerating both plain dict content
    blocks and Anthropic SDK block objects (TextBlock/ToolUseBlock), which is
    what the agent actually stores. The old code only handled dicts, so the
    assistant reply never got persisted into chat memory."""
    for msg in reversed(history):
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for b in content:
                if isinstance(b, dict):
                    if b.get("type") == "text":
                        parts.append(b.get("text", "") or "")
                elif getattr(b, "type", None) == "text":
                    parts.append(getattr(b, "text", "") or "")
            text = " ".join(p for p in parts if p).strip()
            if text:
                return text
    return ""


def _last_stored_weight(bundle) -> float | None:
    """Most recent saved weigh-in for this user, or ``None`` if there is none.

    Written into the scale's profile frame so it sees a stable stored weight
    instead of the live reading. An override (``FITDAYS_PROFILE_WEIGHT_KG``)
    stays available for protocol experiments.
    """
    override = os.environ.get("FITDAYS_PROFILE_WEIGHT_KG", "").strip()
    if override:
        try:
            return float(override)
        except ValueError:
            logger.warning("Ignoring unparseable FITDAYS_PROFILE_WEIGHT_KG=%r", override)
    try:
        today = date.today()
        rows = bundle.agent._memory.get_scale_readings(
            (today - timedelta(days=365)).isoformat(), (today + timedelta(days=1)).isoformat()
        )
    except Exception:
        logger.exception("Could not read the last stored weight for the scale profile")
        return None
    weights = [r.get("weight_kg") for r in rows if r.get("weight_kg")]
    return float(weights[-1]) if weights else None


def _evict_scale_sessions() -> None:
    """Drop expired scale sessions, oldest-first, ahead of every request.

    Called before touching ``_scale_sessions`` so a slow/abandoned browser
    scan (closed tab, dead BLE connection) can never pin memory forever."""
    now = datetime.now(timezone.utc)
    expired = [k for k, v in _scale_sessions.items() if now - v["updated"] > _SCALE_SESSION_TTL]
    for k in expired:
        _scale_sessions.pop(k, None)


# ------------------------------------------------------------------
# Routes
# ------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def index():
    # Always revalidate the HTML so new ?v= asset references reach the client
    # immediately; the versioned static files themselves stay cacheable.
    return HTMLResponse(content=_render_index(), headers={"Cache-Control": "no-cache"})


_STATIC_REF = re.compile(r'(/static/([\w./-]+?))\?v=[^"\']*')
_index_cache: tuple[tuple, str] | None = None


def _render_index() -> str:
    """index.html with every ``/static/<file>?v=…`` set to a hash of that file.

    Hand-bumped version strings could be forgotten; a content hash can't, so
    the static files can be cached for a year. Re-rendered only when
    index.html or a referenced file's mtime changes.
    """
    global _index_cache
    html_path = _STATIC_DIR / "index.html"
    html = html_path.read_text(encoding="utf-8")
    names = sorted({m.group(2) for m in _STATIC_REF.finditer(html)})
    stamp = tuple(
        (n, (_STATIC_DIR / n).stat().st_mtime_ns if (_STATIC_DIR / n).is_file() else 0)
        for n in names
    ) + (("index.html", html_path.stat().st_mtime_ns),)
    if _index_cache is not None and _index_cache[0] == stamp:
        return _index_cache[1]

    def _hashed(m: re.Match) -> str:
        f = _STATIC_DIR / m.group(2)
        if not f.is_file():
            return m.group(0)
        return f"{m.group(1)}?v={hashlib.sha1(f.read_bytes()).hexdigest()[:12]}"

    rendered = _STATIC_REF.sub(_hashed, html)
    _index_cache = (stamp, rendered)
    return rendered


@app.get("/api/users")
async def list_users():
    """Return the list of configured users for the picker UI.

    The frontend hides the dropdown when this returns a single entry,
    so single-user mode (the default) keeps the header clean.
    """
    if _users is None:
        raise HTTPException(status_code=503, detail="Server not initialised")
    return {"users": [{"id": uid} for uid in _users.user_ids]}


def _user_glucose_units(settings) -> str:
    """Resolve a user's glucose unit preference ('mmol' or 'mgdl'), tolerating
    lightweight test settings objects that omit normalised_glucose_units."""
    raw = getattr(settings, "normalised_glucose_units", None)
    if raw is None:
        raw = getattr(settings, "glucose_units", "mmol")
    return raw or "mmol"


def _resolve_user_identity(settings) -> dict[str, Any]:
    """Derive a display name from settings: explicit display_name > email local
    part > 'User'. Returned alongside the email for the UI to show both."""
    from garmin_insights.insights import glucose

    email = (settings.garminconnect_email or "").strip()
    explicit = (settings.display_name or "").strip()
    if explicit:
        name = explicit
    elif email:
        local = email.split("@", 1)[0]
        # "jane.doe" -> "Jane Doe"
        name = " ".join(p.capitalize() for p in local.replace("_", ".").split("."))
    else:
        name = "User"
    sex = (settings.biological_sex or "").strip()
    # Age derived from BIRTH_DATE so the scan-profile prefill never goes stale.
    age = None
    birth = (getattr(settings, "birth_date", "") or "").strip()
    if birth:
        try:
            b = datetime.strptime(birth, "%Y-%m-%d").date()
            today = date.today()
            age = today.year - b.year - ((today.month, today.day) < (b.month, b.day))
        except ValueError:
            pass
    return {"name": name, "email": email, "biological_sex": sex,
            "tracks_cycle": sex.lower() == "female",
            "height_cm": (getattr(settings, "height_cm", "") or "").strip(),
            "age": age,
            "glucose_units": glucose.normalise_units(_user_glucose_units(settings))}


def _tracks_cycle(settings) -> bool:
    """Menstrual-cycle analytics are surfaced only for users whose biological
    sex is Female. Male users never see cycle charts, even if stray cycle rows
    exist in their database."""
    return (getattr(settings, "biological_sex", "") or "").strip().lower() == "female"


_CYCLE_NOT_TRACKED = {
    "available": False,
    "note": "Cycle tracking is shown only for users with biological sex Female.",
}


_FLOW_INTENSITY = {"LIGHT": 1, "MEDIUM": 2, "HEAVY": 3}
_CYCLE_PHASES = ("MENSTRUAL", "FOLLICULAR", "OVULATORY", "LUTEAL")


def _cycle_text(value) -> str:
    """Upper-cased cycle string, tolerating pandas' NaN for a SQL NULL.

    ``menstrual_flow`` is NULL on every non-period day, and pandas surfaces
    that as float NaN. NaN is *truthy*, so the obvious ``(value or "").upper()``
    passes the NaN straight through and raises AttributeError — 500-ing the
    whole dashboard for a cycle-tracking user. The numeric cycle columns
    alongside this one already carry an explicit NaN guard.
    """
    if value is None or (isinstance(value, float) and value != value):
        return ""
    return str(value).upper()


def _enrich_summaries_with_cycle(bundle, summaries, start, end):
    """Merge menstrual cycle fields into each daily summary so the Entities
    tab can chart them like any other numeric metric. No-op when the user
    doesn't track cycles."""
    if not summaries:
        return
    if not _tracks_cycle(bundle.agent._settings):
        return
    try:
        df = bundle.agent._repo.query_menstrual_cycle(start, end)
    except Exception:
        return
    if df is None or df.empty:
        return
    by_date = {row["date"]: row for _, row in df.iterrows()}
    for s in summaries:
        row = by_date.get(s.get("date"))
        if row is None:
            continue
        day = row.get("current_day_of_cycle")
        if day is not None and not (isinstance(day, float) and day != day):
            try:
                s["cycleDay"] = int(day)
            except (TypeError, ValueError):
                pass
        phase = _cycle_text(row.get("current_cycle_phase"))
        for p in _CYCLE_PHASES:
            s[f"cyclePhase{p.title()}"] = 1 if phase == p else 0
        flow = _cycle_text(row.get("menstrual_flow"))
        s["cycleFlowIntensity"] = _FLOW_INTENSITY.get(flow, 0)
        clen = row.get("cycle_length") or row.get("predicted_cycle_length")
        if clen is not None and not (isinstance(clen, float) and clen != clen):
            try:
                s["cycleLength"] = int(clen)
            except (TypeError, ValueError):
                pass


_ENV_NUMERIC_KEYS = (
    "temp_min_c", "temp_mean_c", "temp_max_c", "apparent_temp_max_c",
    "precipitation_mm", "wind_max_kmh", "humidity_mean", "uv_index_max",
    "european_aqi", "pm25", "pm10", "o3", "no2",
    "pollen_alder", "pollen_birch", "pollen_grass",
    "pollen_mugwort", "pollen_olive", "pollen_ragweed",
)


def _enrich_summaries_with_environment(bundle, summaries, start, end):
    """Merge Open-Meteo + Home Assistant fields into each daily summary so
    they appear in the Entities picker (env_* prefix) alongside Garmin
    metrics. No-op when the user has no HOME_LAT/LON or HA configured."""
    if not summaries:
        return
    # Open-Meteo env data
    try:
        df = bundle.agent._repo.query_environment(start, end)
    except Exception:
        df = None
    env_by_date: dict[str, dict] = {}
    if df is not None and not df.empty:
        if df.index.name is not None:
            df = df.reset_index()
        for row in df.to_dict(orient="records"):
            d = str(row.get("date", ""))[:10]
            if not d:
                continue
            env_by_date[d] = {
                k: row[k] for k in _ENV_NUMERIC_KEYS
                if row.get(k) is not None
                and not (isinstance(row.get(k), float) and row.get(k) != row.get(k))
            }
    # Bedroom / other HA sensors — pivot entity_id to a column name.
    try:
        ha_df = bundle.agent._repo.query_ha_sensors(start, end)
    except Exception:
        ha_df = None
    if ha_df is not None and not ha_df.empty:
        for _, row in ha_df.iterrows():
            d = str(row.get("date", ""))[:10]
            entity = (row.get("entity_id") or "").lower()
            if not d or not entity:
                continue
            short = entity.split(".", 1)[-1].replace("_temperature", "").replace("_temp", "")
            short = short.replace("xi_", "").strip("_")
            if "bedroom" in entity:
                short = "bedroom_temp"
            slot = env_by_date.setdefault(d, {})
            for src, suffix in (
                ("mean_value", "mean"),
                ("min_value", "min"),
                ("max_value", "max"),
                ("overnight_mean", "overnight"),
            ):
                val = row.get(src)
                if val is None or (isinstance(val, float) and val != val):
                    continue
                try:
                    slot[f"{short}_{suffix}_c"] = float(val)
                except (TypeError, ValueError):
                    pass
    if not env_by_date:
        return
    for s in summaries:
        d = str(s.get("date", ""))[:10]
        fields = env_by_date.get(d)
        if not fields:
            continue
        for k, v in fields.items():
            s[f"env_{k}"] = v


def _last_sync_iso(db_path: str) -> str | None:
    """Return the freshest SQLite write time as an ISO 8601 UTC timestamp.

    The fetcher writes to the DB on every successful Garmin pull. Under WAL mode
    those writes land in the ``-wal`` sidecar and the main ``.db`` file's mtime
    only advances on a checkpoint (which can lag by hours), so we take the most
    recent mtime across the DB and its ``-wal``/``-shm`` sidecars to get a
    faithful "last synced" indicator for the UI. None if missing.
    """
    try:
        from pathlib import Path
        p = Path(db_path)
        if not p.exists():
            return None
        mtimes = [p.stat().st_mtime]
        for suffix in ("-wal", "-shm"):
            sidecar = Path(db_path + suffix)
            if sidecar.exists():
                mtimes.append(sidecar.stat().st_mtime)
        return datetime.fromtimestamp(max(mtimes), timezone.utc).isoformat().replace("+00:00", "Z")
    except Exception:
        return None


@app.get("/api/health")
async def health_check(user: str = Query(default="default")):
    if _users is None:
        raise HTTPException(status_code=503, detail="Server not initialised")
    if not _users.has_user(user):
        raise HTTPException(status_code=404, detail=f"Unknown user '{user}'")
    try:
        loop = asyncio.get_running_loop()
        bundle = await loop.run_in_executor(None, _users.get, user)
        # Polled every 30 s per open tab; the SQLite reads can wait up to the
        # 10 s busy timeout behind a fetcher write — keep them off the loop.
        repo_health = await loop.run_in_executor(None, bundle.agent._repo.health_check)
        return {
            "status": "ok",
            "user": _resolve_user_identity(bundle.agent._settings),
            "database": repo_health,
            "last_sync": _last_sync_iso(bundle.agent._settings.sqlite_db_path),
            "model": getattr(bundle.agent._settings, "active_model", bundle.agent._settings.claude_model),
            "sessions": _sessions.stats() if _sessions else {},
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
    except Exception as e:
        return JSONResponse(status_code=503, content={"status": "error", "detail": str(e)})


@app.get("/api/dashboard")
async def dashboard(
    user: str = Query(default="default"),
    start: str | None = Query(default=None, description="Start date YYYY-MM-DD"),
    end: str | None = Query(default=None, description="End date YYYY-MM-DD"),
):
    """Return daily summaries plus baselines for the selected window.

    Rebuilds the daily_summaries cache from fresh daily_stats data at most
    once every 60 s so that new fetcher writes appear on the dashboard
    automatically without requiring a web-server restart.
    """
    bundle = await _require_user(user)

    now = datetime.now()
    last = _last_cache_refresh.get(user)
    if last is None or (now - last) >= _CACHE_REFRESH_INTERVAL:
        # Claim the slot before awaiting so concurrent dashboard loads (several
        # tabs, or a fast range change) don't each start a parallel rebuild.
        _last_cache_refresh[user] = now
        try:
            loop = asyncio.get_event_loop()
            # Rebuild last 7 days only (fast; full history rebuilt on startup)
            await loop.run_in_executor(None, bundle.agent.ensure_cache_fresh, 7)
            _last_cache_refresh[user] = now
        except Exception as e:
            logger.warning("Dashboard cache refresh failed (non-fatal): %s", e)

    start, end = _resolve_range(start, end, default_days=30)

    try:
        loop = asyncio.get_event_loop()
        # Backfill the daily_summaries cache for the requested window so
        # historical date ranges (older than the rolling 90-day refresh)
        # return data instead of an empty list. build_range no-ops on
        # already-cached dates so the cost is paid once.
        try:
            await loop.run_in_executor(
                None, bundle.agent._cache.build_range, start, end
            )
        except Exception as e:
            logger.warning("Dashboard build_range failed (non-fatal): %s", e)
        summaries = await loop.run_in_executor(
            None, bundle.agent._memory.get_daily_summaries_range, start, end
        )
        baselines = await loop.run_in_executor(None, bundle.agent._memory.get_baselines)
        # Both enrichers query SQLite — run them in the executor too.
        await loop.run_in_executor(
            None, _enrich_summaries_with_cycle, bundle, summaries, start, end
        )
        await loop.run_in_executor(
            None, _enrich_summaries_with_environment, bundle, summaries, start, end
        )
        return {
            "user": user,
            "summaries": summaries,
            "baselines": baselines,
            "date_range": {"start": start, "end": end},
        }
    except Exception as e:
        logger.error("Dashboard query failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/visualizations")
async def visualizations(
    user: str = Query(default="default"),
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
):
    bundle = await _require_user(user)
    start, end = _resolve_range(start, end, default_days=30)
    loop = asyncio.get_event_loop()
    viz = bundle.viz
    try:
        training, body_comp, hr_zones, behavior, correlations, sleep_tl, anomalies, fitness_traj = await asyncio.gather(
            loop.run_in_executor(None, viz.training, start, end),
            loop.run_in_executor(None, viz.body_composition, start, end),
            loop.run_in_executor(None, viz.hr_zones, start, end),
            loop.run_in_executor(None, viz.behavior_impact, 90, 3),
            loop.run_in_executor(None, viz.correlations, start, end),
            loop.run_in_executor(None, viz.sleep_timeline, start, end),
            loop.run_in_executor(None, viz.anomaly_calendar, start, end),
            loop.run_in_executor(None, viz.fitness_trajectory, start, end),
        )
        return {
            "user": user,
            "date_range": {"start": start, "end": end},
            "training": training,
            "body_composition": body_comp,
            "hr_zones": hr_zones,
            "behavior_impact": behavior,
            "correlations": correlations,
            "sleep_timeline": sleep_tl,
            "anomaly_calendar": anomalies,
            "fitness_trajectory": fitness_traj,
        }
    except Exception as e:
        logger.exception("Visualizations query failed")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/lifestyle")
async def lifestyle(
    user: str = Query(default="default"),
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
):
    bundle = await _require_user(user)
    start, end = _resolve_range(start, end, default_days=90)
    loop = asyncio.get_event_loop()
    svc = bundle.lifestyle

    async def _run(fn, *args):
        try:
            return await loop.run_in_executor(None, fn, *args)
        except Exception as exc:
            logger.warning("Lifestyle %s failed: %s", fn.__name__, exc)
            return {"error": str(exc)}

    async def _const(value):
        return value

    tracks_cycle = _tracks_cycle(bundle.agent._settings)

    # Warm the per-window load cache once, single-threaded, so the ~21
    # analytics below (which each re-read daily_summaries / lifestyle_journal)
    # all hit cache instead of racing to read the same tables concurrently.
    await loop.run_in_executor(None, svc.prewarm, start, end)

    results = await asyncio.gather(
        _run(svc.behavior_dose_response, start, end),
        _run(svc.caffeine_cutoff, start, end),
        _run(svc.sleep_regularity, start, end),
        _run(svc.social_jet_lag, start, end),
        _run(svc.behavior_recovery_cost, start, end),
        _run(svc.stress_resilience, start, end),
        _run(svc.body_battery_decay, start, end),
        _run(svc.illness_radar, start, end),
        _run(svc.inflammation_index, start, end),
        _run(svc.recovery_debt, start, end),
        _run(svc.behavior_streak_calendar, start, end),
        _run(svc.habit_half_life, end),
        _run(svc.behavior_cooccurrence, start, end),
        _run(svc.step_distribution, start, end),
        _run(svc.fitness_age_delta, start, end),
        _run(svc.who_intensity_target, start, end),
        _run(svc.cycle_hrv, start, end) if tracks_cycle else _const(dict(_CYCLE_NOT_TRACKED)),
        _run(svc.cycle_yearly) if tracks_cycle else _const(dict(_CYCLE_NOT_TRACKED)),
        _run(svc.stress_hour_fingerprint, start, end),
        _run(svc.stress_trigger_leaderboard, start, end),
        _run(svc.research_signal_scorecard, start, end),
    )
    keys = [
        "dose_response", "caffeine_cutoff", "sleep_regularity", "social_jet_lag",
        "recovery_cost", "stress_resilience", "body_battery_decay", "illness_radar",
        "inflammation_index", "recovery_debt", "streak_calendar", "habit_half_life",
        "cooccurrence", "step_distribution", "fitness_age_delta", "who_target",
        "cycle_hrv", "cycle_yearly", "stress_hour_fingerprint", "stress_triggers",
        "research_scorecard",
    ]
    return {"user": user, "date_range": {"start": start, "end": end}, **dict(zip(keys, results))}


@app.get("/api/intraday/heatmap")
async def intraday_heatmap(
    user: str = Query(default="default"),
    metric: str = Query(default="stress", description="stress | body_battery | heart_rate"),
    days: int = Query(default=14, ge=1, le=90),
):
    bundle = await _require_user(user)
    loop = asyncio.get_event_loop()
    try:
        result = await loop.run_in_executor(None, bundle.viz.intraday_heatmap, metric, days)
        return result
    except Exception as e:
        logger.exception("Intraday heatmap query failed")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/activities/gps")
async def activities_with_gps(
    user: str = Query(default="default"),
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
):
    """List activities with stored GPS tracks in the requested window."""
    bundle = await _require_user(user)
    s, e = _resolve_range(start, end, default_days=30)
    loop = asyncio.get_event_loop()
    try:
        df = await loop.run_in_executor(
            None, bundle.agent._repo.query_activities_with_gps, s, e
        )
        if df.empty:
            return {"start": s, "end": e, "activities": []}
        df = df.reset_index()
        df["time"] = df["time"].astype(str)
        return {"start": s, "end": e, "activities": df.to_dict(orient="records")}
    except Exception as ex:
        logger.exception("Activities-with-GPS query failed")
        raise HTTPException(status_code=500, detail=str(ex))


@app.get("/api/activities/{activity_id}/track")
async def activity_track(
    activity_id: int,
    user: str = Query(default="default"),
):
    """Return the GPS track for a single activity as ordered points."""
    bundle = await _require_user(user)
    loop = asyncio.get_event_loop()
    try:
        df = await loop.run_in_executor(
            None, bundle.agent._repo.query_activity_gps, activity_id
        )
        if df.empty:
            return {"activity_id": activity_id, "points": []}
        df = df.reset_index()
        df["time"] = df["time"].astype(str)
        # FastAPI's JSON encoder rejects NaN/Inf as non-compliant — coerce them
        # to None so the client gets a clean payload.
        import numpy as np
        clean = df.replace([np.inf, -np.inf], np.nan)
        clean = clean.astype(object).where(clean.notna(), None)
        return {"activity_id": activity_id, "points": clean.to_dict(orient="records")}
    except Exception as ex:
        logger.exception("Activity track query failed")
        raise HTTPException(status_code=500, detail=str(ex))


@app.get("/api/activities/{activity_id}/export")
async def activity_export(
    activity_id: int,
    user: str = Query(default="default"),
):
    """Return a plain-text stats block for one activity — suitable for pasting into AI."""
    bundle = await _require_user(user)
    loop = asyncio.get_event_loop()
    try:
        data = await loop.run_in_executor(
            None, bundle.agent._repo.query_activity_export, activity_id
        )
    except Exception as ex:
        logger.exception("Activity export query failed")
        raise HTTPException(status_code=500, detail=str(ex))

    if not data:
        raise HTTPException(status_code=404, detail="Activity not found")

    s = data["summary"]
    g = data.get("gps", {})

    def _fmt_duration(secs) -> str:
        if secs is None:
            return "—"
        secs = int(secs)
        h, m, sec = secs // 3600, (secs % 3600) // 60, secs % 60
        return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"

    def _fmt_pace(dist_m, secs) -> str:
        if not dist_m or not secs or dist_m < 1:
            return "—"
        sec_per_km = secs / (dist_m / 1000)
        m, s = int(sec_per_km // 60), int(sec_per_km % 60)
        return f"{m}:{s:02d} /km"

    def _fmt_speed(mps) -> str:
        if mps is None:
            return "—"
        return f"{mps * 3.6:.1f} km/h"

    def _fmt_pace_from_speed(mps) -> str:
        if not mps or mps <= 0:
            return "—"
        sec_per_km = 1000 / mps
        m, s = int(sec_per_km // 60), int(sec_per_km % 60)
        return f"{m}:{s:02d} /km"

    def _zone_line(key, label) -> str:
        val = s.get(key)
        if val is None:
            return ""
        return f"  {label}: {_fmt_duration(val)}\n"

    activity_time = s.get("time", "")
    if hasattr(activity_time, "isoformat"):
        activity_time = activity_time.isoformat()

    dist_m = s.get("distance")
    dist_km = f"{dist_m / 1000:.2f} km" if dist_m else "—"
    activity_type = (s.get("activity_type") or "activity").title()
    name = s.get("activity_name") or activity_type
    location = s.get("location_name") or ""

    lines = [
        f"## {name} — {activity_time}",
        "",
        f"**Type:** {activity_type}" + (f" | {location}" if location else ""),
        f"**Duration:** {_fmt_duration(s.get('elapsed_duration'))} total"
        + (f" ({_fmt_duration(s.get('moving_duration'))} moving)" if s.get("moving_duration") else ""),
        f"**Distance:** {dist_km}",
        f"**Avg pace / speed:** {_fmt_pace(dist_m, s.get('elapsed_duration'))} / {_fmt_speed(s.get('average_speed'))}",
        # Best pace derives from max_speed so it agrees with the speed printed
        # beside it — distance/moving_duration is the AVERAGE moving pace and
        # was exported under this label, contradicting the adjacent max speed.
        f"**Best pace / speed:** {_fmt_pace_from_speed(s.get('max_speed'))} / {_fmt_speed(s.get('max_speed'))}",
        f"**Calories:** {int(s['calories'])} kcal" + (f" (+ {int(s['bmr_calories'])} BMR)" if s.get("bmr_calories") else "")
        if s.get("calories") else "",
        "",
        f"**Heart Rate:** avg {int(s['average_hr'])} bpm | max {int(s['max_hr'])} bpm"
        if s.get("average_hr") and s.get("max_hr") else "",
    ]

    zones = (
        _zone_line("hr_time_in_zone_1", "Zone 1") +
        _zone_line("hr_time_in_zone_2", "Zone 2") +
        _zone_line("hr_time_in_zone_3", "Zone 3") +
        _zone_line("hr_time_in_zone_4", "Zone 4") +
        _zone_line("hr_time_in_zone_5", "Zone 5")
    )
    if zones:
        lines += ["**HR Zones:**", zones.rstrip()]

    if g.get("elevation_gain_m") is not None:
        lines += ["", f"**Elevation:** +{g['elevation_gain_m']} m gain / {g['elevation_loss_m']} m loss"]

    # Running dynamics — only populated for runs (avg_run_cadence et al.).
    rd = []
    if s.get("avg_run_cadence"):
        max_rc = f" | max {int(s['max_run_cadence'])} spm" if s.get("max_run_cadence") else ""
        rd.append(f"  Cadence: avg {int(s['avg_run_cadence'])} spm{max_rc}")
    if s.get("avg_stride_length"):  # stored in cm → metres
        rd.append(f"  Stride length: {s['avg_stride_length'] / 100:.2f} m")
    if s.get("avg_vertical_oscillation") is not None:
        rd.append(f"  Vertical oscillation: {s['avg_vertical_oscillation']:.1f} cm")
    if s.get("avg_vertical_ratio") is not None:
        rd.append(f"  Vertical ratio: {s['avg_vertical_ratio']:.1f} %")
    if s.get("avg_ground_contact_time"):
        rd.append(f"  Ground contact time: {int(s['avg_ground_contact_time'])} ms")
    if rd:
        lines += ["", "**Running Dynamics:**", *rd]

    # Power — prefer the activity summary (incl. normalized power); fall back to
    # GPS-track aggregates when the summary has none (e.g. older fetches).
    if s.get("avg_power"):
        norm = f" | norm {int(s['norm_power'])} W" if s.get("norm_power") else ""
        max_p = f" | max {int(s['max_power'])} W" if s.get("max_power") else ""
        lines.append(f"**Power:** avg {int(s['avg_power'])} W{max_p}{norm}")
    elif g.get("avg_power_w") is not None:
        lines.append(f"**Power:** avg {g['avg_power_w']} W | max {g['max_power_w']} W")

    if g.get("avg_cadence_spm") is not None and not s.get("avg_run_cadence"):
        lines.append(f"**Cadence:** avg {g['avg_cadence_spm']} spm | max {g['max_cadence_spm']} spm")
    if g.get("avg_temp_c") is not None:
        lines.append(f"**Temperature:** avg {g['avg_temp_c']} °C | max {g['max_temp_c']} °C")

    if s.get("lap_count"):
        lines.append(f"**Laps:** {int(s['lap_count'])}")

    text = "\n".join(l for l in lines if l is not None)
    return JSONResponse({"text": text, "activity_id": activity_id, "name": name})


@app.get("/api/environment")
async def environment(
    user: str = Query(default="default"),
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
):
    """Open-Meteo weather + air quality + pollen for the requested window.

    Returns `available: false` when the user has no environment_daily rows
    (i.e. HOME_LAT/HOME_LON not configured) so the frontend can hide the
    section gracefully.
    """
    bundle = await _require_user(user)
    s, e = _resolve_range(start, end, default_days=30)
    loop = asyncio.get_event_loop()
    try:
        df = await loop.run_in_executor(None, bundle.agent._repo.query_environment, s, e)
        if df is None or df.empty:
            return {"start": s, "end": e, "available": False, "entries": []}
        # pandas float columns store NaN for missing values; json.dumps rejects
        # out-of-range floats. df.to_json serialises NaN→null correctly.
        entries = json.loads(df.to_json(orient="records"))
        return {"start": s, "end": e, "available": True, "entries": entries}
    except Exception as ex:
        logger.exception("Environment query failed")
        raise HTTPException(status_code=500, detail=str(ex))


@app.get("/api/glucose")
async def glucose_data(
    user: str = Query(default="default"),
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
):
    """CGM glucose for the window: per-day metrics, window stats and a chart series.

    Early-sensor and compression-low readings are flagged in the series and
    excluded from the metrics. `available: false` when there are no readings.
    """
    from garmin_insights.insights import glucose

    bundle = await _require_user(user)
    s, e = _resolve_range(start, end, default_days=14)
    units = _user_glucose_units(bundle.agent._settings)
    loop = asyncio.get_event_loop()
    try:
        res = await loop.run_in_executor(None, glucose.summary, bundle.agent._repo.db_path, s, e)
        out = glucose.convert_glucose_summary(res, units)
        out["feed"] = await loop.run_in_executor(None, glucose.feed_status, bundle.agent._repo.db_path)
        return out
    except Exception as ex:
        logger.exception("Glucose query failed")
        raise HTTPException(status_code=500, detail=str(ex))


@app.get("/api/glucose/insights")
async def glucose_insights(
    user: str = Query(default="default"),
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
):
    """Consolidated meal/glucose insights: late-meal sleep impact, personal
    suggestions, 14-day sensor plan, female-gated cycle context, and meal
    response model."""
    from garmin_insights.insights import glucose, meals, suggestions

    bundle = await _require_user(user)
    s, e = _resolve_range(start, end, default_days=30)
    db = bundle.agent._repo.db_path
    settings = bundle.agent._settings
    sex = getattr(settings, "biological_sex", None)
    units = _user_glucose_units(settings)

    def _compute() -> dict[str, Any]:
        late_meals = meals.late_meal_sleep_analysis(db, s, e)
        suggestions_res = suggestions.generate_suggestions(db, s, e, biological_sex=sex)
        plan = suggestions.sensor_plan(db)
        cycle = suggestions.cycle_glucose_context(db, s, e, biological_sex=sex)
        model = suggestions.fit_and_predict_meal_response(db)
        return {
            "start": s,
            "end": e,
            "units": glucose.normalise_units(units),
            "late_meals": late_meals,
            "suggestions": suggestions_res,
            "sensor_plan": plan,
            "cycle": cycle,
            "model": model,
        }

    loop = asyncio.get_event_loop()
    try:
        return await loop.run_in_executor(None, _compute)
    except Exception as ex:
        logger.exception("Glucose insights query failed")
        raise HTTPException(status_code=500, detail=str(ex))


@app.post("/api/glucose/import")
async def glucose_import(req: GlucoseImportRequest):
    """Import a LibreView glucose CSV export into glucose_readings.

    Idempotent (keyed on timestamp + source), so re-importing an overlapping
    export is safe. Rebuilds the daily-summary cache for the imported days so
    the glucose metrics reach the dashboard and the agent immediately.
    """
    from garmin_insights.insights import glucose

    bundle = await _require_user(req.user)
    if len(req.csv) > _GLUCOSE_IMPORT_MAX_CHARS:
        raise HTTPException(status_code=413, detail="File too large")
    try:
        rows = glucose.parse_libreview_csv(req.csv)
    except glucose.GlucoseImportError as ex:
        raise HTTPException(status_code=400, detail=str(ex))
    db_path = bundle.agent._repo.db_path
    loop = asyncio.get_event_loop()
    written = await loop.run_in_executor(None, glucose.upsert_readings, db_path, rows)

    first = datetime.strptime(min(r["time"] for r in rows), "%Y-%m-%dT%H:%M:%SZ")
    last = datetime.strptime(max(r["time"] for r in rows), "%Y-%m-%dT%H:%M:%SZ")
    # Local-day keys can sit a day either side of the UTC stamp.
    today = datetime.now()
    start_d = max(first - timedelta(days=1), last - timedelta(days=MAX_RANGE_DAYS))
    end_d = min(last + timedelta(days=1), today)
    rebuilt = 0
    if start_d <= end_d:
        try:
            rebuilt = await loop.run_in_executor(
                None,
                lambda: bundle.agent._cache.build_range(
                    start_d.strftime("%Y-%m-%d"), end_d.strftime("%Y-%m-%d"), force=True
                ),
            )
        except Exception:
            logger.exception("Cache rebuild after glucose import failed")
    return {
        "imported": written,
        "first": first.strftime("%Y-%m-%d"),
        "last": last.strftime("%Y-%m-%d"),
        "days_rebuilt": rebuilt,
    }


def _rebuild_days(bundle, *dates: str) -> None:
    """Force-rebuild the daily-summary cache for the given local dates."""
    days = sorted({d for d in dates if d})
    if not days:
        return
    try:
        bundle.agent._cache.build_range(days[0], days[-1], force=True)
    except Exception:
        logger.exception("Cache rebuild for %s failed", days)


@app.get("/api/meals")
async def meals_list(
    user: str = Query(default="default"),
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
):
    """Logged meals with their glucose responses, per-food medians, unlogged
    glucose rises (possible missed logs) and one-tap staple suggestions."""
    from garmin_insights.insights import glucose, meals

    bundle = await _require_user(user)
    s, e = _resolve_range(start, end, default_days=14)
    db = bundle.agent._repo.db_path
    units = _user_glucose_units(bundle.agent._settings)
    loop = asyncio.get_event_loop()
    try:
        result = await loop.run_in_executor(None, meals.analyse, db, s, e)
        result["staples"] = await loop.run_in_executor(None, meals.recent_staples, db)
        return glucose.convert_meals_payload(result, units)
    except Exception as ex:
        logger.exception("Meals query failed")
        raise HTTPException(status_code=500, detail=str(ex))


@app.post("/api/meals")
async def meals_save(req: MealRequest):
    """Create (no id) or update a meal; rebuilds the affected day's summary."""
    from garmin_insights.insights import meals

    bundle = await _require_user(req.user)
    db = bundle.agent._repo.db_path
    payload = req.model_dump(exclude={"user", "id"})
    loop = asyncio.get_event_loop()
    old_date = None
    if req.id is not None:
        existing = await loop.run_in_executor(None, meals.get_meal, db, req.id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Meal not found")
        old_date = existing["date"]
    # A new row saved with a name and no numbers ("Banana"): a food logged
    # before gets its own usual macros rather than a hole in the day's carbs.
    filled = False
    if req.id is None and all(payload.get(f) is None for f in meals.MACRO_FIELDS):
        known = await loop.run_in_executor(
            None, meals.known_macros, db, payload.get("description") or "",
            float(payload.get("servings") or 1))
        if known:
            payload.update(known)
            filled = True
    try:
        meal_id = await loop.run_in_executor(None, meals.save_meal, db, payload, req.id)
    except ValueError as ex:
        raise HTTPException(status_code=400, detail=str(ex))
    saved = await loop.run_in_executor(None, meals.get_meal, db, meal_id)
    await loop.run_in_executor(None, _rebuild_days, bundle, saved["date"], old_date)
    return {"id": meal_id, "meal": saved, "filled_from_history": filled}


@app.delete("/api/meals/{meal_id}")
async def meals_delete(meal_id: int, user: str = Query(default="default")):
    from garmin_insights.insights import meals

    bundle = await _require_user(user)
    db = bundle.agent._repo.db_path
    loop = asyncio.get_event_loop()
    existing = await loop.run_in_executor(None, meals.get_meal, db, meal_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Meal not found")
    await loop.run_in_executor(None, meals.delete_meal, db, meal_id)
    await loop.run_in_executor(None, _rebuild_days, bundle, existing["date"])
    return {"deleted": True, "id": meal_id}


@app.post("/api/meals/estimate")
async def meals_estimate(req: MealEstimateRequest):
    """Vision estimate of 1..5 meal photos (items, macros, tags).

    Uses Gemini when ``GEMINI_API_KEY`` is configured, otherwise falls back to
    Anthropic. Nothing is saved — the browser fills the meal form with the
    estimate for the user to correct, then saves it with source="photo".
    """
    from garmin_insights.insights import meals

    bundle = await _require_user(req.user)
    settings = bundle.agent._settings
    if req.images:
        imgs = [(im.image_b64, im.media_type) for im in req.images]
    elif req.image_b64:
        imgs = [(req.image_b64, req.media_type)]
    else:
        raise HTTPException(status_code=400, detail="At least one image is required")
    if len(imgs) > meals.MAX_PHOTOS:
        raise HTTPException(status_code=400, detail=f"At most {meals.MAX_PHOTOS} photos allowed")
    max_b64 = meals.MAX_IMAGE_BYTES * 4 // 3 + 8
    for img_b64, _ in imgs:
        if len(img_b64) > max_b64:
            raise HTTPException(status_code=413, detail="Image larger than 5 MB")

    gemini_key = (getattr(settings, "gemini_api_key", "") or "").strip()
    loop = asyncio.get_event_loop()
    if gemini_key:
        gemini_model = getattr(settings, "gemini_model", "gemini-3.5-flash-lite") or "gemini-3.5-flash-lite"
        try:
            est = await loop.run_in_executor(
                None, meals.estimate_from_photos_gemini, gemini_key, gemini_model, imgs, req.note,
            )
        except ValueError as ex:
            raise HTTPException(status_code=400, detail=str(ex))
        except Exception as ex:
            logger.exception("Meal photo estimate (Gemini) failed")
            raise HTTPException(status_code=502, detail=f"Estimate failed: {ex}")
        return {"estimate": est, "provider": "gemini"}

    client = getattr(bundle.agent, "_client", None)
    if client is None:
        if not getattr(settings, "anthropic_api_key", ""):
            raise HTTPException(status_code=503, detail="Set GEMINI_API_KEY or ANTHROPIC_API_KEY")
        import anthropic
        client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
    try:
        est = await loop.run_in_executor(
            None, meals.estimate_from_photos, client, settings.claude_model,
            imgs, req.note,
        )
    except ValueError as ex:
        raise HTTPException(status_code=400, detail=str(ex))
    except Exception as ex:
        logger.exception("Meal photo estimate failed")
        raise HTTPException(status_code=502, detail=f"Estimate failed: {ex}")
    return {"estimate": est, "provider": "anthropic"}


@app.get("/api/meals/suggest")
async def meals_suggest(
    user: str = Query(default="default"),
    q: str = Query(default=""),
    limit: int = Query(default=6, ge=1, le=20),
):
    """Past meals matching the typed text, with the macros to reuse.

    Free and instant (no model call): typing a meal you have logged before
    refills its own numbers. The browser calls this as the user types and
    only falls back to the model estimate when nothing matches.
    """
    from garmin_insights.insights import meals

    bundle = await _require_user(user)
    db = bundle.agent._repo.db_path
    loop = asyncio.get_event_loop()
    rows = await loop.run_in_executor(None, meals.suggest_meals, db, q, limit)
    return {"query": q, "suggestions": rows}


_usual_rise_cache: dict[str, tuple[float, dict[str, float]]] = {}
_USUAL_RISE_TTL = 600


def _usual_rises(db: str, user: str) -> dict[str, float]:
    """``{food_key: median clean rise (mmol/L)}`` over 60 days, cached 10 min."""
    from garmin_insights.insights import meals

    hit = _usual_rise_cache.get(user)
    if hit and time.time() - hit[0] < _USUAL_RISE_TTL:
        return hit[1]
    end = datetime.now().strftime("%Y-%m-%d")
    start = (datetime.now() - timedelta(days=60)).strftime("%Y-%m-%d")
    out: dict[str, float] = {}
    try:
        result = meals.analyse(db, start, end)
        if result.get("glucose_available"):
            for f in meals.food_summary(result.get("occasions") or []):
                # every wording merged into this food shows its rise
                for key in f.get("keys") or [meals.food_key(f["description"])]:
                    out[key] = f["median_rise_mmol"]
    except Exception:
        logger.exception("Usual-meal rises failed")
    _usual_rise_cache[user] = (time.time(), out)
    return out


@app.get("/api/meals/usuals")
async def meals_usuals(
    user: str = Query(default="default"),
    at: str | None = Query(default=None),
    limit: int = Query(default=8, ge=1, le=24),
):
    """What this user usually eats at local time ``at`` (default now), ranked,
    plus the habit log it is drawn from: usual sitting times per weekday.

    Read straight from the meal log — no model call. Backs the meal form's
    usuals grid, which follows the form's **When** box.
    """
    from garmin_insights.insights import eating_habits, meals

    bundle = await _require_user(user)
    db = bundle.agent._repo.db_path
    units = _user_glucose_units(bundle.agent._settings)
    loop = asyncio.get_event_loop()
    try:
        usuals = await loop.run_in_executor(None, eating_habits.usual_meals, db, at, limit)
        habits = await loop.run_in_executor(None, eating_habits.eating_habits, db, at)
        rises = await loop.run_in_executor(None, _usual_rises, db, user)
    except Exception as ex:
        logger.exception("Usual meals failed")
        raise HTTPException(status_code=500, detail=str(ex))
    factor = 18.016 if units == "mg/dL" else 1.0
    for u in usuals:
        rise = rises.get(meals.food_key(u["description"]))
        if rise is not None:
            u["rise"] = round(rise * factor, 0 if factor > 1 else 1)
    return {"usuals": usuals, "habits": habits, "units": units}


@app.post("/api/meals/estimate-text")
async def meals_estimate_text(req: MealTextEstimateRequest):
    """Macro estimate from a typed description — no photo needed.

    Same structured output as the photo estimate (so the form fills the same
    way) and nothing is saved: the user corrects it and saves. Text-only, so
    it costs a fraction of the vision call.
    """
    from garmin_insights.insights import meals

    bundle = await _require_user(req.user)
    settings = bundle.agent._settings
    text = " ".join((req.description or "").split())
    if not text:
        raise HTTPException(status_code=400, detail="Describe the meal first")

    loop = asyncio.get_event_loop()
    # A pasted link: read the nutrition the page states instead of estimating.
    prompt = None
    source = "text"
    if meals.looks_like_url(text):
        try:
            page = await loop.run_in_executor(None, meals.page_nutrition_text, text)
        except ValueError as ex:
            raise HTTPException(status_code=422, detail=str(ex).capitalize())
        prompt = meals.page_estimate_prompt(page)
        source = "link"

    gemini_key = (getattr(settings, "gemini_api_key", "") or "").strip()
    if gemini_key:
        gemini_model = getattr(settings, "gemini_model", "gemini-3.5-flash-lite") or "gemini-3.5-flash-lite"
        try:
            est = await loop.run_in_executor(
                None, lambda: meals.estimate_from_text_gemini(gemini_key, gemini_model, text, prompt=prompt))
        except ValueError as ex:
            raise HTTPException(status_code=400, detail=str(ex))
        except Exception as ex:
            logger.exception("Meal text estimate (Gemini) failed")
            raise HTTPException(status_code=502, detail=f"Estimate failed: {ex}")
        return {"estimate": est, "provider": "gemini", "source": source}

    client = getattr(bundle.agent, "_client", None)
    if client is None:
        if not getattr(settings, "anthropic_api_key", ""):
            raise HTTPException(status_code=503, detail="Set GEMINI_API_KEY or ANTHROPIC_API_KEY")
        import anthropic
        client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
    try:
        est = await loop.run_in_executor(
            None, lambda: meals.estimate_from_text(client, settings.claude_model, text, prompt=prompt))
    except ValueError as ex:
        raise HTTPException(status_code=400, detail=str(ex))
    except Exception as ex:
        logger.exception("Meal text estimate failed")
        raise HTTPException(status_code=502, detail=f"Estimate failed: {ex}")
    return {"estimate": est, "provider": "anthropic", "source": source}


@app.get("/api/meals/barcode/{code}")
async def meals_barcode(code: str):
    """Open Food Facts lookup: per-100 g macros + serving size for a barcode."""
    from garmin_insights.insights import meals

    loop = asyncio.get_event_loop()
    try:
        product = await loop.run_in_executor(None, meals.lookup_barcode, code)
    except ValueError as ex:
        raise HTTPException(status_code=400, detail=str(ex))
    except Exception as ex:
        logger.warning("Open Food Facts lookup failed: %s", ex)
        raise HTTPException(status_code=502, detail="Open Food Facts lookup failed")
    if product is None:
        raise HTTPException(status_code=404, detail="Product not found on Open Food Facts")
    return product


@app.get("/api/checkins")
async def checkins_list(
    user: str = Query(default="default"),
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
):
    """Subjective energy/focus/hunger/mood check-ins for the window plus any
    pending post-meal check-in nudge."""
    from garmin_insights.insights import checkins

    bundle = await _require_user(user)
    s, e = _resolve_range(start, end, default_days=14)
    db = bundle.agent._repo.db_path
    loop = asyncio.get_event_loop()
    try:
        items = await loop.run_in_executor(None, checkins.get_checkins, db, s, e)
        nudge = await loop.run_in_executor(None, checkins.pending_meal_nudge, db)
        return {"start": s, "end": e, "checkins": items, "nudge": nudge}
    except Exception as ex:
        logger.exception("Check-ins query failed")
        raise HTTPException(status_code=500, detail=str(ex))


@app.post("/api/checkins")
async def checkins_save(req: CheckinRequest):
    """Create (no id) or update a check-in; rebuilds the affected day's summary."""
    from garmin_insights.insights import checkins

    bundle = await _require_user(req.user)
    db = bundle.agent._repo.db_path
    payload = req.model_dump(exclude={"user", "id"})
    loop = asyncio.get_event_loop()
    old_date = None
    if req.id is not None:
        existing = await loop.run_in_executor(None, checkins.get_checkin, db, req.id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Check-in not found")
        old_date = existing["date"]
    try:
        cid = await loop.run_in_executor(None, checkins.save_checkin, db, payload, req.id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Check-in not found")
    except ValueError as ex:
        raise HTTPException(status_code=400, detail=str(ex))
    saved = await loop.run_in_executor(None, checkins.get_checkin, db, cid)
    await loop.run_in_executor(None, _rebuild_days, bundle, saved["date"], old_date)
    return {"id": cid, "checkin": saved}


@app.delete("/api/checkins/{checkin_id}")
async def checkins_delete(checkin_id: int, user: str = Query(default="default")):
    from garmin_insights.insights import checkins

    bundle = await _require_user(user)
    db = bundle.agent._repo.db_path
    loop = asyncio.get_event_loop()
    existing = await loop.run_in_executor(None, checkins.get_checkin, db, checkin_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Check-in not found")
    await loop.run_in_executor(None, checkins.delete_checkin, db, checkin_id)
    await loop.run_in_executor(None, _rebuild_days, bundle, existing["date"])
    return {"deleted": True, "id": checkin_id}


@app.get("/api/supplements")
async def supplements_list(
    user: str = Query(default="default"),
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
):
    """Supplements logged from the Journal tab for the window (default: today)."""
    from garmin_insights.insights import supplements

    bundle = await _require_user(user)
    s, e = _resolve_range(start, end, default_days=0)
    db = bundle.agent._repo.db_path
    loop = asyncio.get_event_loop()
    items = await loop.run_in_executor(None, supplements.get_supplements, db, s, e)
    return {"start": s, "end": e, "supplements": items}


@app.post("/api/supplements")
async def supplements_save(req: SupplementsRequest):
    """Log one or more supplements at one time (a Morning / Night preset or a
    single chip); rebuilds that day's summary."""
    from garmin_insights.insights import supplements

    bundle = await _require_user(req.user)
    db = bundle.agent._repo.db_path
    loop = asyncio.get_event_loop()
    try:
        ids = await loop.run_in_executor(
            None, supplements.save_supplements, db, req.names, req.taken_at
        )
    except ValueError as ex:
        raise HTTPException(status_code=400, detail=str(ex))
    day = supplements.normalise_taken_at(req.taken_at)[:10]
    await loop.run_in_executor(None, _rebuild_days, bundle, day)
    return {"ids": ids, "date": day}


@app.delete("/api/supplements/{supplement_id}")
async def supplements_delete(supplement_id: int, user: str = Query(default="default")):
    from garmin_insights.insights import supplements

    bundle = await _require_user(user)
    db = bundle.agent._repo.db_path
    loop = asyncio.get_event_loop()
    existing = await loop.run_in_executor(None, supplements.get_supplement, db, supplement_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Supplement entry not found")
    await loop.run_in_executor(None, supplements.delete_supplement, db, supplement_id)
    await loop.run_in_executor(None, _rebuild_days, bundle, existing["date"])
    return {"deleted": True, "id": supplement_id}


# Garmin Connect nutrition goal per (user, day): a token login costs ~1-2 s,
# so successes are kept 30 min (the activity-adjusted goal moves slowly) and
# failures 10 min (no Connect+ / Garmin unreachable never slows every load).
_GARMIN_GOAL_CACHE: dict[tuple[str, str], tuple[float, dict | None]] = {}
_GARMIN_GOAL_TTL_OK = 1800
_GARMIN_GOAL_TTL_FAIL = 600


def _garmin_goal_cached(user: str, user_settings, day: str) -> dict | None:
    from garmin_insights.insights import nutrition

    key = (user, day)
    now = time.time()
    hit = _GARMIN_GOAL_CACHE.get(key)
    if hit:
        ttl = _GARMIN_GOAL_TTL_OK if hit[1] else _GARMIN_GOAL_TTL_FAIL
        if now - hit[0] < ttl:
            return hit[1]
    goal = None
    token_dir = getattr(user_settings, "token_dir", "")
    if token_dir and os.path.isdir(os.path.expanduser(token_dir)):
        try:
            goal = nutrition.fetch_garmin_goal(
                token_dir, getattr(user_settings, "garminconnect_email", ""), day)
        except Exception as ex:  # no Connect+, expired tokens, offline...
            logger.info("Garmin nutrition goal unavailable for %s: %s", user, ex)
    _GARMIN_GOAL_CACHE[key] = (now, goal)
    return goal


def _latest_weight_kg(bundle, day: str) -> float | None:
    try:
        start = (datetime.strptime(day, "%Y-%m-%d") - timedelta(days=90)).strftime("%Y-%m-%d")
        rows = bundle.agent._memory.get_daily_summaries_range(start, day) or []
    except Exception:
        return None
    for r in reversed(rows):
        w = r.get("weight_kg")
        if isinstance(w, (int, float)) and w > 0:
            return float(w)
    return None


@app.get("/api/nutrition")
async def nutrition_review(
    user: str = Query(default="default"),
    date: str | None = Query(default=None),
    weeks: int = Query(default=8, ge=1, le=26),
):
    """Journal → Food: the day's meals added up against daily targets, plus
    plant diversity per Monday–Sunday week (30-plants-a-week guideline)."""
    from garmin_insights.insights import nutrition

    bundle = await _require_user(user)
    day = date or datetime.now().strftime("%Y-%m-%d")
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")
    user_settings = getattr(bundle.agent, "_settings", None) or get_settings().settings_for_user(user)
    db = bundle.agent._repo.db_path
    loop = asyncio.get_event_loop()
    goal = await loop.run_in_executor(None, _garmin_goal_cached, user, user_settings, day)
    weight = await loop.run_in_executor(None, _latest_weight_kg, bundle, day)
    sex = getattr(user_settings, "biological_sex", "") or ""
    try:
        return await loop.run_in_executor(None, lambda: nutrition.review(
            db, day, sex=sex, weight_kg=weight, garmin_goal=goal, weeks=weeks))
    except Exception as ex:
        logger.exception("Nutrition review failed")
        raise HTTPException(status_code=500, detail=str(ex))


class DayAnswerRequest(BaseModel):
    user: str = "default"
    date: str
    moment_key: str
    kind: str
    moment_time: str
    label: str = ""
    choice: str = ""
    note: str = ""


# Month calendars rescan every day's intraday series (~0.2 s a day), so each
# (user, month) is kept briefly and dropped whenever an answer is saved.
_DAY_CAL_CACHE: dict[tuple[str, str], tuple[float, dict]] = {}
_DAY_CAL_TTL = 600


def _summaries_by_date(bundle, start: str, end: str) -> dict[str, dict]:
    try:
        rows = bundle.agent._memory.get_daily_summaries_range(start, end) or []
    except Exception:
        return {}
    return {r["date"]: r for r in rows if r.get("date")}


@app.get("/api/day-review")
async def day_review_get(user: str = Query(default="default"), date: str | None = Query(default=None)):
    """Journal → My Day: the day's notable moments (stress peaks, glucose
    swings, heart-rate spikes, unrecorded movement, plus sleep / meals /
    activities for context), a question on each one the data can't explain,
    saved answers, and a short recap."""
    from garmin_insights.insights import day_review

    bundle = await _require_user(user)
    day = date or datetime.now().strftime("%Y-%m-%d")
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")
    db = bundle.agent._repo.db_path
    loop = asyncio.get_event_loop()
    summary = (await loop.run_in_executor(None, _summaries_by_date, bundle, day, day)).get(day)
    try:
        return await loop.run_in_executor(None, day_review.review_day, db, day, summary)
    except Exception as ex:
        logger.exception("Day review failed")
        raise HTTPException(status_code=500, detail=str(ex))


@app.post("/api/day-review/answer")
async def day_review_answer(req: DayAnswerRequest):
    """Save (or, with empty choice and note, clear) the answer to one moment;
    rebuilds that day's summary so the AI sees it."""
    from garmin_insights.insights import day_review

    bundle = await _require_user(req.user)
    db = bundle.agent._repo.db_path
    loop = asyncio.get_event_loop()
    try:
        stored = await loop.run_in_executor(None, lambda: day_review.save_answer(
            db, req.date, req.moment_key, kind=req.kind, moment_time=req.moment_time,
            label=req.label, choice=req.choice, note=req.note))
    except ValueError as ex:
        raise HTTPException(status_code=400, detail=str(ex))
    for key in [k for k in _DAY_CAL_CACHE if k[0] == req.user]:
        _DAY_CAL_CACHE.pop(key, None)
    await loop.run_in_executor(None, _rebuild_days, bundle, req.date)
    return {"stored": stored}


@app.get("/api/day-review/calendar")
async def day_review_calendar(user: str = Query(default="default"), month: str | None = Query(default=None)):
    """Per-day question / answered counts for one month (``YYYY-MM``)."""
    from garmin_insights.insights import day_review

    bundle = await _require_user(user)
    month = month or datetime.now().strftime("%Y-%m")
    try:
        first = datetime.strptime(month + "-01", "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail="month must be YYYY-MM")
    key = (user, month)
    hit = _DAY_CAL_CACHE.get(key)
    if hit and time.time() - hit[0] < _DAY_CAL_TTL:
        return hit[1]
    db = bundle.agent._repo.db_path
    loop = asyncio.get_event_loop()
    last = (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    summaries = await loop.run_in_executor(
        None, _summaries_by_date, bundle, first.strftime("%Y-%m-%d"), last.strftime("%Y-%m-%d"))
    try:
        result = await loop.run_in_executor(None, day_review.month_overview, db, month, summaries)
    except Exception as ex:
        logger.exception("Day review calendar failed")
        raise HTTPException(status_code=500, detail=str(ex))
    _DAY_CAL_CACHE[key] = (time.time(), result)
    return result


@app.get("/api/peak-time")
async def peak_time_profile(
    user: str = Query(default="default"),
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
):
    """Personal hourly performance/energy profile across waking hours."""
    from garmin_insights.insights import peak_time

    bundle = await _require_user(user)
    s, e = _resolve_range(start, end, default_days=30)
    db = bundle.agent._repo.db_path
    loop = asyncio.get_event_loop()
    try:
        return await loop.run_in_executor(None, peak_time.compute_peak_time_profile, db, s, e)
    except Exception as ex:
        logger.exception("Peak-time profile query failed")
        raise HTTPException(status_code=500, detail=str(ex))


@app.post("/api/experiments/start")
async def experiments_start(req: ExperimentStartRequest):
    """Start a new N-of-1 lifestyle or meal experiment (one-tap from suggestions)."""
    import sqlite3

    bundle = await _require_user(req.user)
    if req.expected_direction not in ("increase", "decrease"):
        raise HTTPException(
            status_code=400,
            detail="expected_direction must be 'increase' or 'decrease'",
        )
    if req.source not in ("lifestyle", "meals"):
        raise HTTPException(
            status_code=400,
            detail="source must be 'lifestyle' or 'meals'",
        )
    name = req.name.strip()
    hypothesis = req.hypothesis.strip()
    behavior = req.behavior.strip()
    metric = req.metric.strip()
    if not name or not hypothesis or not behavior or not metric:
        raise HTTPException(
            status_code=400,
            detail="name, hypothesis, behavior, and metric are required",
        )
    if req.lag_days < 0 or req.min_days_per_arm < 1:
        raise HTTPException(
            status_code=400,
            detail="lag_days must be >= 0 and min_days_per_arm must be >= 1",
        )

    loop = asyncio.get_event_loop()
    try:
        exp_id = await loop.run_in_executor(
            None,
            lambda: bundle.agent._memory.create_experiment(
                name=name,
                hypothesis=hypothesis,
                behavior=behavior,
                metric=metric,
                expected_direction=req.expected_direction,
                lag_days=req.lag_days,
                min_days_per_arm=req.min_days_per_arm,
                source=req.source,
            ),
        )
    except sqlite3.IntegrityError:
        raise HTTPException(
            status_code=409,
            detail=f"An experiment named '{name}' already exists",
        )
    except Exception as ex:
        logger.exception("Experiment creation failed")
        raise HTTPException(status_code=500, detail=str(ex))
    return {"id": exp_id, "name": name, "status": "active", "source": req.source}


@app.get("/api/ha_sensors")
async def ha_sensors(
    user: str = Query(default="default"),
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
):
    """Home Assistant sensor daily aggregates from ha_sensor_daily."""
    bundle = await _require_user(user)
    s, e = _resolve_range(start, end, default_days=30)
    loop = asyncio.get_event_loop()
    try:
        df = await loop.run_in_executor(None, bundle.agent._repo.query_ha_sensors, s, e)
        if df is None or df.empty:
            return {"start": s, "end": e, "available": False, "entries": []}
        entries = json.loads(df.to_json(orient="records"))
        return {"start": s, "end": e, "available": True, "entries": entries}
    except Exception as ex:
        logger.exception("HA sensors query failed")
        raise HTTPException(status_code=500, detail=str(ex))


def _fitness_findings(bundle) -> list[dict]:
    from garmin_insights.insights.proactive import InsightScanner

    # The fitness pass reads only the memory store; analysis is unused here.
    scanner = InsightScanner(
        bundle.agent._memory, getattr(bundle.agent, "_analysis", None),
        getattr(bundle.agent._settings, "biological_sex", None),
    )
    drop = {"medical_context", "confounders"}
    return [
        {k: v for k, v in f.items() if k not in drop}
        for f in scanner.scan_fitness_guidelines()
    ]


@app.get("/api/fitness")
async def fitness_guidelines(user: str = Query(default="default")):
    """Evidence-based activity findings (steps, weekly MVPA, strength, HRV
    readiness, walking cadence, RHR trend) — the same pass the AI scans get.
    Always anchored to today: each finding uses its own fixed look-back."""
    bundle = await _require_user(user)
    loop = asyncio.get_running_loop()
    try:
        findings = await loop.run_in_executor(None, _fitness_findings, bundle)
    except Exception as e:
        logger.exception("Fitness findings failed")
        raise HTTPException(status_code=500, detail=str(e))
    return _scrub_nan({"user": user, "available": bool(findings), "findings": findings})


@app.get("/api/overnight")
async def overnight(
    user: str = Query(default="default"),
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
):
    """Per-night overnight physiology derived from the sleep_intraday series.

    Returns one entry per night ending in the window (HR fall + nadir timing,
    HRV trajectory, SpO2 desaturation burden, respiration variability, body-
    battery recharge rate, stage fragmentation / WASO), the user's own robust
    baselines, deviations on the latest night, and any screening labels.
    `available: false` for databases written before the fetcher started
    recording the overnight series, so the frontend can hide the section.
    """
    bundle = await _require_user(user)
    s_, e_ = _resolve_range(start, end, default_days=30)
    loop = asyncio.get_event_loop()
    try:
        result = await loop.run_in_executor(None, bundle.overnight.summary, s_, e_)
        result.update({"start": s_, "end": e_, "user": user})
        return result
    except Exception as ex:
        logger.exception("Overnight physiology query failed")
        raise HTTPException(status_code=500, detail=str(ex))


@app.get("/api/environment/recovery")
async def environment_recovery(
    user: str = Query(default="default"),
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
):
    """Join environment (temp/AQI/pollen) with RHR/HRV/respiration/sleep.

    Powers the Environment ↔ Recovery overlay chart and ships Pearson r
    values per (driver, marker) pair so the chart can show research-aligned
    correlation strength. Returns `available: false` when the user has no
    environment_daily rows so the frontend can hide the section.
    """
    bundle = await _require_user(user)
    s, e = _resolve_range(start, end, default_days=60)
    loop = asyncio.get_event_loop()
    try:
        result = await loop.run_in_executor(None, bundle.viz.environment_recovery, s, e)
        result["user"] = user
        return result
    except Exception as ex:
        logger.exception("Environment-recovery query failed")
        raise HTTPException(status_code=500, detail=str(ex))


@app.get("/api/behavior-environment")
async def behavior_environment(
    user: str = Query(default="default"),
    behavior: str = Query(..., description="Lifestyle behavior name (case-sensitive)"),
    drivers: str = Query(
        default="pollen_grass,pollen_birch,pollen_ragweed,pollen_alder,pollen_olive,pollen_mugwort",
        description="Comma-separated environment_daily column names",
    ),
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
):
    """Cross-tab a logged lifestyle behavior (e.g. 'Allergy Symptoms',
    'Asthma symptoms') against environmental drivers and recovery markers.

    Returns the on/off-day means, deltas, and Pearson r per driver pair.
    """
    bundle = await _require_user(user)
    s, e = _resolve_range(start, end, default_days=90)
    env_cols = [c.strip() for c in drivers.split(",") if c.strip()]
    # The columns are interpolated into a SELECT list downstream — allowlist
    # them (same pattern as intraday_heatmap) so a crafted driver can't run
    # arbitrary read subqueries against the user's DB.
    bad = [c for c in env_cols if c not in _ENV_NUMERIC_KEYS]
    if bad:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown driver(s): {', '.join(bad)}. Valid: {', '.join(_ENV_NUMERIC_KEYS)}",
        )
    loop = asyncio.get_event_loop()
    try:
        result = await loop.run_in_executor(
            None, bundle.viz.behavior_environment_impact, behavior, env_cols, s, e
        )
        result["user"] = user
        return result
    except Exception as ex:
        logger.exception("behavior-environment query failed")
        raise HTTPException(status_code=500, detail=str(ex))


@app.get("/api/bedroom-temp-sleep")
async def bedroom_temp_sleep(
    user: str = Query(default="default"),
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
):
    """Overnight Home Assistant bedroom temperature vs sleep / HRV / awakenings."""
    bundle = await _require_user(user)
    s, e = _resolve_range(start, end, default_days=60)
    loop = asyncio.get_event_loop()
    try:
        result = await loop.run_in_executor(None, bundle.viz.bedroom_temp_sleep, s, e)
        result["user"] = user
        return result
    except Exception as ex:
        logger.exception("bedroom-temp-sleep query failed")
        raise HTTPException(status_code=500, detail=str(ex))


@app.get("/api/behavior-root-cause")
async def behavior_root_cause(
    user: str = Query(default="default"),
    behavior: str = Query(..., description="Behavior to root-cause"),
    lookback_hours: int = Query(default=48, ge=24, le=168),
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
):
    """Per-event 24-48h confounder scan for a logged behavior (e.g. Migraines)."""
    bundle = await _require_user(user)
    s, e = _resolve_range(start, end, default_days=180)
    loop = asyncio.get_event_loop()
    try:
        result = await loop.run_in_executor(
            None, bundle.viz.behavior_root_cause, behavior, s, e, lookback_hours
        )
        result["user"] = user
        return result
    except Exception as ex:
        logger.exception("behavior-root-cause query failed")
        raise HTTPException(status_code=500, detail=str(ex))


@app.get("/api/menstrual")
async def menstrual(
    user: str = Query(default="default"),
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
):
    """Menstrual cycle data for the requested window. Empty result if user doesn't track."""
    bundle = await _require_user(user)
    s, e = _resolve_range(start, end, default_days=90)
    if not _tracks_cycle(bundle.agent._settings):
        return {"start": s, "end": e, "tracked": False, "entries": []}
    loop = asyncio.get_event_loop()
    try:
        df = await loop.run_in_executor(None, bundle.agent._repo.query_menstrual_cycle, s, e)
        if df.empty:
            return {"start": s, "end": e, "tracked": False, "entries": []}
        return {
            "start": s,
            "end": e,
            "tracked": True,
            "entries": df.to_dict(orient="records"),
        }
    except Exception as ex:
        logger.exception("Menstrual query failed")
        raise HTTPException(status_code=500, detail=str(ex))


@app.get("/api/notes")
async def get_notes(
    user: str = Query(default="default"),
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
):
    """Return the user's free-text daily notes for the window as {date: note}."""
    bundle = await _require_user(user)
    s, e = _resolve_range(start, end, default_days=30)
    loop = asyncio.get_event_loop()
    entries = await loop.run_in_executor(
        None, bundle.agent._memory.get_daily_notes_range, s, e
    )
    return {"entries": entries, "date_range": {"start": s, "end": e}}


@app.post("/api/notes")
async def save_note(req: NoteRequest):
    """Create, update, or (with an empty body) delete a day's free-text note."""
    bundle = await _require_user(req.user)
    # daily_notes is keyed by date string; an unvalidated value becomes a junk
    # primary key that's invisible to every range query.
    try:
        datetime.strptime(req.date, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(
        None, bundle.agent._memory.upsert_daily_note, req.date, req.note
    )
    saved = bool(req.note and req.note.strip())
    return {"saved": saved, "deleted": not saved, "date": req.date}


@app.get("/api/scale/adapters")
async def scale_adapters():
    """Protocol descriptors for every known Bluetooth scale family.

    No user context needed — this only tells the browser which GATT
    UUIDs/handshake frames to use; it never touches a database.
    """
    return {"adapters": scale_descriptors()}


@app.post("/api/scale/frames")
async def scale_frames(req: ScaleFramesRequest):
    """Fold one batch of raw BLE notification frames into a reading.

    The browser is a dumb pipe: it relays every notify payload as hex and
    this decodes/accumulates them server-side. Every input here is
    untrusted (an unknown-firmware scale, a flaky connection), so nothing
    below trusts frame content, and every buffer is bounded.
    """
    bundle = await _require_user(req.user)
    adapter = get_scale_adapter(req.adapter)
    if adapter is None:
        raise HTTPException(status_code=400, detail=f"Unknown scale adapter '{req.adapter}'")
    if not isinstance(req.frames, list) or len(req.frames) > _SCALE_FRAMES_PER_REQUEST_MAX:
        raise HTTPException(
            status_code=400,
            detail=f"frames must be a list of at most {_SCALE_FRAMES_PER_REQUEST_MAX} hex strings per request",
        )

    _evict_scale_sessions()
    key = (req.user, req.session_id)
    if key not in _scale_sessions and len(_scale_sessions) >= _SCALE_SESSION_MAX_LIVE:
        # Cap the number of concurrent scan sessions, not just their size —
        # evict the least-recently-touched one to make room for this one.
        oldest_key = min(_scale_sessions, key=lambda k: _scale_sessions[k]["updated"])
        _scale_sessions.pop(oldest_key, None)
    session = _scale_sessions.setdefault(key, {"frames": [], "updated": datetime.now(timezone.utc)})

    session["frames"].extend(parse_hex_frames(req.frames))
    if len(session["frames"]) > _SCALE_SESSION_MAX_FRAMES:
        # Keep the tail — the most recent frames are the ones that matter for
        # a settled reading; the earliest live fluctuations are disposable.
        session["frames"] = session["frames"][-_SCALE_SESSION_MAX_FRAMES:]
    session["updated"] = datetime.now(timezone.utc)

    frame_count = len(session["frames"])
    identity = _resolve_user_identity(bundle.agent._settings)
    height_raw = identity.get("height_cm")
    try:
        height_cm = float(height_raw) if height_raw not in (None, "") else None
    except (TypeError, ValueError):
        height_cm = None
    age = identity.get("age")
    sex = identity.get("biological_sex") or ""
    # Env profile wins; the form fills the gaps (range-checked, untrusted).
    if height_cm is None and req.height_cm is not None and 80 <= req.height_cm <= 230:
        height_cm = float(req.height_cm)
    if age is None and req.age is not None and 10 <= req.age <= 110:
        age = int(req.age)
    if not sex and (req.sex or "").strip().lower() in ("male", "female"):
        sex = req.sex.strip().lower()

    # Conversational protocols (Fitdays full BIA): the server decides what the
    # browser writes next, from what the scale has said so far.
    writes: list[str] = []
    profile_note: str | None = None
    if adapter.descriptor.server_writes:
        from garmin_insights.scales.fitdays import ScaleProfile

        profile = None
        if height_cm is not None:
            # The profile frame's weight field must NOT carry the live reading:
            # the vendor app sends a stored weight there, and writing the live
            # one made the scale show a wrong age on its own display (confirmed
            # on hardware). Use the last saved weigh-in, resolved once per scan
            # session rather than on every frame batch.
            if "profile_weight" not in session:
                session["profile_weight"] = await asyncio.get_event_loop().run_in_executor(
                    None, _last_stored_weight, bundle
                )
            profile = ScaleProfile(height_cm=int(round(height_cm)), sex=sex or "male",
                                   name=identity.get("name") or "",
                                   profile_weight_kg=session["profile_weight"])
        else:
            profile_note = ("No height set for this user, so the scale can't start measuring. "
                            "Enter Height in the scan profile below (or set HEIGHT_CM in this user's env) and scan again.")
        plan_state = session.setdefault("plan", {})
        writes = [f.hex() for f in adapter.plan_writes(session["frames"], plan_state, profile)]

    reading = adapter.decode(session["frames"])
    if reading is None:
        return {"state": "waiting", "frame_count": frame_count, "writes": writes,
                **({"note": profile_note} if profile_note else {})}
    if not reading.stable:
        return {"state": "reading", "weight_kg": reading.weight_kg, "frame_count": frame_count,
                "writes": writes, **({"note": profile_note} if profile_note else {})}

    # Stable: compute body composition, persist locally, drop the session.
    composition: dict[str, Any] = {}
    comp_extras: dict[str, Any] = {}
    note: str | None = None
    impedance_raw = reading.extras.get("impedance_raw")
    # A segment reading low-frequency below high-frequency is physically
    # impossible (bad contact / mis-sampled sweep). Computing composition from
    # it produces a confident, wrong body-fat figure, so save the weight and
    # the raw impedance instead and say what happened.
    suspect = reading.extras.get("impedance_suspect")
    if impedance_raw and suspect:
        note = ("Electrode contact looked wrong (" + ", ".join(suspect).replace("_", " ") +
                ") — body composition skipped so a bad figure isn't saved. "
                "Weight is fine. Re-scan barefoot with dry feet, standing still.")
    elif impedance_raw and height_cm is not None:
        from garmin_insights.scales.wla37 import compute_wla37, engine_status

        loop = asyncio.get_event_loop()
        vendor = await loop.run_in_executor(
            None, lambda: compute_wla37(reading.weight_kg, height_cm, age, sex, impedance_raw)
        )
        if vendor is not None:
            composition, comp_extras = dict(vendor["metrics"]), dict(vendor["extras"])
            if age is None:
                note = "Set BIRTH_DATE for an accurate metabolic age."
        else:
            status = engine_status()
            note = ("Segmental impedance captured and saved, but Fitdays' body-composition "
                    f"engine isn't installed ({status['error']}) — weight and BMI only.")
    if not composition and height_cm is not None:
        composition = compute_body_composition(
            reading.weight_kg, reading.impedance_ohm, height_cm, float(age or 0), sex
        )
        comp_extras = composition.pop("extras", {}) if composition else {}

    _FULL_COMPOSITION_KEYS = {
        "bmi", "body_fat_pct", "body_water_pct", "muscle_mass_kg",
        "bone_mass_kg", "visceral_fat", "metabolic_age",
    }
    if note is None and not _FULL_COMPOSITION_KEYS.issubset(composition.keys()):
        if reading.extras.get("no_impedance"):
            note = "No electrode contact — stand barefoot with dry feet for body composition. Weight saved."
        elif height_cm is None or age is None or not sex:
            note = "Set HEIGHT_CM / BIRTH_DATE to compute body composition."
        elif reading.impedance_ohm is None and not impedance_raw:
            note = "Impedance not reported by the scale — weight and BMI only."
        else:
            note = "Impedance or profile values are out of the plausible range — weight and BMI only."

    if composition:
        from garmin_insights.scales.standards import enrich

        comp_extras = enrich(composition, comp_extras, reading.weight_kg, height_cm, sex, age)
    extras = {**dict(reading.extras), **comp_extras, "variant": reading.variant}
    raw_frames_hex = "\n".join(f.hex() for f in session["frames"])
    taken_at = datetime.now().isoformat(timespec="seconds")

    loop = asyncio.get_event_loop()
    reading_id = await loop.run_in_executor(
        None,
        lambda: bundle.agent._memory.save_scale_reading(
            taken_at=taken_at,
            adapter=req.adapter,
            weight_kg=reading.weight_kg,
            impedance_ohm=reading.impedance_ohm,
            bmi=composition.get("bmi"),
            body_fat_pct=composition.get("body_fat_pct"),
            body_water_pct=composition.get("body_water_pct"),
            muscle_mass_kg=composition.get("muscle_mass_kg"),
            bone_mass_kg=composition.get("bone_mass_kg"),
            visceral_fat=composition.get("visceral_fat"),
            metabolic_age=composition.get("metabolic_age"),
            extras=extras,
            raw_frames=raw_frames_hex,
        ),
    )
    _scale_sessions.pop(key, None)

    result: dict[str, Any] = {
        "state": "final",
        "reading_id": reading_id,
        "weight_kg": reading.weight_kg,
        "impedance_ohm": reading.impedance_ohm,
        "metrics": composition,
        # From the merged extras, not just the engine's: the per-segment
        # impedance comes from the protocol decoder, and the UI shows it.
        # Internal bookkeeping (raw words, ids, variant) stays out.
        "extras": {
            k: v for k, v in extras.items()
            if k not in ("composition_engine", "variant", "impedance_raw",
                         "result_timestamp", "device_id")
        },
        "frame_count": frame_count,
        # Acknowledge the result to the scale so it stores the new weight.
        "writes": writes,
    }
    if note:
        result["note"] = note
    return result


@app.get("/api/scale-readings")
async def scale_readings(
    user: str = Query(default="default"),
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
):
    """Locally-persisted scale readings for the window (never includes raw frames)."""
    bundle = await _require_user(user)
    s, e = _resolve_range(start, end, default_days=90)
    loop = asyncio.get_event_loop()
    readings = await loop.run_in_executor(
        None, bundle.agent._memory.get_scale_readings, s, e
    )
    # Ratings are derived, not stored, so older scans get them too. Uses the
    # user's current age — fine for Low/Standard/High context.
    from garmin_insights.scales.standards import enrich

    identity = _resolve_user_identity(bundle.agent._settings)
    try:
        height_cm = float(identity.get("height_cm") or 0) or None
    except (TypeError, ValueError):
        height_cm = None
    for r in readings:
        metrics = {k: r.get(k) for k in ("bmi", "body_fat_pct", "body_water_pct",
                                         "muscle_mass_kg", "visceral_fat", "metabolic_age")
                   if r.get(k) is not None}
        r["extras"] = enrich(metrics, r.get("extras") or {}, r["weight_kg"], height_cm,
                             identity.get("biological_sex"), identity.get("age"))
    return {"readings": readings, "date_range": {"start": s, "end": e}}


@app.post("/api/weigh-in")
async def upload_weigh_in(req: WeighInRequest):
    """Upload a manual body-composition weigh-in to Garmin Connect.

    Uses the OAuth tokens the fetcher maintains in this user's TOKEN_DIR, so
    no Garmin credentials pass through the browser or a third-party service.
    The reading flows back into the local DB on the next fetch cycle.
    """
    from garmin_insights.garmin_upload import GarminUploadError, upload_body_composition

    bundle = await _require_user(req.user)
    if not (20 <= req.weight_kg <= 400):
        raise HTTPException(status_code=400, detail="weight_kg must be between 20 and 400")
    # Bounds mirror the form's min/max. Beyond plausibility: out-of-range
    # values crash garminconnect's FIT integer packer, which surfaced as a
    # misleading 502 "Garmin Connect rejected the upload" for what is really
    # bad client input — and absurd-but-packable values (500 kg of muscle)
    # uploaded fine and synced back into the AI's data.
    _WEIGH_IN_BOUNDS = {
        "body_fat_pct": (0, 100), "body_water_pct": (0, 100),
        "muscle_mass_kg": (1, 150), "bone_mass_kg": (0.5, 15),
        "visceral_fat": (1, 60), "metabolic_age": (10, 120),
        "physique_rating": (1, 9), "bmi": (5, 80), "basal_met_kcal": (500, 6000),
    }
    for name, (lo, hi) in _WEIGH_IN_BOUNDS.items():
        v = getattr(req, name)
        if v is not None and not (lo <= v <= hi):
            raise HTTPException(status_code=400, detail=f"{name} must be between {lo} and {hi}")
    if req.timestamp is not None:
        try:
            ts = datetime.fromisoformat(req.timestamp)
        except ValueError:
            raise HTTPException(status_code=400, detail="timestamp must be ISO format")
        # Pre-1990 crashes the FIT uint32 date packer; future readings would
        # sit invisibly ahead of every dashboard window.
        if not (datetime(1990, 1, 1) <= ts.replace(tzinfo=None) <= datetime.now() + timedelta(days=1)):
            raise HTTPException(status_code=400, detail="timestamp must be between 1990 and now")

    user_settings = get_settings().settings_for_user(req.user)
    loop = asyncio.get_event_loop()

    # Every weigh-in must land in the local DB even if the Garmin upload
    # below fails — so this happens first, and a save failure here is logged
    # and swallowed rather than blocking the upload the user actually asked
    # for. A reading_id from the request (a prior /api/scale/frames scan)
    # means the row already exists; only a manual form submission creates
    # a new one here.
    reading_id = req.reading_id
    if reading_id is None:
        try:
            taken_at = req.timestamp or datetime.now().isoformat(timespec="seconds")
            reading_id = await loop.run_in_executor(
                None,
                lambda: bundle.agent._memory.save_scale_reading(
                    taken_at=taken_at,
                    adapter="manual",
                    weight_kg=req.weight_kg,
                    bmi=req.bmi,
                    body_fat_pct=req.body_fat_pct,
                    body_water_pct=req.body_water_pct,
                    muscle_mass_kg=req.muscle_mass_kg,
                    bone_mass_kg=req.bone_mass_kg,
                    visceral_fat=req.visceral_fat,
                    metabolic_age=req.metabolic_age,
                    physique_rating=req.physique_rating,
                ),
            )
        except Exception:
            logger.exception("Failed to save manual weigh-in as a local scale reading")
            reading_id = None

    try:
        await loop.run_in_executor(None, lambda: upload_body_composition(
            user_settings.token_dir,
            user_settings.garminconnect_email,
            timestamp=req.timestamp,
            weight_kg=req.weight_kg,
            basal_met_kcal=req.basal_met_kcal,
            percent_fat=req.body_fat_pct,
            percent_hydration=req.body_water_pct,
            muscle_mass_kg=req.muscle_mass_kg,
            bone_mass_kg=req.bone_mass_kg,
            visceral_fat_rating=req.visceral_fat,
            metabolic_age=req.metabolic_age,
            physique_rating=req.physique_rating,
            bmi=req.bmi,
        ))
    except GarminUploadError as err:
        raise HTTPException(status_code=502, detail=str(err))

    if reading_id is not None:
        try:
            await loop.run_in_executor(
                None, bundle.agent._memory.mark_scale_reading_uploaded, reading_id
            )
        except Exception:
            logger.exception("Failed to mark scale reading %s as uploaded", reading_id)

    # Backdated readings upload fine, but the fetcher only re-scans the
    # trailing RESYNC_WINDOW_DAYS (default 7) — anything older lands in
    # Garmin Connect yet never flows back into the local DB, so the user
    # would believe it was logged while the dashboard and AI never see it.
    note = None
    if req.timestamp is not None:
        resync_days = int(os.getenv("RESYNC_WINDOW_DAYS", "7") or 7)
        ts_date = datetime.fromisoformat(req.timestamp).date()
        if ts_date < (datetime.now().date() - timedelta(days=resync_days)):
            note = (
                f"Uploaded to Garmin Connect, but readings older than {resync_days} days "
                f"are outside the fetcher's automatic re-scan window and won't appear in "
                f"the local dashboard or AI data. To pull it in, run a one-off backfill: "
                f"MANUAL_START_DATE={ts_date.isoformat()} python -m garmin_grafana.garmin_fetch"
            )
    return {"uploaded": True, "weight_kg": req.weight_kg, "note": note, "reading_id": reading_id}


@app.post("/api/chat")
async def chat(body: ChatRequest):
    """Stream a chat response via Server-Sent Events with per-session history."""
    bundle = await _require_user(body.user)
    if _sessions is None:
        raise HTTPException(status_code=503, detail="Sessions not initialised")

    session_id, history, _ = _sessions.get_or_create(body.session_id, user_id=body.user)
    if not _sessions.try_begin_turn(session_id):
        raise HTTPException(
            status_code=409,
            detail="A reply is still being generated in this conversation — "
                   "wait for it to finish (or open a new chat).",
        )

    async def sse_generator() -> AsyncGenerator[str, None]:
        yield f"data: {json.dumps({'type': 'session', 'session_id': session_id, 'user': body.user})}\n\n"

        loop = asyncio.get_event_loop()
        gen = bundle.agent.chat_stream(body.message, history=history)
        sentinel = object()
        streamed_parts: list[str] = []

        def _close_and_persist() -> None:
            # Runs in a worker thread (never on the event loop — the SQLite
            # write can block up to its 10s lock timeout, and close() may run
            # generator code). Closing the agent generator FIRST matters: when
            # the browser disconnects mid-answer (page refresh), the abandoned
            # generator would otherwise sit paused forever and its exchange
            # rollback (chat_stream's finally) would never run. close() while
            # the in-flight next() is still executing in another thread raises
            # ValueError — retry until the round's API call finishes.
            for _ in range(240):  # up to ~2 min for an in-flight round
                try:
                    gen.close()
                except ValueError:  # "generator already executing"
                    time.sleep(0.5)
                    continue
                except Exception:
                    logger.warning("Agent generator close failed", exc_info=True)
                break
            try:
                assistant_text = "".join(streamed_parts).strip()
                if not assistant_text:
                    # Fallback: parse it back out of history (SDK-aware).
                    assistant_text = _extract_assistant_text(history)
                bundle.agent._memory.save_chat_memory(
                    user_id=body.user,
                    user_text=body.message,
                    assistant_text=assistant_text[:2000] if assistant_text else None,
                    tags=_extract_chat_tags(body.message),
                )
            except Exception:
                logger.warning("Failed to persist chat memory", exc_info=True)
            finally:
                _sessions.end_turn(session_id)

        try:
            while True:
                event = await loop.run_in_executor(None, next, gen, sentinel)
                if event is sentinel:
                    break
                # Capture the assistant's visible text as it streams — this is
                # the reliable source for persistence (history stores SDK block
                # objects, not dicts, which the old parser silently dropped).
                if isinstance(event, dict) and event.get("type") == "text":
                    streamed_parts.append(event.get("text", "") or "")
                yield f"data: {json.dumps(event)}\n\n"
        except Exception as e:
            logger.exception("Chat stream failed")
            yield f"data: {json.dumps({'type': 'error', 'error': str(e)})}\n\n"
        finally:
            # No yield in here: on client disconnect this generator is being
            # closed (GeneratorExit) and a yield would raise. Fire the
            # cleanup/persistence job into the executor un-awaited — awaiting
            # inside a cancelled task's finally would re-raise immediately.
            loop.run_in_executor(None, _close_and_persist)
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        sse_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@app.post("/api/chat/reset")
async def chat_reset(body: ResetRequest):
    if _sessions is None:
        raise HTTPException(status_code=503, detail="Sessions not initialised")
    _sessions.reset(body.session_id)
    return {"reset": True, "session_id": body.session_id}


@app.get("/api/chat/history")
async def chat_history(
    user: str = Query(default="default"),
    limit: int = Query(default=25, ge=1, le=100),
):
    bundle = await _require_user(user)
    loop = asyncio.get_event_loop()
    items = await loop.run_in_executor(None, bundle.agent._memory.get_recent_chat_memory, user, limit)
    return {"user": user, "count": len(items), "items": items}


@app.post("/api/scan")
async def scan(body: ScanRequest):
    bundle = await _require_user(body.user)

    from garmin_insights.agent import ALL_SCAN_FOCUSES

    if body.focus not in ALL_SCAN_FOCUSES:
        raise HTTPException(
            status_code=400,
            detail=f"focus must be one of {sorted(ALL_SCAN_FOCUSES)}",
        )

    try:
        loop = asyncio.get_event_loop()
        report = await loop.run_in_executor(
            None, bundle.agent.generate_scan_report, body.focus, "", body.start_date, body.end_date
        )
        return {
            "user": body.user,
            "focus": body.focus,
            "report": report,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as e:
        logger.error("Scan failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/scans")
async def list_scan_reports(
    user: str = Query(default="default"),
    limit: int = Query(default=10, ge=1, le=50),
    focus: str | None = Query(default=None),
):
    """Persisted AI scan reports for this user, newest first."""
    bundle = await _require_user(user)
    loop = asyncio.get_event_loop()
    try:
        reports = await loop.run_in_executor(
            None, lambda: bundle.agent.get_scan_history(limit=limit, focus=focus)
        )
        return {"user": user, "reports": reports}
    except Exception as e:
        logger.error("Scan history fetch failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/prompt/generate")
async def generate_prompt(body: PromptRequest):
    """Build a self-contained text prompt the user can paste into a free LLM.

    Includes the full system context plus a pre-fetched data snapshot, so the
    receiving chat (Claude.ai, ChatGPT, Gemini, ...) has the same picture our
    tool-calling agent would build for itself — no API tokens needed.
    """
    bundle = await _require_user(body.user)
    if not body.message and not body.focus:
        raise HTTPException(status_code=400, detail="Provide either 'message' or 'focus'")
    if body.focus:
        from garmin_insights.agent import ALL_SCAN_FOCUSES

        if body.focus not in ALL_SCAN_FOCUSES:
            raise HTTPException(
                status_code=400,
                detail=f"focus must be one of {sorted(ALL_SCAN_FOCUSES)}",
            )
    try:
        loop = asyncio.get_event_loop()
        prompt = await loop.run_in_executor(
            None,
            bundle.agent.build_portable_prompt,
            body.message,
            body.focus,
            body.start_date,
            body.end_date,
        )
        return {
            "user": body.user,
            "prompt": prompt,
            "chars": len(prompt),
            "approx_tokens": len(prompt) // 4,
        }
    except Exception as e:
        logger.exception("Prompt generation failed")
        raise HTTPException(status_code=500, detail=str(e))


# ------------------------------------------------------------------
# Entry point
# ------------------------------------------------------------------

def _build_mcp_apps(settings) -> list[tuple[str, int, Any]]:
    """(user, port, Starlette app) for each MCP_SERVERS entry that builds.

    A user that fails (unknown id, unreadable DB, missing ``mcp`` extra) is
    logged and skipped: the dashboard must come up regardless.
    """
    from garmin_insights.mcp_server import build_user_http_app, parse_mcp_servers

    try:
        specs = parse_mcp_servers(settings.mcp_servers)
    except ValueError as e:
        logger.error("Ignoring MCP_SERVERS: %s", e)
        return []
    allowed = [h.strip() for h in settings.mcp_allowed_hosts.split(",") if h.strip()]
    apps = []
    for user, port in specs:
        try:
            mcp_app = build_user_http_app(
                user,
                host=settings.mcp_host,
                allowed_hosts=allowed,
                allow_writes=settings.mcp_allow_writes,
            )
        except (Exception, SystemExit) as e:  # resolve_user_settings exits on an unknown user
            logger.error("MCP server for %s not started: %s", user, e)
            continue
        apps.append((user, port, mcp_app))
    return apps


def _serve_with_mcp(web_host: str, web_port: int, mcp_apps, mcp_host: str) -> None:
    """Run the dashboard and each user's MCP endpoint on one event loop.

    uvicorn's per-server signal capture would leave only the last server
    listening for SIGTERM, so it is switched off and one loop handler stops
    every server together. An MCP port that cannot bind is logged and
    dropped; only the dashboard's own failure ends the process.
    """
    import signal
    from contextlib import contextmanager

    import uvicorn

    class _Server(uvicorn.Server):
        @contextmanager
        def capture_signals(self):
            yield

    # Bounded graceful shutdown: an open MCP session or browser connection
    # otherwise holds the process half-stopped forever, and run-user.sh then
    # sees it as alive and never starts a replacement.
    grace = 5
    web_config = uvicorn.Config(
        app, host=web_host, port=web_port, reload=False, timeout_graceful_shutdown=grace,
    )
    servers: list[tuple[str, uvicorn.Server]] = [("web", _Server(web_config))]
    for user, port, mcp_app in mcp_apps:
        cfg = uvicorn.Config(
            mcp_app, host=mcp_host, port=port, log_config=None, access_log=False,
            timeout_graceful_shutdown=grace,
        )
        servers.append((f"mcp:{user}", _Server(cfg)))

    async def guarded(label: str, server: uvicorn.Server) -> None:
        try:
            await server.serve()
        except (OSError, SystemExit) as e:  # uvicorn exits on a port it can't bind
            if label == "web":
                raise
            logger.error("%s stopped: %s", label, e)

    async def main() -> None:
        loop = asyncio.get_running_loop()

        def stop_all() -> None:
            for _, s in servers:
                s.should_exit = True

        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop_all)
        for label, s in servers[1:]:
            logger.info("%s listening on http://%s:%s/mcp", label, mcp_host, s.config.port)
        await asyncio.gather(*(guarded(label, s) for label, s in servers))

    with asyncio.Runner(loop_factory=web_config.get_loop_factory()) as runner:
        runner.run(main())


def run_server(host: str | None = None, port: int | None = None):
    import uvicorn
    settings = get_settings()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    web_host = host or settings.web_host
    web_port = port or settings.web_port
    mcp_apps = _build_mcp_apps(settings) if settings.mcp_servers.strip() else []
    if not mcp_apps:
        uvicorn.run(
            "garmin_insights.web.app:app",
            host=web_host,
            port=web_port,
            reload=False,
        )
        return
    _serve_with_mcp(web_host, web_port, mcp_apps, settings.mcp_host)


if __name__ == "__main__":
    run_server()
