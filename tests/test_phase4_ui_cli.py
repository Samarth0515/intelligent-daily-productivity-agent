"""Phase 4 UI (Streamlit AppTest) and CLI enrollment/activation/status tests."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from streamlit.testing.v1 import AppTest

from config import AutomationSettings
from core.factory import create_app_services
from main import handle_activate_command, handle_confirm_command
from utils.clock import FixedClock

APP_FILE = str(Path(__file__).resolve().parents[1] / "app.py")
TZ = ZoneInfo("Asia/Kolkata")


def test_cli_enroll_activate_and_status(temp_db_path, monkeypatch):
    clock = FixedClock(datetime(2026, 12, 3, 8, 30, tzinfo=TZ))
    disabled_cfg = AutomationSettings(
        database_path=temp_db_path,
        timezone_name="Asia/Kolkata",
        automation_enabled=False,
        mail_transport="fake",
    )
    services_disabled = create_app_services(
        clock=clock, db_path=temp_db_path, automation_settings=disabled_cfg
    )
    services_disabled.task_service.add_task("DSA", 60, preferred_start_time="09:00")
    draft, _ = services_disabled.schedule_service.create_schedule("09:00", "18:00")

    monkeypatch.setattr("builtins.input", lambda _: "y")
    msg1 = handle_confirm_command(services_disabled, "")
    assert "confirmed and locked" in msg1.lower()
    assert "not enrolled" in msg1.lower()

    # Enable automation and explicitly activate today's already-confirmed schedule
    enabled_cfg = AutomationSettings(
        database_path=temp_db_path,
        timezone_name="Asia/Kolkata",
        automation_enabled=True,
        mail_transport="fake",
    )
    services_enabled = create_app_services(
        clock=clock, db_path=temp_db_path, automation_settings=enabled_cfg
    )
    act_msg = handle_activate_command(services_enabled)
    assert "activated reminder automation" in act_msg.lower()
    assert services_enabled.automation_repository.get_day_by_schedule_id(draft.id) is not None


def test_streamlit_phase4_confirm_with_enrollment_and_no_background_worker(
    temp_db_path, monkeypatch
):
    monkeypatch.setenv("AUTOMATION_ENABLED", "true")
    monkeypatch.setenv("MAIL_TRANSPORT", "fake")

    live_services = create_app_services(db_path=temp_db_path, init_db=True)
    live_services.task_service.add_task("Phase 4 Task", 15, preferred_start_time="23:30")
    draft, _ = live_services.schedule_service.create_schedule("00:00", "23:55")

    at = AppTest.from_file(APP_FILE, default_timeout=15)
    at.run()
    assert not at.exception

    # Confirm Schedule button enrolls when AUTOMATION_ENABLED=true and checkbox checked
    confirm_btn = next(b for b in at.button if b.label == "Confirm Schedule")
    confirm_btn.click().run()
    assert not at.exception

    day = live_services.automation_repository.get_day_by_date(live_services.clock.today())
    # If test happens to run at or after 23:59 local time, cutoff guard blocks activation;
    # otherwise enrollment succeeds without starting any background scheduler in Streamlit.
    if live_services.clock.local_time().hour < 23 or (
        live_services.clock.local_time().hour == 23
        and live_services.clock.local_time().minute < 59
    ):
        assert day is not None
        assert day.feature_level == live_services.automation_settings.feature_level
        assert live_services.automation_repository.get_lease() is None
