"""Strict minute-precision time parsing and duration validation."""

from __future__ import annotations

import re
from datetime import time
from typing import Any

from core.errors import TimeParseError, ValidationError

_CANONICAL_HMS_RE = re.compile(r"^(\d{2}):(\d{2}):(\d{2})$")
_AMPM_RE = re.compile(r"^(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)$", re.IGNORECASE)
_HM_24_RE = re.compile(r"^(\d{1,2})[:.](\d{2})$")
_BARE_HOUR_RE = re.compile(r"^(\d{1,2})$")

_VAGUE_TIME_PHRASES = {
    "morning",
    "in the morning",
    "afternoon",
    "in the afternoon",
    "evening",
    "in the evening",
    "night",
    "at night",
    "tonight",
    "late",
    "later",
    "soon",
    "early",
    "after dinner",
    "after lunch",
    "after breakfast",
    "before dinner",
    "before lunch",
    "before bed",
    "around dinner",
    "sometime today",
    "whenever",
}


def is_vague_time_expression(value: str) -> bool:
    """Return True if the string represents an ambiguous/vague natural-language time."""
    if not isinstance(value, str):
        return False
    normalized = " ".join(value.strip().lower().split())
    if not normalized:
        return False
    if normalized in _VAGUE_TIME_PHRASES:
        return True
    for phrase in (
        "at night",
        "in the morning",
        "in the afternoon",
        "in the evening",
        "after dinner",
        "after lunch",
        "before bed",
    ):
        if phrase in normalized:
            return True
    return False


def is_ambiguous_bare_hour(value: str) -> bool:
    """Return True if the string is a bare integer 1..12 without AM/PM or minutes."""
    if not isinstance(value, str):
        return False
    raw = value.strip()
    match = _BARE_HOUR_RE.fullmatch(raw)
    if not match:
        return False
    hour = int(match.group(1))
    return 1 <= hour <= 12


def parse_time(value: str | time) -> time:
    """Parse a supported local time expression into a minute-precision naive datetime.time.

    Accepted forms:
      - datetime.time (naive, second == 0, microsecond == 0)
      - 'HH:MM:00' canonical persisted time (seconds must be 00)
      - 'HH:MM', 'H:MM', 'HH.MM', 'H.MM' (24-hour, 00:00..23:59)
      - '9 am', '9am', '6.30pm', '6:30 pm', '12 am', '12 pm' (12-hour 1..12)
      - '14', '9', '0', '23' (bare numeric 24-hour 0..23)
      - 'noon', 'midnight'
    """
    if isinstance(value, bool):
        raise TimeParseError("Boolean is not a valid time.")

    if isinstance(value, time):
        if value.tzinfo is not None or value.second != 0 or value.microsecond != 0:
            raise TimeParseError(
                "Use local time with minute precision (no seconds or timezone)."
            )
        return time(hour=value.hour, minute=value.minute)

    if not isinstance(value, str):
        raise TimeParseError("Time must be a string in HH:MM or 12-hour format.")

    raw = value.strip()
    if not raw:
        raise TimeParseError("Time cannot be empty.")

    if is_vague_time_expression(raw):
        raise TimeParseError(
            f"'{raw}' is too vague. Specify an exact time such as '09:00' or '9:00 PM'."
        )

    lowered = raw.lower()
    if lowered in {"noon", "12 noon"}:
        return time(12, 0)
    if lowered in {"midnight", "12 midnight"}:
        return time(0, 0)

    # Reject timezone markers or offsets explicitly
    if any(
        token in lowered
        for token in ("utc", "gmt", "ist", "est", "pst", "z", "+", "-")
    ):
        raise TimeParseError(
            f"Time '{raw}' must be local minute-precision without timezone suffix."
        )

    # 1. Canonical DB 'HH:MM:SS'
    match = _CANONICAL_HMS_RE.fullmatch(raw)
    if match:
        hour, minute, second = (
            int(match.group(1)),
            int(match.group(2)),
            int(match.group(3)),
        )
        if second != 0:
            raise TimeParseError(
                f"Time '{raw}' includes nonzero seconds; use minute precision."
            )
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise TimeParseError(f"Time '{raw}' is out of 00:00-23:59 range.")
        return time(hour, minute)

    # 2. 12-hour am/pm
    match = _AMPM_RE.fullmatch(raw)
    if match:
        hour = int(match.group(1))
        minute = int(match.group(2)) if match.group(2) is not None else 0
        meridiem = match.group(3).lower()
        if not (1 <= hour <= 12):
            raise TimeParseError(
                f"Time '{raw}' is invalid for 12-hour AM/PM format."
            )
        if not (0 <= minute <= 59):
            raise TimeParseError(f"Invalid minutes in time '{raw}'.")
        if meridiem == "am":
            hour_24 = 0 if hour == 12 else hour
        else:
            hour_24 = 12 if hour == 12 else hour + 12
        return time(hour_24, minute)

    # 3. 24-hour HH:MM or HH.MM
    match = _HM_24_RE.fullmatch(raw)
    if match:
        hour = int(match.group(1))
        minute = int(match.group(2))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise TimeParseError(
                f"Time '{raw}' is out of 00:00-23:59 range."
            )
        return time(hour, minute)

    # 4. Bare numeric 24-hour integer (0..23)
    match = _BARE_HOUR_RE.fullmatch(raw)
    if match:
        hour = int(match.group(1))
        if not (0 <= hour <= 23):
            raise TimeParseError(
                f"Time '{raw}' is out of 00:00-23:59 range."
            )
        return time(hour, 0)

    raise TimeParseError(
        f"Unrecognized time '{raw}'. Use formats like '09:00', '14:30', or '2:30 PM'."
    )


def format_time_hhmm(value: time) -> str:
    """Format a datetime.time as canonical 'HH:MM'."""
    parsed = parse_time(value)
    return f"{parsed.hour:02d}:{parsed.minute:02d}"


def format_time_hms(value: time) -> str:
    """Format a datetime.time as canonical SQLite 'HH:MM:00'."""
    parsed = parse_time(value)
    return f"{parsed.hour:02d}:{parsed.minute:02d}:00"


def format_time_12h(value: time) -> str:
    """Format a datetime.time as human-friendly '09:00 AM'."""
    parsed = parse_time(value)
    return parsed.strftime("%I:%M %p")


def validate_duration_minutes(value: Any) -> int:
    """Validate duration is a strict integer in [1, 1440], rejecting bools and floats."""
    if isinstance(value, bool):
        raise ValidationError("Duration must be an integer number of minutes, not a boolean.")
    if isinstance(value, float):
        raise ValidationError("Duration must be a whole integer number of minutes.")
    if isinstance(value, str):
        raw = value.strip()
        if not raw or not raw.isdigit():
            raise ValidationError("Duration must be a positive integer number of minutes.")
        value = int(raw)
    if not isinstance(value, int):
        raise ValidationError("Duration must be an integer number of minutes.")
    if value <= 0 or value > 1440:
        raise ValidationError("Duration must be between 1 and 1440 minutes.")
    return value
