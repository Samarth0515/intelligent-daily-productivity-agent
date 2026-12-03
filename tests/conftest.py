"""Shared isolated test fixtures — never touches data/productivity.db or live network."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from langchain_core.messages import AIMessage

from core.factory import AppServices, create_app_services
from utils.clock import FixedClock


class ScriptedFakeModel:
    """Deterministic fake chat model supporting bind_tools and scripted responses/exceptions."""

    def __init__(self, script: list[Any]):
        self._script = list(script)
        self.invocations: list[list[Any]] = []
        self.bound_tools: list[Any] = []

    def bind_tools(self, tools: list[Any]) -> ScriptedFakeModel:
        self.bound_tools = list(tools)
        return self

    def invoke(self, messages: list[Any]) -> AIMessage:
        self.invocations.append(list(messages))
        if not self._script:
            raise AssertionError("ScriptedFakeModel ran out of scripted responses.")
        item = self._script.pop(0)
        if callable(item) and not isinstance(item, AIMessage):
            item = item(messages)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture
def fixed_clock() -> FixedClock:
    return FixedClock(
        datetime(2026, 12, 3, 10, 0, tzinfo=ZoneInfo("Asia/Kolkata")),
        timezone_name="Asia/Kolkata",
    )


@pytest.fixture
def temp_db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_file = tmp_path / "test_productivity.db"
    monkeypatch.setenv("DATABASE_PATH", str(db_file))
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setenv("APP_TIMEZONE", "Asia/Kolkata")
    return db_file


@pytest.fixture
def app_services(temp_db_path: Path, fixed_clock: FixedClock) -> AppServices:
    return create_app_services(clock=fixed_clock, db_path=temp_db_path, init_db=True)
