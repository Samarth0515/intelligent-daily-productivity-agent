"""Safe structured logging with secret and raw-payload redaction."""

from __future__ import annotations

import logging
import os
import re
from typing import Any

_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE)
_GROQ_KEY_RE = re.compile(r"\bgsk_[A-Za-z0-9_]{10,}\b")
_GOOGLE_ACCESS_RE = re.compile(r"\bya29\.[A-Za-z0-9\-._~+/]+=*")
_GOOGLE_REFRESH_RE = re.compile(r"\b1//[A-Za-z0-9\-._~+/]+=*")
_SECRET_KEYS = {
    "api_key",
    "groq_api_key",
    "authorization",
    "token",
    "access_token",
    "refresh_token",
    "client_secret",
    "credentials",
    "secret",
    "password",
    "failed_generation",
    "raw_prompt",
    "raw_mime",
    "raw_body",
    "email_body",
    "body_text",
    "user_input",
}


def get_logger(name: str = "productivity_agent") -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler()
        formatter = logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
        )
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    debug_enabled = os.getenv("AGENT_DEBUG_LOG", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    logger.setLevel(logging.DEBUG if debug_enabled else logging.INFO)
    return logger


def redact_text(value: str) -> str:
    """Redact potential secrets or bearer tokens from text."""
    text = _BEARER_RE.sub(r"\1[REDACTED]", value)
    text = _GROQ_KEY_RE.sub("[REDACTED_KEY]", text)
    text = _GOOGLE_ACCESS_RE.sub("[REDACTED_OAUTH_TOKEN]", text)
    text = _GOOGLE_REFRESH_RE.sub("[REDACTED_REFRESH_TOKEN]", text)
    configured_key = (os.getenv("GROQ_API_KEY") or "").strip()
    if configured_key and len(configured_key) >= 6:
        text = text.replace(configured_key, "[REDACTED_KEY]")
    return text


def redact_dict(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a shallowly redacted copy of structured log metadata."""
    cleaned: dict[str, Any] = {}
    for key, val in payload.items():
        lowered = key.lower()
        if lowered in _SECRET_KEYS or "key" in lowered or "secret" in lowered or "token" in lowered:
            cleaned[key] = "[REDACTED]"
        elif isinstance(val, str):
            cleaned[key] = redact_text(val)
        elif isinstance(val, dict):
            cleaned[key] = redact_dict(val)
        else:
            cleaned[key] = val
    return cleaned


def log_event(
    logger: logging.Logger,
    event: str,
    *,
    level: int = logging.INFO,
    **fields: Any,
) -> None:
    """Log safe structured operational metadata without raw prompts, args, or secrets."""
    safe_fields = redact_dict(fields)
    parts = [f"event={event}"]
    for k, v in safe_fields.items():
        parts.append(f"{k}={v!r}")
    logger.log(level, " ".join(parts))
