"""Phase 4 automation enrollment, reminder content, misfire, lifecycle, and cutoff freeze tests."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from config import AutomationSettings
from core.errors import (
    AutomationConfigError,
    CutoffExceededError,
    ScheduleLockedError,
    StaleDraftError,
)
from core.factory import create_app_services, create_worker_runtime
from integrations.fake_mail import FakeMailTransport
from models.automation import AutomationEventState, OutboxState
from models.schedule import ScheduleStatus
from models.task import TaskStatus
from utils.clock import FixedClock

TZ = ZoneInfo("Asia/Kolkata")


def _enabled_settings(db_path) -> AutomationSettings:
    return AutomationSettings(
        database_path=db_path,
        timezone_name="Asia/Kolkata",
        automation_enabled=True,
        mail_transport="fake",
        feature_level=4,
        gmail_account="agent@local.test",
        recipient_email="user@local.test",
    )


def test_r01_r02_draft_has_zero_events_and_confirm_enroll_is_atomic_and_idempotent(temp_db_path):
    clock = FixedClock(datetime(2026, 12, 3, 8, 0, tzinfo=TZ))
    settings = _enabled_settings(temp_db_path)
    services = create_app_services(
        clock=clock,
        db_path=temp_db_path,
        automation_settings=settings,
    )

    services.task_service.add_task("DSA", 60, preferred_start_time="09:00")
    draft, _ = services.schedule_service.create_schedule("09:00", "18:00")

    # R01: Draft schedule creates zero automation events or outbox rows
    assert services.automation_repository.get_day_by_date(clock.today()) is None
    assert services.mail_repository.list_for_date(clock.today()) == []

    # R02: Confirmation + enrollment is atomic and idempotent on replay
    confirmed, already = services.schedule_service.confirm_schedule(
        draft.id,
        expected_date=clock.today(),
        operation_id="op-confirm-1",
        enroll_automation=True,
    )
    assert already is False
    assert confirmed.status == ScheduleStatus.CONFIRMED

    day = services.automation_repository.get_day_by_schedule_id(confirmed.id)
    assert day is not None
    assert day.feature_level == settings.feature_level
    events = services.automation_repository.get_events_for_schedule(confirmed.id)
    assert len(events) == 5  # REMINDER, TASK_START, TASK_END, FINAL_FEEDBACK_REQUEST, DAY_CUTOFF

    # Replay with same operation_id and direct repeated confirm_schedule create no duplicates
    confirmed2, already2 = services.schedule_service.confirm_schedule(
        draft.id,
        expected_date=clock.today(),
        operation_id="op-confirm-1",
        enroll_automation=True,
    )
    assert already2 is False or confirmed2.id == confirmed.id
    assert len(services.automation_repository.get_events_for_schedule(confirmed.id)) == 5

    # Direct repeated confirmation without operation_id is also idempotent
    _, already3 = services.schedule_service.confirm_schedule(
        draft.id,
        expected_date=clock.today(),
        enroll_automation=True,
    )
    assert already3 is True
    assert len(services.automation_repository.get_events_for_schedule(confirmed.id)) == 5


def test_explicit_activation_rejects_disabled_historical_and_post_cutoff(temp_db_path):
    clock = FixedClock(datetime(2026, 12, 3, 8, 30, tzinfo=TZ))
    disabled_settings = AutomationSettings(
        database_path=temp_db_path,
        timezone_name="Asia/Kolkata",
        automation_enabled=False,
        mail_transport="fake",
    )
    services = create_app_services(
        clock=clock,
        db_path=temp_db_path,
        automation_settings=disabled_settings,
    )
    services.task_service.add_task("DSA", 60, preferred_start_time="09:00")
    draft, _ = services.schedule_service.create_schedule("09:00", "18:00")

    # Confirmed without enrollment when disabled
    confirmed, _ = services.schedule_service.confirm_schedule(draft.id)
    assert services.automation_repository.get_day_by_schedule_id(confirmed.id) is None

    with pytest.raises(AutomationConfigError):
        services.automation_service.activate_confirmed_today()

    # Now enable automation and verify post-cutoff activation is rejected
    enabled = _enabled_settings(temp_db_path)
    clock.advance_to(datetime(2026, 12, 3, 23, 59, tzinfo=TZ))
    enabled_services = create_app_services(
        clock=clock,
        db_path=temp_db_path,
        automation_settings=enabled,
    )
    with pytest.raises(CutoffExceededError):
        enabled_services.automation_service.activate_confirmed_today()

    # Next day historical day is not autoactivated and activate_confirmed_today finds no schedule
    clock.advance_to(datetime(2026, 12, 4, 8, 0, tzinfo=TZ))
    assert enabled_services.automation_repository.list_unfrozen_days() == []
    with pytest.raises(Exception):
        enabled_services.automation_service.activate_confirmed_today()


def test_r03_r04_r05_r07_r09_r10_full_reminder_content_and_lifecycle(temp_db_path):
    clock = FixedClock(datetime(2026, 12, 3, 8, 30, tzinfo=TZ))
    settings = _enabled_settings(temp_db_path)
    services = create_app_services(
        clock=clock,
        db_path=temp_db_path,
        automation_settings=settings,
    )
    fake_mail = FakeMailTransport(clock=clock, configured_account="agent@local.test")
    worker = create_worker_runtime(
        settings=settings,
        clock=clock,
        mail_transport=fake_mail,
        init_db=False,
    )

    # Adjacent tasks: T1 09:00-10:00, T2 10:00-11:00, T3 18:00-19:00
    t1 = services.task_service.add_task("DSA", 60, preferred_start_time="09:00").task
    t2 = services.task_service.add_task("Class", 60, preferred_start_time="10:00").task
    t3 = services.task_service.add_task("Gym", 60, preferred_start_time="18:00").task
    draft, _ = services.schedule_service.create_schedule("09:00", "22:00")
    confirmed, _ = services.schedule_service.confirm_schedule(draft.id, enroll_automation=True)

    # 08:45 -> before first reminder due (08:50): 0 sends
    clock.advance_to(datetime(2026, 12, 3, 8, 45, tzinfo=TZ))
    worker.run_once()
    assert len(fake_mail.sent_messages) == 0

    # R03: 08:50 -> first reminder sent, introductory only (no feedback request)
    clock.advance_to(datetime(2026, 12, 3, 8, 50, tzinfo=TZ))
    worker.run_once()
    assert len(fake_mail.sent_messages) == 1
    msg1 = fake_mail.sent_messages[0]
    assert "DSA" in msg1.subject
    assert "Awaiting feedback on ended earlier tasks" not in msg1.body_text
    assert "not active yet" in msg1.body_text
    assert t1.id not in msg1.body_text  # no raw UUID in prose

    # 09:00 -> T1 starts -> IN_PROGRESS
    clock.advance_to(datetime(2026, 12, 3, 9, 0, tzinfo=TZ))
    worker.run_once()
    assert services.task_repository.get_by_id(t1.id).status == TaskStatus.IN_PROGRESS

    # R05: 09:50 -> T2 reminder while adjacent T1 is STILL in its scheduled window (09:00-10:00)!
    clock.advance_to(datetime(2026, 12, 3, 9, 50, tzinfo=TZ))
    worker.run_once()
    assert len(fake_mail.sent_messages) == 2
    msg2 = fake_mail.sent_messages[1]
    assert "Class" in msg2.subject
    assert "still in its scheduled window" in msg2.body_text
    assert "Awaiting feedback on ended earlier tasks" not in msg2.body_text

    # 10:00 -> T1 ends -> AWAITING_FEEDBACK (never auto-incomplete), T2 starts -> IN_PROGRESS
    clock.advance_to(datetime(2026, 12, 3, 10, 0, tzinfo=TZ))
    worker.run_once()
    assert services.task_repository.get_by_id(t1.id).status == TaskStatus.AWAITING_FEEDBACK
    assert services.task_repository.get_by_id(t2.id).status == TaskStatus.IN_PROGRESS

    # 11:00 -> T2 ends -> AWAITING_FEEDBACK; schedule still CONFIRMED until last task end (19:00)
    clock.advance_to(datetime(2026, 12, 3, 11, 0, tzinfo=TZ))
    worker.run_once()
    assert services.task_repository.get_by_id(t2.id).status == TaskStatus.AWAITING_FEEDBACK
    assert services.schedule_service.get_schedule().status == ScheduleStatus.CONFIRMED

    # R04: 17:50 -> T3 reminder asks for BOTH earlier ended unconfirmed tasks (DSA and Class)
    clock.advance_to(datetime(2026, 12, 3, 17, 50, tzinfo=TZ))
    worker.run_once()
    assert len(fake_mail.sent_messages) == 3
    msg3 = fake_mail.sent_messages[2]
    assert "Gym" in msg3.subject
    assert "Awaiting feedback on ended earlier tasks" in msg3.body_text
    assert "DSA" in msg3.body_text
    assert "Class" in msg3.body_text

    # R07 & R09: 19:00 -> last task ends (NOT window end 22:00) -> schedule transitions confirmed->ended & final check-in sent once
    clock.advance_to(datetime(2026, 12, 3, 19, 0, tzinfo=TZ))
    worker.run_once()
    assert len(fake_mail.sent_messages) == 4
    msg4 = fake_mail.sent_messages[3]
    assert "Final Task Check-In" in msg4.subject
    assert "Gym" in msg4.body_text

    ended_sched = services.schedule_service.get_schedule()
    assert ended_sched.status == ScheduleStatus.ENDED
    assert ended_sched.end_time == draft.end_time
    assert len(ended_sched.tasks) == 3

    # Running worker again does not resend final request
    worker.run_once()
    assert len(fake_mail.sent_messages) == 4

    # R09: Structural modification on ended schedule still blocked by DB trigger
    raw = sqlite3.connect(str(temp_db_path))
    try:
        with pytest.raises(sqlite3.IntegrityError, match="locked"):
            raw.execute("UPDATE tasks SET name = 'Tampered' WHERE id = ?", (t1.id,))
    finally:
        raw.close()

    # 23:59 -> DAY_CUTOFF freezes the day; no more task status updates allowed
    clock.advance_to(datetime(2026, 12, 3, 23, 59, tzinfo=TZ))
    worker.run_once()
    frozen_day = services.automation_repository.get_day_by_schedule_id(confirmed.id)
    assert frozen_day.frozen_at is not None
    with pytest.raises(sqlite3.IntegrityError, match="frozen"):
        services.task_repository.update_status_and_feedback(
            t3.id, TaskStatus.COMPLETED, "Late", clock.now_utc()
        )


def test_r06_late_activation_and_outage_misfire_rules(temp_db_path):
    # Activate at 08:54 for 09:00 task (between reminder due 08:50 and start 09:00) -> send with honest 6m
    clock = FixedClock(datetime(2026, 12, 3, 8, 54, tzinfo=TZ))
    settings = _enabled_settings(temp_db_path)
    services = create_app_services(
        clock=clock,
        db_path=temp_db_path,
        automation_settings=settings,
    )
    fake_mail = FakeMailTransport(clock=clock, configured_account="agent@local.test")
    worker = create_worker_runtime(
        settings=settings,
        clock=clock,
        mail_transport=fake_mail,
        init_db=False,
    )

    t1 = services.task_service.add_task("Morning Task", 30, preferred_start_time="09:00").task
    t2 = services.task_service.add_task("Noon Task", 60, preferred_start_time="12:00").task
    draft, _ = services.schedule_service.create_schedule("09:00", "18:00")
    confirmed, _ = services.schedule_service.confirm_schedule(draft.id, enroll_automation=True)

    # First tick at 08:54 sends immediate reminder saying "6 minute(s)"
    worker.run_once()
    assert len(fake_mail.sent_messages) == 1
    assert "6 minute(s)" in fake_mail.sent_messages[0].body_text

    # Simulate worker outage spanning 11:50-12:05 (past T2 start 12:00) -> T2 reminder MUST be skipped!
    clock.advance_to(datetime(2026, 12, 3, 12, 5, tzinfo=TZ))
    worker.run_once()
    assert len(fake_mail.sent_messages) == 1  # NO stale T2 reminder sent!
    events = services.automation_repository.get_events_for_schedule(confirmed.id)
    t2_rem = next(
        e for e in events if e.task_id == t2.id and e.event_kind.value == "REMINDER"
    )
    assert t2_rem.state == AutomationEventState.SKIPPED
    assert t2_rem.error_code == "STALE_REMINDER_AFTER_START"
    assert services.task_repository.get_by_id(t1.id).status == TaskStatus.AWAITING_FEEDBACK
    assert services.task_repository.get_by_id(t2.id).status == TaskStatus.IN_PROGRESS
