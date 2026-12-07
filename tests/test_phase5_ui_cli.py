"""Phase 5 UI consent toggle, feedback audit view, CLI, and planning isolation tests."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from streamlit.testing.v1 import AppTest

from agent import ProductivityAgent
from config import AutomationSettings
from core.factory import create_app_services
from main import _print_automation_status
from utils.clock import FixedClock

APP_FILE = str(Path(__file__).resolve().parents[1] / "app.py")
TZ = ZoneInfo("Asia/Kolkata")


def test_planning_agent_has_zero_feedback_or_email_tools(app_services, fixed_clock):
    agent = ProductivityAgent(
        task_service=app_services.task_service,
        schedule_service=app_services.schedule_service,
        clock=fixed_clock,
    )
    tool_names = set(agent.tool_registry.keys())
    assert len(tool_names) == 12
    assert {"get_daily_statistics", "get_daily_report"}.issubset(tool_names)
    assert not any(
        bad in name
        for name in tool_names
        for bad in ("feedback", "status", "email", "mail", "confirm", "activate")
    )


def test_cli_feedback_status_and_streamlit_consent_toggle(temp_db_path, monkeypatch, capsys):
    monkeypatch.setenv("AUTOMATION_ENABLED", "true")
    monkeypatch.setenv("MAIL_TRANSPORT", "fake")
    monkeypatch.setenv("EMAIL_LLM_ENABLED", "false")

    services = create_app_services(db_path=temp_db_path, init_db=True)
    _print_automation_status(services)
    captured = capsys.readouterr()
    assert "email_llm_enabled=False" in captured.out

    at = AppTest.from_file(APP_FILE, default_timeout=15)
    at.run()
    assert not at.exception

    consent_btn = next(b for b in at.button if b.label == "Grant Email LLM Consent")
    consent_btn.click().run()
    assert not at.exception
    assert services.feedback_service.effective_email_llm_enabled() is True

    revoke_btn = next(b for b in at.button if b.label == "Revoke Email LLM Consent")
    revoke_btn.click().run()
    assert not at.exception
    assert services.feedback_service.effective_email_llm_enabled() is False
