"""Phase 4 worker lease/fencing, outbox retry/unknown reconciliation, and APScheduler tests."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from config import AutomationSettings
from core.errors import ErrorCode, WorkerLeaseLostError
from core.factory import create_app_services, create_worker_runtime
from database.connection import write_connection
from integrations.fake_mail import FakeMailTransport
from models.automation import OutboxState, WorkerStatus
from utils.clock import FixedClock, format_utc_iso
from worker import build_blocking_scheduler, main as worker_main

TZ = ZoneInfo("Asia/Kolkata")


def _setup_ready_reminder(temp_db_path, *, clock: FixedClock, settings: AutomationSettings):
    services = create_app_services(
        clock=clock,
        db_path=temp_db_path,
        automation_settings=settings,
    )
    services.task_service.add_task("DSA", 60, preferred_start_time="09:00")
    draft, _ = services.schedule_service.create_schedule("09:00", "18:00")
    confirmed, _ = services.schedule_service.confirm_schedule(draft.id, enroll_automation=True)
    return services, confirmed


def test_r08_singleton_worker_lease_fencing_and_restart_no_duplicate(temp_db_path):
    clock = FixedClock(datetime(2026, 12, 3, 8, 50, tzinfo=TZ))
    settings = AutomationSettings(
        database_path=temp_db_path,
        timezone_name="Asia/Kolkata",
        automation_enabled=True,
        mail_transport="fake",
        lease_ttl_seconds=45,
    )
    services, confirmed = _setup_ready_reminder(
        temp_db_path, clock=clock, settings=settings
    )
    fake_mail = FakeMailTransport(clock=clock)

    worker1 = create_worker_runtime(
        settings=settings, clock=clock, mail_transport=fake_mail, init_db=False, owner_id="worker-1"
    )
    worker2 = create_worker_runtime(
        settings=settings, clock=clock, mail_transport=fake_mail, init_db=False, owner_id="worker-2"
    )

    # worker1 acquires lease and keeps it unreleased (simulating active owner)
    lease1 = services.automation_repository.acquire_or_renew_lease("worker-1", clock.now_utc(), 45)
    assert lease1.fencing_token == 1

    # worker2 cannot steal active lease
    with pytest.raises(WorkerLeaseLostError):
        worker2.run_once()

    # Release worker1 lease, then worker2 runs and sends exactly once
    assert services.automation_repository.release_lease("worker-1", 1, clock.now_utc()) is True
    res2 = worker2.run_once()
    assert res2.emails_sent == 1
    assert res2.fencing_token == 2
    assert len(fake_mail.sent_messages) == 1
    worker2.release_lease()

    # Restarted worker3 runs again -> zero duplicate outbox/sends
    worker3 = create_worker_runtime(
        settings=settings, clock=clock, mail_transport=fake_mail, init_db=False, owner_id="worker-3"
    )
    res3 = worker3.run_once()
    assert res3.emails_sent == 0
    assert len(fake_mail.sent_messages) == 1
    assert len(services.mail_repository.list_for_schedule(confirmed.id)) == 1


def test_r11_definite_rejection_backoff_stale_retry_skip_and_auth_pause(temp_db_path):
    clock = FixedClock(datetime(2026, 12, 3, 8, 50, tzinfo=TZ))
    settings = AutomationSettings(
        database_path=temp_db_path,
        timezone_name="Asia/Kolkata",
        automation_enabled=True,
        mail_transport="fake",
        max_send_attempts=3,
        retry_backoff_base_seconds=30,
        retry_backoff_max_seconds=120,
    )
    services, confirmed = _setup_ready_reminder(
        temp_db_path, clock=clock, settings=settings
    )
    fake_mail = FakeMailTransport(clock=clock)
    worker = create_worker_runtime(
        settings=settings, clock=clock, mail_transport=fake_mail, init_db=False
    )

    # Transient 429 schedules bounded retry
    fake_mail.inject_fault("transient")
    res1 = worker.run_once()
    assert res1.emails_retried == 1
    item = services.mail_repository.list_for_schedule(confirmed.id)[0]
    assert item.state == OutboxState.RETRY
    assert item.last_error_code == ErrorCode.MAIL_TRANSIENT.value

    # Auth error pauses worker in AUTH_REQUIRED state
    clock.advance_to(datetime(2026, 12, 3, 8, 51, tzinfo=TZ))
    fake_mail.inject_fault("auth")
    res2 = worker.run_once()
    assert res2.auth_required is True
    assert res2.worker_status == WorkerStatus.AUTH_REQUIRED

    # Advance past task start (09:00) -> queued retry is SKIPPED without network call!
    clock.advance_to(datetime(2026, 12, 3, 9, 1, tzinfo=TZ))
    attempts_before = len(fake_mail.send_attempts)
    res3 = worker.run_once()
    assert res3.emails_skipped == 1
    assert len(fake_mail.send_attempts) == attempts_before
    item_after = services.mail_repository.get_by_id(item.id)
    assert item_after.state == OutboxState.SKIPPED


def test_r12_r13_timeout_after_acceptance_reconciles_and_unknown_not_found_stays_manual(temp_db_path):
    clock = FixedClock(datetime(2026, 12, 3, 8, 50, tzinfo=TZ))
    settings = AutomationSettings(
        database_path=temp_db_path,
        timezone_name="Asia/Kolkata",
        automation_enabled=True,
        mail_transport="fake",
    )
    services, confirmed = _setup_ready_reminder(
        temp_db_path, clock=clock, settings=settings
    )
    fake_mail = FakeMailTransport(clock=clock)
    worker = create_worker_runtime(
        settings=settings, clock=clock, mail_transport=fake_mail, init_db=False
    )

    # R12: Timeout AFTER provider accepted message -> marked UNKNOWN, never blind-resent
    fake_mail.inject_fault("timeout_after_accept")
    res1 = worker.run_once()
    assert res1.emails_unknown == 1
    assert len(fake_mail.sent_messages) == 1
    assert len(fake_mail.send_attempts) == 1

    item = services.mail_repository.list_for_schedule(confirmed.id)[0]
    assert item.state == OutboxState.UNKNOWN
    assert item.rfc_message_id.startswith("<p4.")

    # Simulate indexing lag on first lookup, then found on second tick -> reconciles to SENT with 0 extra sends!
    fake_mail.set_indexing_lag(item.rfc_message_id, missing_checks=1)
    clock.advance_to(datetime(2026, 12, 3, 8, 51, tzinfo=TZ))
    res2 = worker.run_once()
    assert res2.reconciled_sent == 0
    assert len(fake_mail.send_attempts) == 1  # NO blind resend!
    assert services.mail_repository.get_by_id(item.id).state == OutboxState.UNKNOWN

    clock.advance_to(datetime(2026, 12, 3, 8, 52, tzinfo=TZ))
    res3 = worker.run_once()
    assert res3.reconciled_sent == 1
    assert len(fake_mail.send_attempts) == 1  # Still only 1 send attempt ever!
    reconciled = services.mail_repository.get_by_id(item.id)
    assert reconciled.state == OutboxState.SENT
    assert reconciled.provider_message_id == fake_mail.sent_messages[0].provider_message_id


def test_r13_unknown_not_found_and_expired_sending_lease_recovery(temp_db_path):
    clock = FixedClock(datetime(2026, 12, 3, 8, 50, tzinfo=TZ))
    settings = AutomationSettings(
        database_path=temp_db_path,
        timezone_name="Asia/Kolkata",
        automation_enabled=True,
        mail_transport="fake",
    )
    services, confirmed = _setup_ready_reminder(
        temp_db_path, clock=clock, settings=settings
    )
    fake_mail = FakeMailTransport(clock=clock)
    worker = create_worker_runtime(
        settings=settings, clock=clock, mail_transport=fake_mail, init_db=False
    )

    # Timeout BEFORE acceptance -> marked UNKNOWN, Sent search finds nothing -> stays UNKNOWN for operator
    fake_mail.inject_fault("timeout_before_accept")
    worker.run_once()
    item = services.mail_repository.list_for_schedule(confirmed.id)[0]
    assert item.state == OutboxState.UNKNOWN

    clock.advance_to(datetime(2026, 12, 3, 8, 51, tzinfo=TZ))
    worker.run_once()
    assert len(fake_mail.send_attempts) == 1
    assert services.mail_repository.get_by_id(item.id).state == OutboxState.UNKNOWN

    # Operator retry requires explicit duplicate risk acknowledgment
    with pytest.raises(Exception, match="acknowledge"):
        services.outbox_service.operator_retry_unknown(
            item.id, duplicate_risk_acknowledged=False
        )

    retried = services.outbox_service.operator_retry_unknown(
        item.id,
        duplicate_risk_acknowledged=True,
        operation_id="op-retry-1",
    )
    assert retried.state == OutboxState.QUEUED

    # Next tick sends it
    clock.advance_to(datetime(2026, 12, 3, 8, 52, tzinfo=TZ))
    res = worker.run_once()
    assert res.emails_sent == 1
    assert len(fake_mail.send_attempts) == 2

    # Also test expired 'sending' lease transitions to 'unknown' (never auto-requeued)
    with write_connection(temp_db_path) as conn:
        conn.execute(
            """
            UPDATE mail_outbox
            SET state = 'sending', lease_expires_utc = ?
            WHERE id = ?
            """,
            (format_utc_iso(clock.now_utc() - timedelta(seconds=5)), item.id),
        )
    clock.advance_to(datetime(2026, 12, 3, 8, 53, tzinfo=TZ))
    res_exp = worker.run_once()
    assert res_exp.reconciled_sent == 1  # Found in fake_mail Sent messages and resolved!


def test_x06_transport_mismatch_fails_closed_and_worker_cli_once_status(temp_db_path, monkeypatch):
    clock = FixedClock(datetime(2026, 12, 3, 8, 50, tzinfo=TZ))
    fake_settings = AutomationSettings(
        database_path=temp_db_path,
        timezone_name="Asia/Kolkata",
        automation_enabled=True,
        mail_transport="fake",
    )
    services, confirmed = _setup_ready_reminder(
        temp_db_path, clock=clock, settings=fake_settings
    )

    # Enqueue outbox item in fake mode using worker1
    fake_mail = FakeMailTransport(clock=clock)
    w_fake = create_worker_runtime(
        settings=fake_settings, clock=clock, mail_transport=fake_mail, init_db=False
    )
    # Inject transient so outbox item remains queued/retry in DB
    fake_mail.inject_fault("transient")
    w_fake.run_once()
    w_fake.release_lease()

    # Now try running a Gmail-configured worker against that fake-mode outbox row -> fails closed!
    gmail_settings = AutomationSettings(
        database_path=temp_db_path,
        timezone_name="Asia/Kolkata",
        automation_enabled=True,
        mail_transport="gmail",
        gmail_account="agent@example.com",
        recipient_email="user@example.com",
    )
    fake_gmail_transport = FakeMailTransport(clock=clock)
    fake_gmail_transport.transport_mode = "gmail"
    w_gmail = create_worker_runtime(
        settings=gmail_settings,
        clock=clock,
        mail_transport=fake_gmail_transport,
        init_db=False,
    )
    clock.advance_to(datetime(2026, 12, 3, 8, 55, tzinfo=TZ))
    res_mismatch = w_gmail.run_once()
    assert res_mismatch.emails_sent == 0
    assert res_mismatch.emails_failed == 1
    assert res_mismatch.last_error_code == ErrorCode.AUTOMATION_CONFIG_ERROR.value
    assert len(fake_gmail_transport.send_attempts) == 0

    # Verify APScheduler configuration & CLI --status / --once
    scheduler = build_blocking_scheduler(w_fake, tick_interval_seconds=5)
    job = scheduler.get_job("productivity_worker_tick")
    assert job is not None
    assert job.coalesce is True
    assert job.max_instances == 1

    monkeypatch.setenv("DATABASE_PATH", str(temp_db_path))
    monkeypatch.setenv("AUTOMATION_ENABLED", "true")
    monkeypatch.setenv("MAIL_TRANSPORT", "fake")
    assert worker_main(["--status", "--db-path", str(temp_db_path)]) == 0
    assert worker_main(["--once", "--db-path", str(temp_db_path)]) == 0
