"""Application configuration with lazy credential and path validation."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DATA_DIR = BASE_DIR / "data"
DEFAULT_GROQ_MODEL = "openai/gpt-oss-120b"
DEFAULT_TIMEZONE = "Asia/Kolkata"
CURRENT_AUTOMATION_FEATURE_LEVEL = 6

_EMAIL_RE = re.compile(r"^[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+$")


def _parse_bool_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    lowered = raw.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean value for {name}: {raw!r}")


def _parse_int_env(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid integer value for {name}: {raw!r}") from exc
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}.")
    return value


def _parse_float_env(name: str, default: float, *, minimum: float = 0.1) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid numeric value for {name}: {raw!r}") from exc
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}.")
    return value


def validate_email_address(value: str, *, field_name: str = "email") -> str:
    """Validate and normalize a plain email address without header control chars."""
    cleaned = (value or "").strip()
    if any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        raise ValueError(f"Invalid {field_name}: control characters are forbidden.")
    if not _EMAIL_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid {field_name} address: {cleaned!r}")
    return cleaned.lower()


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


@dataclass(frozen=True)
class AutomationSettings:
    """Injected Phase 4+ automation, Gmail OAuth, and worker runtime configuration."""

    database_path: Path
    timezone_name: str
    automation_enabled: bool = False
    mail_transport: Literal["fake", "gmail"] = "fake"
    gmail_credentials_path: Path = BASE_DIR / "credentials.json"
    gmail_token_path: Path = BASE_DIR / "token.json"
    gmail_account: str = ""
    recipient_email: str = ""
    email_llm_enabled: bool = False
    report_llm_enabled: bool = False
    tick_interval_seconds: int = 5
    poll_interval_seconds: int = 30
    network_timeout_seconds: float = 15.0
    max_send_attempts: int = 5
    retry_backoff_base_seconds: int = 30
    retry_backoff_max_seconds: int = 300
    lease_ttl_seconds: int = 45
    log_level: str = "INFO"
    retention_days: int = 30
    store_reply_excerpt: bool = False
    max_inbound_bytes: int = 16384
    max_inbound_chars: int = 4000
    max_inbound_attempts: int = 4
    feature_level: int = CURRENT_AUTOMATION_FEATURE_LEVEL

    @classmethod
    def from_env(cls, db_path: Path | str | None = None) -> AutomationSettings:
        automation_enabled = _parse_bool_env("AUTOMATION_ENABLED", default=False)
        raw_transport = (os.getenv("MAIL_TRANSPORT") or "fake").strip().lower()
        if raw_transport not in {"fake", "gmail"}:
            raise ValueError(
                f"Invalid MAIL_TRANSPORT: {raw_transport!r}. Expected 'fake' or 'gmail'."
            )
        transport: Literal["fake", "gmail"] = (
            "gmail" if raw_transport == "gmail" else "fake"
        )

        cred_raw = (os.getenv("GMAIL_CREDENTIALS_PATH") or "").strip()
        token_raw = (os.getenv("GMAIL_TOKEN_PATH") or "").strip()
        gmail_credentials_path = (
            Path(cred_raw) if cred_raw else BASE_DIR / "credentials.json"
        )
        gmail_token_path = Path(token_raw) if token_raw else BASE_DIR / "token.json"

        raw_account = (os.getenv("GMAIL_ACCOUNT") or "").strip()
        gmail_account = (
            validate_email_address(raw_account, field_name="GMAIL_ACCOUNT")
            if raw_account
            else ""
        )
        raw_recipient = (os.getenv("PRODUCTIVITY_USER_EMAIL") or "").strip()
        recipient_email = (
            validate_email_address(
                raw_recipient, field_name="PRODUCTIVITY_USER_EMAIL"
            )
            if raw_recipient
            else ""
        )

        tick_interval = _parse_int_env("WORKER_TICK_INTERVAL_SECONDS", 5, minimum=1)
        poll_interval = _parse_int_env("WORKER_POLL_INTERVAL_SECONDS", 30, minimum=5)
        network_timeout = _parse_float_env("MAIL_TIMEOUT_SECONDS", 15.0, minimum=1.0)
        max_attempts = _parse_int_env("MAIL_MAX_ATTEMPTS", 5, minimum=1)
        backoff_base = _parse_int_env("MAIL_RETRY_BACKOFF_BASE_SECONDS", 30, minimum=1)
        backoff_max = _parse_int_env("MAIL_RETRY_BACKOFF_MAX_SECONDS", 300, minimum=1)
        lease_ttl = _parse_int_env(
            "WORKER_LEASE_TTL_SECONDS",
            max(45, int(network_timeout * 2) + 15),
            minimum=5,
        )
        retention_days = _parse_int_env("AUTOMATION_RETENTION_DAYS", 30, minimum=1)
        store_reply_excerpt = _parse_bool_env(
            "AUTOMATION_STORE_REPLY_EXCERPT", default=False
        )
        max_inbound_bytes = _parse_int_env(
            "AUTOMATION_MAX_INBOUND_BYTES", 16384, minimum=512
        )
        max_inbound_chars = _parse_int_env(
            "AUTOMATION_MAX_INBOUND_CHARS", 4000, minimum=200
        )
        max_inbound_attempts = _parse_int_env(
            "AUTOMATION_MAX_INBOUND_ATTEMPTS", 4, minimum=1
        )
        log_level = (os.getenv("LOG_LEVEL") or "INFO").strip().upper() or "INFO"

        return cls(
            database_path=get_database_path(db_path),
            timezone_name=get_timezone_name(),
            automation_enabled=automation_enabled,
            mail_transport=transport,
            gmail_credentials_path=gmail_credentials_path,
            gmail_token_path=gmail_token_path,
            gmail_account=gmail_account,
            recipient_email=recipient_email,
            email_llm_enabled=_parse_bool_env("EMAIL_LLM_ENABLED", default=False),
            report_llm_enabled=_parse_bool_env("REPORT_LLM_ENABLED", default=False),
            tick_interval_seconds=tick_interval,
            poll_interval_seconds=poll_interval,
            network_timeout_seconds=network_timeout,
            max_send_attempts=max_attempts,
            retry_backoff_base_seconds=backoff_base,
            retry_backoff_max_seconds=max(backoff_base, backoff_max),
            lease_ttl_seconds=max(lease_ttl, int(network_timeout) + 5),
            log_level=log_level,
            retention_days=retention_days,
            store_reply_excerpt=store_reply_excerpt,
            max_inbound_bytes=max_inbound_bytes,
            max_inbound_chars=max_inbound_chars,
            max_inbound_attempts=max_inbound_attempts,
            feature_level=CURRENT_AUTOMATION_FEATURE_LEVEL,
        )

    def validate_for_activation(self) -> tuple[str, str]:
        """Validate required settings before enrolling a day; returns (sender, recipient)."""
        if not self.automation_enabled:
            raise ValueError(
                "Reminder automation is disabled (AUTOMATION_ENABLED=false)."
            )
        if self.mail_transport == "gmail":
            if not self.gmail_account:
                raise ValueError(
                    "GMAIL_ACCOUNT must be configured when MAIL_TRANSPORT=gmail."
                )
            if not self.recipient_email:
                raise ValueError(
                    "PRODUCTIVITY_USER_EMAIL must be configured when MAIL_TRANSPORT=gmail."
                )
            return self.gmail_account, self.recipient_email

        sender = self.gmail_account or "fake-agent@local.test"
        recipient = self.recipient_email or "user@local.test"
        return sender, recipient


# Safe import-time defaults (never raise on missing GROQ_API_KEY or touch disk).
GROQ_MODEL = get_groq_model()
APP_TIMEZONE = (os.getenv("APP_TIMEZONE") or "").strip() or DEFAULT_TIMEZONE
DATA_DIR = DEFAULT_DATA_DIR
DATABASE_PATH = get_database_path()
