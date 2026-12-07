"""Tests for Phase 6 read-only report tools, agent chat query grounding, CLI commands, and UI."""

from __future__ import annotations

import json
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from langchain_core.messages import AIMessage
from streamlit.testing.v1 import AppTest

from agent import ProductivityAgent
from config import AutomationSettings
from core.execution import MUTATION_TOOLS, READ_ONLY_TOOLS
from core.factory import create_app_services, create_worker_runtime
from integrations.fake_mail import FakeMailTransport
from main import _print_daily_report, _print_daily_statistics
from utils.clock import FixedClock

APP_FILE = str(Path(__file__).resolve().parents[1] / "app.py")
TZ = ZoneInfo("Asia/Kolkata")


class _ToolScriptModel:
    def __init__(self, responses):
        self.responses = list(responses)

    def bind_tools(self, _tools):
        return self

    def invoke(self, _messages):
        return self.responses.pop(0)


def test_read_only_tools_and_agent_grounding(tmp_path):
    assert {"get_daily_statistics", "get_daily_report"}.issubset(READ_ONLY_TOOLS)
    assert "get_daily_statistics" not in MUTATION_TOOLS
    assert "get_daily_report" not in MUTATION_TOOLS

    clock = FixedClock(datetime(2026, 12, 3, 19, 20, tzinfo=TZ))
    db_path = tmp_path / "tools.db"
    settings = AutomationSettings(
        automation_enabled=True,
        mail_transport="fake",
        feature_level=6,
        timezone_name="Asia/Kolkata",
        recipient_email="user@local.test",
        gmail_account="agent@local.test",
        database_path=db_path,
    )
    fake = FakeMailTransport(clock=clock, configured_account="agent@local.test")
    services = create_app_services(
        clock=clock, db_path=db_path, init_db=True, automation_settings=settings
    )
    services.task_service.add_task(
        name="DSA", duration_minutes=60, preferred_start_time=time(9, 0)
    )
    draft, _ = services.schedule_service.create_schedule(
        start_time=time(9, 0), end_time=time(17, 0)
    )
    services.schedule_service.confirm_schedule(draft.id, enroll_automation=True)

    # Generate v1 fallback report
    worker = create_worker_runtime(
        clock=clock, db_path=db_path, init_db=False, settings=settings, mail_transport=fake
    )
    worker.run_once()

    scripted = _ToolScriptModel(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {"id": "tc1", "name": "get_daily_statistics", "args": {}},
                    {"id": "tc2", "name": "get_daily_report", "args": {"version": 1}},
                ],
            ),
            AIMessage(
                content="Your live report shows v1 (generated) with 0/1 completed tasks (0.0%)."
            ),
        ]
    )
    agent = ProductivityAgent(
        model=scripted,
        task_service=services.task_service,
        schedule_service=services.schedule_service,
        report_service=services.report_service,
        clock=clock,
        db_path=db_path,
    )
    reply = agent.run("Show my daily statistics and report")
    assert "0/1" in reply or "0.0%" in reply
    assert len(agent.last_execution.receipts) == 2

    # Missing version error test
    missing = agent.tool_registry["get_daily_report"].invoke({"version": 99})
    if isinstance(missing, str):
        missing = json.loads(missing)
    assert missing["success"] is False


def test_cli_stats_report_and_streamlit_daily_report_tab(tmp_path, monkeypatch, capsys):
    clock = FixedClock(datetime(2026, 12, 3, 20, 0, tzinfo=TZ))
    db_path = tmp_path / "ui_cli.db"
    monkeypatch.setenv("DATABASE_PATH", str(db_path))
    monkeypatch.setenv("AUTOMATION_ENABLED", "true")
    monkeypatch.setenv("MAIL_TRANSPORT", "fake")
    monkeypatch.setenv("REPORT_LLM_ENABLED", "false")
    monkeypatch.setenv("TIMEZONE", "Asia/Kolkata")

    settings = AutomationSettings.from_env(db_path=db_path)
    fake = FakeMailTransport(clock=clock, configured_account="agent@local.test")
    services = create_app_services(
        clock=clock, db_path=db_path, init_db=True, automation_settings=settings
    )
    services.task_service.add_task(
        name="Study", duration_minutes=90, preferred_start_time=time(9, 0)
    )
    draft, _ = services.schedule_service.create_schedule(
        start_time=time(9, 0), end_time=time(17, 0)
    )
    services.schedule_service.confirm_schedule(draft.id, enroll_automation=True)

    worker = create_worker_runtime(
        clock=clock, db_path=db_path, init_db=False, settings=settings, mail_transport=fake
    )
    worker.run_once()

    _print_daily_statistics(services)
    _print_daily_report(services, "1")
    out = capsys.readouterr().out
    assert "Planned Minutes Completed: 0 min / 90 planned min" in out
    assert "Daily Productivity Report" in out
    assert "Showing v1" in out

    # Streamlit UI test: check Daily Report tab toggle + download button without live network calls
    at = AppTest.from_file(APP_FILE, default_timeout=15)
    at.run()
    assert not at.exception
    toggle_btn = next(b for b in at.button if b.label == "Grant Report LLM Consent")
    toggle_btn.click().run()
    assert not at.exception
    assert services.report_service.effective_report_llm_enabled() is True
    revoke_btn = next(b for b in at.button if b.label == "Revoke Report LLM Consent")
    revoke_btn.click().run()
    assert not at.exception
    assert services.report_service.effective_report_llm_enabled() is False
