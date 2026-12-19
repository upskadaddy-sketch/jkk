"""Centralized environment-driven configuration for SINISTER FAST PANEL."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def _parse_int(name: str, default: int, minimum: int | None = None, maximum: int | None = None) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        value = default
    else:
        try:
            value = int(raw)
        except ValueError:
            value = default
    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def _parse_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def normalize_database_url(url: str) -> str:
    """Normalize Heroku/Render legacy postgres:// scheme for psycopg/psycopg2."""
    cleaned = url.strip()
    if cleaned.startswith("postgres://"):
        return "postgresql://" + cleaned[len("postgres://") :]
    return cleaned


@dataclass(frozen=True)
class Config:
    APP_NAME: str = "SINISTER FAST PANEL"
    APP_VERSION: str = "3.0.0"

    # Server
    HOST: str = "0.0.0.0"
    PORT: int = 5000
    DEBUG: bool = False

    # Security
    SECRET_KEY: str = ""
    SESSION_ENCRYPTION_KEY: str = ""
    PANEL_ADMIN_PASSWORD: str = ""
    SESSION_COOKIE_SECURE: bool = False
    SESSION_COOKIE_HTTPONLY: bool = True
    SESSION_COOKIE_SAMESITE: str = "Lax"

    # Database
    DATABASE_URL: str = ""
    SQLITE_PATH: str = ""

    # Conservative platform-compliant defaults & pacing safeguards
    MIN_MESSAGE_DELAY: int = 5
    MAX_MESSAGE_DELAY: int = 3600
    DEFAULT_MESSAGE_DELAY: int = 20

    MIN_FAST_DELAY: int = 5
    DEFAULT_FAST_DELAY: int = 12

    MIN_RENAME_DELAY: int = 10
    MAX_RENAME_DELAY: int = 3600
    DEFAULT_RENAME_DELAY: int = 45

    DUPLICATE_MESSAGE_WINDOW_SEC: int = 60
    MIN_INTER_OP_GAP_SEC: int = 2

    MIN_PAUSE_AFTER: int = 1
    MAX_PAUSE_AFTER: int = 50
    DEFAULT_PAUSE_AFTER: int = 5

    MIN_PAUSE_DURATION: int = 15
    MAX_PAUSE_DURATION: int = 7200
    DEFAULT_PAUSE_DURATION: int = 60

    MAX_TASK_OPERATIONS: int = 50
    DEFAULT_TASK_OPERATIONS: int = 15

    MAX_TASK_CYCLES: int = 50
    DEFAULT_TASK_CYCLES: int = 5

    MAX_MESSAGE_LENGTH: int = 1000
    MAX_GROUP_TITLE_LENGTH: int = 100
    MAX_FETCH_PAGES: int = 50
    MAX_FETCH_GROUPS_PER_RUN: int = 500
    REQUEST_TIMEOUT: int = 30

    # Flags
    USING_EPHEMERAL_SECRET: bool = False
    USING_LOCAL_SQLITE_ON_RENDER: bool = False


def load_config() -> Config:
    """Build runtime Config from environment variables."""
    env_secret = os.environ.get("SECRET_KEY", "").strip()
    using_ephemeral_secret = not bool(env_secret)
    secret_key = env_secret or secrets.token_hex(32)

    enc_key = os.environ.get("SESSION_ENCRYPTION_KEY", "").strip()
    admin_password = os.environ.get("PANEL_ADMIN_PASSWORD", "").strip()

    raw_db_url = os.environ.get("DATABASE_URL", "").strip()
    database_url = normalize_database_url(raw_db_url) if raw_db_url else ""

    default_sqlite = str(BASE_DIR / "data" / "sinister_fast_panel.db")
    sqlite_path = os.environ.get("SQLITE_PATH", "").strip() or default_sqlite

    is_render = _parse_bool("RENDER", False) or bool(os.environ.get("RENDER_SERVICE_ID", "").strip())
    using_local_sqlite_on_render = bool(
        is_render and not database_url.startswith("postgresql://") and not sqlite_path.startswith("/var/data")
    )

    cookie_secure_default = is_render or _parse_bool("FORCE_HTTPS_COOKIES", False)

    return Config(
        APP_NAME="SINISTER FAST PANEL",
        APP_VERSION="3.0.0",
        HOST=os.environ.get("HOST", "0.0.0.0").strip() or "0.0.0.0",
        PORT=_parse_int("PORT", 5000, minimum=1, maximum=65535),
        DEBUG=_parse_bool("FLASK_DEBUG", False),
        SECRET_KEY=secret_key,
        SESSION_ENCRYPTION_KEY=enc_key,
        PANEL_ADMIN_PASSWORD=admin_password,
        SESSION_COOKIE_SECURE=_parse_bool("SESSION_COOKIE_SECURE", cookie_secure_default),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        DATABASE_URL=database_url,
        SQLITE_PATH=sqlite_path,
        MIN_MESSAGE_DELAY=_parse_int("MIN_MESSAGE_DELAY", 5, minimum=5, maximum=300),
        MAX_MESSAGE_DELAY=_parse_int("MAX_MESSAGE_DELAY", 3600, minimum=60, maximum=86400),
        DEFAULT_MESSAGE_DELAY=_parse_int("DEFAULT_MESSAGE_DELAY", 20, minimum=5, maximum=3600),
        MIN_FAST_DELAY=_parse_int("MIN_FAST_DELAY", 5, minimum=5, maximum=300),
        DEFAULT_FAST_DELAY=_parse_int("DEFAULT_FAST_DELAY", 12, minimum=5, maximum=3600),
        MIN_RENAME_DELAY=_parse_int("MIN_RENAME_DELAY", 10, minimum=10, maximum=600),
        MAX_RENAME_DELAY=_parse_int("MAX_RENAME_DELAY", 3600, minimum=60, maximum=86400),
        DEFAULT_RENAME_DELAY=_parse_int("DEFAULT_RENAME_DELAY", 45, minimum=10, maximum=3600),
        DUPLICATE_MESSAGE_WINDOW_SEC=_parse_int("DUPLICATE_MESSAGE_WINDOW_SEC", 60, minimum=0, maximum=3600),
        MIN_INTER_OP_GAP_SEC=_parse_int("MIN_INTER_OP_GAP_SEC", 2, minimum=0, maximum=60),
        MIN_PAUSE_AFTER=_parse_int("MIN_PAUSE_AFTER", 1, minimum=1, maximum=50),
        MAX_PAUSE_AFTER=_parse_int("MAX_PAUSE_AFTER", 50, minimum=1, maximum=100),
        DEFAULT_PAUSE_AFTER=_parse_int("DEFAULT_PAUSE_AFTER", 5, minimum=1, maximum=50),
        MIN_PAUSE_DURATION=_parse_int("MIN_PAUSE_DURATION", 15, minimum=15, maximum=3600),
        MAX_PAUSE_DURATION=_parse_int("MAX_PAUSE_DURATION", 7200, minimum=60, maximum=86400),
        DEFAULT_PAUSE_DURATION=_parse_int("DEFAULT_PAUSE_DURATION", 60, minimum=15, maximum=7200),
        MAX_TASK_OPERATIONS=_parse_int("MAX_TASK_OPERATIONS", 50, minimum=1, maximum=100),
        DEFAULT_TASK_OPERATIONS=_parse_int("DEFAULT_TASK_OPERATIONS", 15, minimum=1, maximum=50),
        MAX_TASK_CYCLES=_parse_int("MAX_TASK_CYCLES", 50, minimum=1, maximum=200),
        DEFAULT_TASK_CYCLES=_parse_int("DEFAULT_TASK_CYCLES", 5, minimum=1, maximum=50),
        MAX_MESSAGE_LENGTH=1000,
        MAX_GROUP_TITLE_LENGTH=100,
        MAX_FETCH_PAGES=_parse_int("MAX_FETCH_PAGES", 50, minimum=1, maximum=100),
        MAX_FETCH_GROUPS_PER_RUN=_parse_int("MAX_FETCH_GROUPS_PER_RUN", 500, minimum=10, maximum=1000),
        REQUEST_TIMEOUT=_parse_int("REQUEST_TIMEOUT", 30, minimum=10, maximum=120),
        USING_EPHEMERAL_SECRET=using_ephemeral_secret,
        USING_LOCAL_SQLITE_ON_RENDER=using_local_sqlite_on_render,
    )
