"""Configuration loaded from .env file using pydantic-settings."""

from __future__ import annotations

import logging
from pathlib import Path
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

_VALID_EFFORT = {"low", "medium", "high", "xhigh", "max"}


def _parse_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


class Settings(BaseSettings):
    """All application settings, loaded from environment / .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Database (single-user fallback / default user DB)
    sqlite_db_path: str = "garmin.db"

    # User identity (shown in the web UI; derived from the Garmin login)
    garminconnect_email: str = ""
    display_name: str = ""
    biological_sex: str = ""

    # Garmin token store (same directory the fetcher maintains). Used by the
    # weigh-in upload endpoint to push body composition to Garmin Connect.
    token_dir: str = ""

    # Body profile for the scale-scan composition formulas. Age is derived
    # from birth_date (YYYY-MM-DD) so it never goes stale.
    height_cm: str = ""
    birth_date: str = ""

    # Display units for CGM glucose payloads ("mmol" or "mgdl", case-insensitive).
    glucose_units: str = "mmol"

    # Directory containing per-user env files (e.g. users/dan.env). Looked up
    # by settings_for_user() to resolve the right display name / email / sex.
    users_dir: str = "users"

    # AI provider: "auto" (uses Gemini when GEMINI_API_KEY is set, else Anthropic),
    # "gemini", or "anthropic".
    ai_provider: str = "auto"

    # Claude / Anthropic
    anthropic_api_key: str = ""
    claude_model: str = "claude-sonnet-5"

    # Gemini (used for meal photo estimates + AI chat/scans when GEMINI_API_KEY is set)
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_chat_model: str = ""  # optional override for chat/scans; defaults to gemini_model
    # Reasoning depth / cost lever for adaptive-thinking models: one of
    # low | medium | high | xhigh | max. Lower effort = fewer thinking/output
    # tokens = lower cost (output tokens are the pricey side), at the cost of
    # shallower analysis. Ignored on the legacy budget-thinking models, which
    # don't support the effort parameter.
    #
    # Env var is INSIGHTS_EFFORT, NOT CLAUDE_EFFORT: Claude Code sets
    # CLAUDE_EFFORT=xhigh in its own shell, so a CLAUDE_EFFORT-named setting
    # would be silently overridden to xhigh whenever the server is (re)started
    # from a Claude Code session — the opposite of the intended low default.
    claude_effort: str = Field(default="low", validation_alias="INSIGHTS_EFFORT")

    @field_validator("claude_effort")
    @classmethod
    def _normalize_effort(cls, v: str) -> str:
        # Coerce a bad/typo'd value to "low" rather than 400 every API call.
        v = (v or "").strip().lower()
        return v if v in _VALID_EFFORT else "low"

    # Web server
    web_host: str = "0.0.0.0"
    web_port: int = 8080

    # MCP servers hosted inside the web process (optional). Comma-separated
    # "user_id:port" pairs, e.g. "dan:8765,helen:8766": each user gets its own
    # streamable-HTTP MCP endpoint at http://<host>:<port>/mcp, served by the
    # web server's event loop instead of a separate process (each standalone
    # MCP process re-loaded numpy/pandas — ~95 MB apiece on the Pi).
    mcp_servers: str = ""
    mcp_host: str = "0.0.0.0"
    # Extra allowed Host headers (comma-separated), e.g. "192.168.4.148:*".
    # localhost / 127.0.0.1 / pi5 are always allowed.
    mcp_allowed_hosts: str = ""
    mcp_allow_writes: bool = False

    # Scheduler
    scan_times: str = "06:00,12:00,18:00,22:00"

    # Multi-user mode (optional): comma-separated "user_id:db_path" pairs.
    # When empty, the app runs single-user with sqlite_db_path as the
    # "default" user. Example: USERS="dan:/data/dan.db,helen:/data/helen.db"
    users: str = ""

    @property
    def normalised_glucose_units(self) -> str:
        """Normalised glucose unit preference: ``'mgdl'`` or ``'mmol'``."""
        return "mgdl" if (self.glucose_units or "").strip().lower() in ("mgdl", "mg/dl") else "mmol"

    @property
    def active_provider(self) -> str:
        """Resolved chat/scan AI provider: ``'gemini'`` or ``'anthropic'``."""
        p = (self.ai_provider or "auto").strip().lower()
        if p == "gemini":
            return "gemini"
        if p == "anthropic":
            return "anthropic"
        return "gemini" if (self.gemini_api_key or "").strip() else "anthropic"

    @property
    def active_model(self) -> str:
        """Model ID currently active for chat & scans."""
        if self.active_provider == "gemini":
            return (self.gemini_chat_model or self.gemini_model or "gemini-3.5-flash-lite").strip()
        return self.claude_model

    @property
    def scan_time_list(self) -> list[str]:
        return [t.strip() for t in self.scan_times.split(",") if t.strip()]

    @property
    def user_map(self) -> dict[str, str]:
        """Parse USERS env var into {user_id: db_path}.

        Falls back to {"default": sqlite_db_path} when USERS is empty.
        """
        if not self.users.strip():
            return {"default": self.sqlite_db_path}

        result: dict[str, str] = {}
        for entry in self.users.split(","):
            entry = entry.strip()
            if not entry or ":" not in entry:
                continue
            user_id, db_path = entry.split(":", 1)
            user_id = user_id.strip()
            db_path = db_path.strip()
            if user_id and db_path:
                result[user_id] = db_path
        if not result:
            return {"default": self.sqlite_db_path}
        return result

    def _user_env_path(self, user_id: str) -> Path | None:
        """Locate users/<user_id>.env. ``users_dir`` defaults to the relative
        path "users", but the server may be launched from any cwd (cron's
        @reboot runs from $HOME), so also try the repo root this package was
        installed from (editable installs only — the candidate simply won't
        exist for site-packages installs)."""
        base = Path(self.users_dir)
        candidates = [base]
        if not base.is_absolute():
            repo_root = Path(__file__).resolve().parents[3]
            candidates.append(repo_root / base)
        for d in candidates:
            p = d / f"{user_id}.env"
            if p.is_file():
                return p
        return None

    def settings_for_user(self, user_id: str) -> "Settings":
        """Return a copy of these settings with the user's DB path AND their
        identity fields (display name, email, biological sex) overlaid from
        users/<user_id>.env so each user gets the right header + AI persona."""
        db_path = self.user_map.get(user_id)
        if not db_path:
            raise ValueError(f"Unknown user: {user_id}")
        updates: dict[str, str] = {"sqlite_db_path": db_path}
        multi_user = bool(self.users.strip())
        if multi_user:
            # The base process env belongs to whichever user launched the web
            # server (START_WEB=true). Another user must NEVER inherit that
            # identity — a missing/unreadable users/<id>.env would otherwise
            # silently stamp the server owner's name and biological sex onto
            # this user's data (wrong AI persona, wrong reference ranges).
            updates["display_name"] = ""
            updates["garminconnect_email"] = ""
            updates["biological_sex"] = ""
            # Same rule for the token store: inheriting the server owner's
            # TOKEN_DIR would upload this user's weigh-ins to the wrong
            # Garmin account.
            updates["token_dir"] = ""
            updates["height_cm"] = ""
            updates["birth_date"] = ""
            updates["glucose_units"] = "mmol"
        env_path = self._user_env_path(user_id)
        if env_path is None:
            if multi_user:
                logger.warning(
                    "users/%s.env not found (users_dir=%r, cwd=%s) — user '%s' "
                    "gets no display name / email / biological sex. Create the "
                    "file or set USERS_DIR to an absolute path.",
                    user_id, self.users_dir, Path.cwd(), user_id,
                )
            return self.model_copy(update=updates)
        per_user = _parse_env_file(env_path)
        if per_user.get("DISPLAY_NAME"):
            updates["display_name"] = per_user["DISPLAY_NAME"]
        if per_user.get("GARMINCONNECT_EMAIL"):
            updates["garminconnect_email"] = per_user["GARMINCONNECT_EMAIL"]
        if per_user.get("BIOLOGICAL_SEX"):
            updates["biological_sex"] = per_user["BIOLOGICAL_SEX"]
        if per_user.get("TOKEN_DIR"):
            updates["token_dir"] = per_user["TOKEN_DIR"]
        if per_user.get("HEIGHT_CM"):
            updates["height_cm"] = per_user["HEIGHT_CM"]
        if per_user.get("BIRTH_DATE"):
            updates["birth_date"] = per_user["BIRTH_DATE"]
        if per_user.get("GLUCOSE_UNITS"):
            updates["glucose_units"] = per_user["GLUCOSE_UNITS"]
        if per_user.get("AI_PROVIDER"):
            updates["ai_provider"] = per_user["AI_PROVIDER"]
        if per_user.get("GEMINI_API_KEY"):
            updates["gemini_api_key"] = per_user["GEMINI_API_KEY"]
        if per_user.get("GEMINI_MODEL"):
            updates["gemini_model"] = per_user["GEMINI_MODEL"]
        if per_user.get("GEMINI_CHAT_MODEL"):
            updates["gemini_chat_model"] = per_user["GEMINI_CHAT_MODEL"]
        return self.model_copy(update=updates)


def get_settings() -> Settings:
    """Return a Settings instance."""
    return Settings()
