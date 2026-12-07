"""Tests for Phase 4 AutomationSettings, DST validation, and safe imports."""

from __future__ import annotations

import importlib
from datetime import date, time

import pytest

import config
from core.errors import TimeParseError
from integrations.gmail_client import build_plain_text_mime
from models.automation import MailKind, MailSendRequest
from utils.clock import day_cutoff_utc, local_date_time_to_utc


def test_automation_settings_defaults_and_validation(monkeypatch, tmp_path):
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **kw: False)
    for key in (
        "AUTOMATION_ENABLED",
        "MAIL_TRANSPORT",
        "GMAIL_ACCOUNT",
        "PRODUCTIVITY_USER_EMAIL",
        "EMAIL_LLM_ENABLED",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "auto.db"))

    settings = config.AutomationSettings.from_env()
    assert settings.automation_enabled is False
    assert settings.mail_transport == "fake"
    assert settings.email_llm_enabled is False
    assert settings.feature_level == config.CURRENT_AUTOMATION_FEATURE_LEVEL
    assert settings.lease_ttl_seconds > settings.network_timeout_seconds

    with pytest.raises(ValueError, match="AUTOMATION_ENABLED=false"):
        settings.validate_for_activation()

    monkeypatch.setenv("AUTOMATION_ENABLED", "true")
    monkeypatch.setenv("MAIL_TRANSPORT", "gmail")
    gmail_missing = config.AutomationSettings.from_env()
    with pytest.raises(ValueError, match="GMAIL_ACCOUNT"):
        gmail_missing.validate_for_activation()

    monkeypatch.setenv("GMAIL_ACCOUNT", "Sender@Example.com")
    monkeypatch.setenv("PRODUCTIVITY_USER_EMAIL", "User@Example.com")
    gmail_ok = config.AutomationSettings.from_env()
    assert gmail_ok.validate_for_activation() == (
        "sender@example.com",
        "user@example.com",
    )


def test_config_rejects_header_injection_and_invalid_transport(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "auto.db"))
    monkeypatch.setenv("MAIL_TRANSPORT", "smtp")
    with pytest.raises(ValueError, match="MAIL_TRANSPORT"):
        config.AutomationSettings.from_env()

    monkeypatch.setenv("MAIL_TRANSPORT", "fake")
    monkeypatch.setenv("GMAIL_ACCOUNT", "bad\r\n@example.com")
    with pytest.raises(ValueError, match="control characters"):
        config.AutomationSettings.from_env()


def test_dst_nonexistent_and_ambiguous_times_rejected():
    # America/New_York spring forward on 2026-03-08 skips 02:00-02:59
    with pytest.raises(ValueError, match="does not exist"):
        local_date_time_to_utc(
            date(2026, 3, 8),
            time(2, 30),
            "America/New_York",
            reject_ambiguous_dst=True,
        )

    # America/New_York fall back on 2026-11-01 repeats 01:00-01:59
    with pytest.raises(ValueError, match="ambiguous"):
        local_date_time_to_utc(
            date(2026, 11, 1),
            time(1, 30),
            "America/New_York",
            reject_ambiguous_dst=True,
        )

    # Unambiguous cutoff 23:59 succeeds
    cutoff = day_cutoff_utc(date(2026, 12, 3), "Asia/Kolkata")
    assert cutoff.isoformat() == "2026-12-03T18:29:00+00:00"


def test_runtime_modules_import_without_auth_or_network(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    for mod_name in (
        "config",
        "models.automation",
        "integrations.gmail_auth",
        "integrations.gmail_client",
        "integrations.fake_mail",
        "core.worker_runtime",
        "worker",
        "services.automation_service",
        "services.lifecycle_service",
        "services.reminder_service",
        "services.outbox_service",
    ):
        importlib.import_module(mod_name)


def test_mime_builder_rejects_header_injection():
    req = MailSendRequest(
        sender_account="agent@example.com",
        recipient_email="user@example.com",
        subject="Reminder\r\nBcc: evil@attacker.com",
        body_text="Hello",
        rfc_message_id="<abc@example.com>",
        correlation_marker="PDAY-1",
        mail_kind=MailKind.REMINDER,
        local_date=date(2026, 12, 3),
    )
    with pytest.raises(Exception, match="control characters"):
        build_plain_text_mime(req)
