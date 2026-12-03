"""Tests for time normalization and duration validation."""

from datetime import time

import pytest

from core.errors import TimeParseError, ValidationError
from utils.time_parser import (
    format_time_12h,
    format_time_hhmm,
    format_time_hms,
    is_ambiguous_bare_hour,
    is_vague_time_expression,
    parse_time,
    validate_duration_minutes,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("9 am", time(9, 0)),
        ("9am", time(9, 0)),
        ("6.30pm", time(18, 30)),
        ("9.00", time(9, 0)),
        ("22.00", time(22, 0)),
        ("14", time(14, 0)),
        ("09:00", time(9, 0)),
        ("12 am", time(0, 0)),
        ("12 pm", time(12, 0)),
        ("noon", time(12, 0)),
        ("midnight", time(0, 0)),
        ("09:00:00", time(9, 0)),
        (time(17, 45), time(17, 45)),
    ],
)
def test_parse_time_supported_formats(raw, expected):
    assert parse_time(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "22 pm",
        "13 pm",
        "0 am",
        "25:00",
        "24:00",
        "12:70",
        "09:00 UTC",
        "09:00 IST",
        "09:00Z",
        "09:00+05:30",
        "09:00:30",
        "1 4",
        "at night",
        "after dinner",
        "morning",
        time(9, 0, 15),
    ],
)
def test_parse_time_rejects_malformed_and_vague(raw):
    with pytest.raises(TimeParseError):
        parse_time(raw)


def test_parse_time_rejects_bool_and_non_string():
    with pytest.raises(TimeParseError):
        parse_time(True)  # type: ignore[arg-type]
    with pytest.raises(TimeParseError):
        parse_time(900)  # type: ignore[arg-type]


def test_ambiguity_helpers_distinguish_conversational_ambiguity():
    assert is_ambiguous_bare_hour("6") is True
    assert is_ambiguous_bare_hour("12") is True
    assert is_ambiguous_bare_hour("14") is False
    assert is_ambiguous_bare_hour("6pm") is False
    assert is_vague_time_expression("at night") is True
    assert is_vague_time_expression("after dinner") is True
    assert is_vague_time_expression("21:00") is False


def test_time_formatting_helpers():
    assert format_time_hhmm(time(9, 5)) == "09:05"
    assert format_time_hms(time(9, 5)) == "09:05:00"
    assert format_time_12h(time(17, 0)) == "05:00 PM"


def test_validate_duration_minutes_strict():
    assert validate_duration_minutes(1) == 1
    assert validate_duration_minutes(1440) == 1440
    for bad in (True, False, 1.5, 0, -10, 1441, "30.5", "abc", None):
        with pytest.raises(ValidationError):
            validate_duration_minutes(bad)
