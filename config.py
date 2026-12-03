"""Application configuration with lazy credential and path validation."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DATA_DIR = BASE_DIR / "data"
DEFAULT_GROQ_MODEL = "openai/gpt-oss-120b"
DEFAULT_TIMEZONE = "Asia/Kolkata"


def get_groq_api_key() -> str:
    """Return configured Groq API key or raise ValueError lazily."""
    key = (os.getenv("GROQ_API_KEY") or "").strip()
    if not key:
        raise ValueError("GROQ_API_KEY is not configured.")
    return key


def get_groq_model() -> str:
    """Return configured Groq model name."""
    model = (os.getenv("GROQ_MODEL") or "").strip()
    return model or DEFAULT_GROQ_MODEL


def get_timezone_name() -> str:
    """Return configured IANA timezone name and validate it."""
    tz_name = (os.getenv("APP_TIMEZONE") or "").strip() or DEFAULT_TIMEZONE
    try:
        ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Invalid APP_TIMEZONE: {tz_name!r}") from exc
    return tz_name


def get_database_path(db_path: Path | str | None = None) -> Path:
    """Resolve database path from argument, DATABASE_PATH env var, or default."""
    if db_path is not None:
        return Path(db_path)
    env_path = (os.getenv("DATABASE_PATH") or "").strip()
    if env_path:
        return Path(env_path)
    return DEFAULT_DATA_DIR / "productivity.db"


@dataclass(frozen=True)
class AppSettings:
    """Injected runtime configuration snapshot."""

    database_path: Path
    timezone_name: str
    groq_model: str

    @classmethod
    def from_env(cls, db_path: Path | str | None = None) -> AppSettings:
        return cls(
            database_path=get_database_path(db_path),
            timezone_name=get_timezone_name(),
            groq_model=get_groq_model(),
        )


# Safe import-time defaults (never raise on missing GROQ_API_KEY or touch disk).
GROQ_MODEL = get_groq_model()
APP_TIMEZONE = (os.getenv("APP_TIMEZONE") or "").strip() or DEFAULT_TIMEZONE
DATA_DIR = DEFAULT_DATA_DIR
DATABASE_PATH = get_database_path()
