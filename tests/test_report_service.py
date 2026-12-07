"""Integration tests for Phase 6 ReportService versioning, ordered outbox delivery, cutoff, and recovery."""

from __future__ import annotations

from datetime import datetime, time
from zoneinfo import ZoneInfo

from config import AutomationSettings
from core.factory import create_app_services, create_worker_runtime
from database.connection import write_connection
from integrations.fake_mail import FakeMailTransport
from models.automation import MailKind, OutboxState
from models.report import ReportGenerationReason, ReportState
from models.task import TaskStatus
from utils.clock import FixedClock

TZ = ZoneInfo("Asia/Kolkata")


def _build_env(tmp_path, clock, *, report_llm_enabled=False, feature_level=6):
    tmp_path.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "phase6.db"
    settings = AutomationSettings(
        automation_enabled=True,
        mail_transport="fake",
        feature_level=feature_level,
        timezone_name="Asia/Kolkata",
        recipient_email="user@local.test",
        gmail_account="agent@local.test",
        email_llm_enabled=False,
        report_llm_enabled=report_llm_enabled,
        poll_interval_seconds=60,
        database_path=db_path,
    )
    fake = FakeMailTransport(clock=clock, configured_account="agent@local.test")
    services = create_app_services(
        clock=clock, db_path=db_path, init_db=True, automation_settings=settings
    )
    worker = create_worker_runtime(
        clock=clock, db_path=db_path, init_db=False, settings=settings, mail_transport=fake
    )

    t1 = services.task_service.add_task(
        name="DSA", duration_minutes=60, preferred_start_time=time(9, 0)
    ).task
    t2 = services.task_service.add_task(
        name="Gym", duration_minutes=60, preferred_start_time=time(18, 0)
    ).task
    draft, _ = services.schedule_service.create_schedule(
        start_time=time(9, 0), end_time=time(20, 0)
    )
    confirmed, _ = services.schedule_service.confirm_schedule(draft.id, enroll_automation=True)
    return db_path, settings, fake, services, worker, confirmed, (t1, t2)


def test_initial_report_feedback_revision_dedup_and_cutoff_finalization(tmp_path):
    clock = FixedClock(datetime(2026, 12, 3, 8, 50, tzinfo=TZ))
    db_path, _, fake, services, worker, confirmed, (t1, _t2) = _build_env(tmp_path, clock)

    # Morning tick: reminders only, report must stay not_generated
    worker.run_once()
    assert services.report_repository.get_daily_report(confirmed.id) is None

    # Early reply on t1 before last_task_end (19:00) -> updates task, does NOT generate premature report
    sent1 = fake.sent_messages[0]
    clock.advance_to(datetime(2026, 12, 3, 10, 5, tzinfo=TZ))
    fake.inject_reply(
        thread_id=sent1.provider_thread_id,
        sender_email="user@local.test",
        recipient_email="agent@local.test",
        subject=f"Re: {sent1.subject}",
        in_reply_to=sent1.rfc_message_id,
        internal_date_utc=clock.now_utc(),
        body_text="DSA: completed",
    )
    worker.run_once()
    assert services.task_repository.get_by_id(t1.id).status == TaskStatus.COMPLETED
    assert services.report_repository.get_daily_report(confirmed.id) is None

    # At 19:00 (last task end, no feedback for Gym yet) -> waits for grace or last task feedback
    clock.advance_to(datetime(2026, 12, 3, 19, 1, tzinfo=TZ))
    worker.run_once()
    assert services.report_repository.get_daily_report(confirmed.id) is None

    # Reply for Gym -> immediately creates v1 report + queues & sends DAILY_REPORT email v1
    final_req = [
        m for m in fake.sent_messages if m.mail_kind == MailKind.FINAL_FEEDBACK_REQUEST.value
    ][0]
    clock.advance_to(datetime(2026, 12, 3, 19, 4, tzinfo=TZ))
    fake.inject_reply(
        thread_id=final_req.provider_thread_id,
        sender_email="user@local.test",
        recipient_email="agent@local.test",
        subject=f"Re: {final_req.subject}",
        in_reply_to=final_req.rfc_message_id,
        internal_date_utc=clock.now_utc(),
        body_text="Gym: partially completed (did cardio only)",
    )
    res = worker.run_once()
    assert res.reports_generated == 1
    rep = services.report_repository.get_daily_report(confirmed.id)
    assert rep is not None
    assert rep.state == ReportState.GENERATED
    assert rep.current_version == 1
    report_mails = [
        m for m in fake.sent_messages if m.mail_kind == MailKind.DAILY_REPORT.value
    ]
    assert len(report_mails) == 1
    assert "(v1)" in report_mails[0].subject

    # Pre-cutoff correction changes Gym -> completed -> atomically creates v2 + sends email v2
    clock.advance_to(datetime(2026, 12, 3, 21, 0, tzinfo=TZ))
    fake.inject_reply(
        thread_id=final_req.provider_thread_id,
        sender_email="user@local.test",
        recipient_email="agent@local.test",
        subject=f"Re: {final_req.subject}",
        in_reply_to=final_req.rfc_message_id,
        internal_date_utc=clock.now_utc(),
        body_text="Gym: completed (finished full workout)",
    )
    res2 = worker.run_once()
    assert res2.reports_generated == 1
    rep2 = services.report_repository.get_daily_report(confirmed.id)
    assert rep2.current_version == 2
    versions = services.report_repository.list_versions(confirmed.id)
    assert [v.version for v in versions] == [1, 2]
    assert versions[1].generation_reason == ReportGenerationReason.FEEDBACK_REVISION
    report_mails2 = [
        m for m in fake.sent_messages if m.mail_kind == MailKind.DAILY_REPORT.value
    ]
    assert len(report_mails2) == 2

    # At 23:59 cutoff with NO new changes -> finalizes state without duplicate v3 or duplicate email!
    clock.advance_to(datetime(2026, 12, 3, 23, 59, 0, tzinfo=TZ))
    res3 = worker.run_once()
    assert res3.reports_generated == 0
    rep3 = services.report_repository.get_daily_report(confirmed.id)
    assert rep3.state == ReportState.FINALIZED
    assert rep3.current_version == 2
    assert (
        len([m for m in fake.sent_messages if m.mail_kind == MailKind.DAILY_REPORT.value])
        == 2
    )
    assert services.automation_repository.get_day_by_schedule_id(confirmed.id).frozen_at is not None

    # Late reply after cutoff does not touch report
    clock.advance_to(datetime(2026, 12, 4, 0, 10, tzinfo=TZ))
    fake.inject_reply(
        thread_id=final_req.provider_thread_id,
        sender_email="user@local.test",
        recipient_email="agent@local.test",
        subject=f"Re: {final_req.subject}",
        in_reply_to=final_req.rfc_message_id,
        internal_date_utc=clock.now_utc(),
        body_text="Gym: incomplete",
    )
    worker.run_once()
    assert services.report_repository.get_daily_report(confirmed.id).current_version == 2


def test_fallback_grace_and_ordered_report_delivery_blocking_on_unknown_v1(tmp_path):
    clock = FixedClock(datetime(2026, 12, 3, 8, 50, tzinfo=TZ))
    db_path, _settings, fake, services, worker, confirmed, _ = _build_env(tmp_path, clock)
    worker.run_once()  # sends DSA reminder at 08:50

    # Advance to 19:00 so Gym reminder & FINAL_FEEDBACK_REQUEST enqueue & send
    clock.advance_to(datetime(2026, 12, 3, 19, 2, tzinfo=TZ))
    worker.run_once()

    # Now advance past last_task_end + 15m grace (19:16): ONLY DAILY_REPORT v1 is queued next!
    fake.inject_fault("timeout_before_accept")
    clock.advance_to(datetime(2026, 12, 3, 19, 16, tzinfo=TZ))
    res = worker.run_once()
    assert res.reports_generated == 1
    assert res.emails_unknown >= 1

    # Now user sends feedback producing v2 while v1 is still 'unknown'
    final_req = [
        m for m in fake.sent_messages if m.mail_kind == MailKind.FINAL_FEEDBACK_REQUEST.value
    ][0]
    clock.advance_to(datetime(2026, 12, 3, 19, 30, tzinfo=TZ))
    fake.inject_reply(
        thread_id=final_req.provider_thread_id,
        sender_email="user@local.test",
        recipient_email="agent@local.test",
        subject=f"Re: {final_req.subject}",
        in_reply_to=final_req.rfc_message_id,
        internal_date_utc=clock.now_utc(),
        body_text="DSA: completed\nGym: completed",
    )
    res2 = worker.run_once()
    assert res2.reports_generated == 1
    outbox = {
        m.report_version: m
        for m in services.mail_repository.list_for_schedule(confirmed.id)
        if m.mail_kind == MailKind.DAILY_REPORT
    }
    assert outbox[1].state == OutboxState.UNKNOWN
    # v2 MUST wait in QUEUED because v1 is UNKNOWN!
    assert outbox[2].state == OutboxState.QUEUED

    # Reconcile/mark v1 as sent, then worker sends v2 cleanly in order!
    with write_connection(db_path) as conn:
        services.mail_repository.resolve_unknown_as_sent(
            outbox[1].id,
            provider_message_id="fake-manual-1",
            provider_thread_id="th-manual-1",
            sent_at_utc=clock.now_utc(),
            updated_at_utc=clock.now_utc(),
            connection=conn,
        )
    worker.run_once()
    outbox_after = {
        m.report_version: m
        for m in services.mail_repository.list_for_schedule(confirmed.id)
        if m.mail_kind == MailKind.DAILY_REPORT
    }
    assert outbox_after[1].state == OutboxState.SENT
    assert outbox_after[2].state == OutboxState.SENT


def test_cutoff_never_generated_and_crash_recovery_frozen_day_and_level5_isolation(tmp_path):
    # 1. Crash recovery for a frozen day missing finalized report + post-cutoff email delivery
    clock = FixedClock(datetime(2026, 12, 4, 0, 5, tzinfo=TZ))
    db_path = tmp_path / "rec.db"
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
        name="Focus", duration_minutes=60, preferred_start_time=time(9, 0)
    )
    draft, _ = services.schedule_service.create_schedule(
        start_time=time(9, 0), end_time=time(17, 0)
    )
    confirmed, _ = services.schedule_service.confirm_schedule(draft.id, enroll_automation=True)

    # Simulate partial crash: automation_day frozen at cutoff BEFORE daily_report was inserted
    with write_connection(db_path) as conn:
        services.automation_repository.freeze_day(
            confirmed.id,
            frozen_at_utc=datetime(2026, 12, 4, 23, 59, tzinfo=TZ),
            reason="simulated_crash_before_report",
            connection=conn,
        )
    worker = create_worker_runtime(
        clock=clock, db_path=db_path, init_db=False, settings=settings, mail_transport=fake
    )
    res = worker.run_once()
    assert res.reports_generated == 1
    rep = services.report_repository.get_daily_report(confirmed.id)
    assert rep is not None and rep.state == ReportState.FINALIZED
    sent_reports = [
        m for m in fake.sent_messages if m.mail_kind == MailKind.DAILY_REPORT.value
    ]
    assert len(sent_reports) == 1
    assert "Final" in sent_reports[0].subject

    # 2. Level 5 historical isolation: never auto-generates a report even past cutoff
    clock_l5 = FixedClock(datetime(2026, 12, 3, 23, 50, 0, tzinfo=TZ))
    _, _, fake5, services5, worker5, confirmed5, _ = _build_env(
        tmp_path / "l5_iso", clock_l5, feature_level=5
    )
    clock_l5.advance_to(datetime(2026, 12, 3, 23, 59, 30, tzinfo=TZ))
    worker5.run_once()
    assert services5.report_repository.get_daily_report(confirmed5.id) is None
    assert [
        m for m in fake5.sent_messages if m.mail_kind == MailKind.DAILY_REPORT.value
    ] == []
