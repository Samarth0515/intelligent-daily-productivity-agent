"""Streamlit AppTest smoke and CLI approval parity tests."""

from __future__ import annotations

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from core.factory import create_app_services
from main import handle_confirm_command

APP_FILE = str(Path(__file__).resolve().parents[1] / "app.py")


def test_cli_confirm_parity_and_stale_rejection(app_services, monkeypatch):
    app_services.task_service.add_task("DSA", 120)
    draft1, _ = app_services.schedule_service.create_schedule("09:00", "18:00")
    draft2, _ = app_services.schedule_service.create_schedule("09:00", "19:00")

    # Stale ID rejected via CLI helper
    with pytest.raises(Exception, match="changed"):
        handle_confirm_command(app_services, draft1.id)

    # Interactive confirmation with 'n' cancels cleanly
    monkeypatch.setattr("builtins.input", lambda _: "n")
    cancel_msg = handle_confirm_command(app_services, "")
    assert "cancelled" in cancel_msg.lower()

    # Interactive confirmation with 'y' confirms latest reviewed ID
    monkeypatch.setattr("builtins.input", lambda _: "y")
    ok_msg = handle_confirm_command(app_services, "")
    assert "confirmed and locked" in ok_msg.lower()
    assert app_services.schedule_service.get_schedule().id == draft2.id


def test_streamlit_apptest_smoke_reset_confirm_and_preferences(temp_db_path):
    # Use SystemClock to match Streamlit app.py's runtime clock on any calendar date
    live_services = create_app_services(db_path=temp_db_path, init_db=True)
    live_services.task_service.add_task("Class", 180, preferred_start_time="15:00")
    draft, _ = live_services.schedule_service.create_schedule("09:00", "22:00")

    at = AppTest.from_file(APP_FILE, default_timeout=10)
    at.run()
    assert not at.exception

    # Sidebar "New conversation" preserves stored tasks & schedule
    new_conv_btn = next(b for b in at.button if b.label == "New conversation")
    new_conv_btn.click().run()
    assert not at.exception
    assert len(live_services.task_service.get_tasks()) == 1
    assert live_services.schedule_service.get_schedule().id == draft.id

    # Clicking Confirm Schedule confirms the rendered draft
    confirm_btn = next(b for b in at.button if b.label == "Confirm Schedule")
    confirm_btn.click().run()
    assert not at.exception
    assert live_services.schedule_service.get_schedule().status.value == "confirmed"
