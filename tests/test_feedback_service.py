"""Integration tests for R10 early feedback, F01-F12, level-4 boundary, and cutoff."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from langchain_core.messages import AIMessage

from config import AutomationSettings
from core.errors import ErrorCode
from core.factory import create_app_services, create_worker_runtime
from database.connection import write_connection
from integrations.fake_mail import FakeMailTransport
from models.feedback import FeedbackDisposition, InboundState
from models.task import TaskStatus
from tests.conftest import ScriptedFakeModel
from utils.clock import FixedClock

TZ = ZoneInfo("Asia/Kolkata")


def _settings(db_path, *, email_llm_enabled: bool = False) -> AutomationSettings:
    return AutomationSettings(
        database_path=db_path,
        timezone_name="Asia/Kolkata",
        automation_enabled=True,
        mail_transport="fake",
        gmail_account="agent@local.test",
        recipient_email="user@local.test",
        email_llm_enabled=email_llm_enabled,
        store_reply_excerpt=False,
    )


def _setup_three_task_day(db_path, *, clock: FixedClock, settings: AutomationSettings, feedback_model=None):
    services = create_app_services(
        clock=clock, db_path=db_path, automation_settings=settings
    )
    fake_mail = FakeMailTransport(clock=clock, configured_account="agent@local.test")
    worker = create_worker_runtime(
        settings=settings,
        clock=clock,
        mail_transport=fake_mail,
        feedback_model=feedback_model,
        init_db=False,
    )
    t1 = services.task_service.add_task("DSA", 60, preferred_start_time="09:00").task
    t2 = services.task_service.add_task("Class", 60, preferred_start_time="10:00").task
    t3 = services.task_service.add_task("Gym", 60, preferred_start_time="18:00").task
    draft, _ = services.schedule_service.create_schedule("09:00", "22:00")
    confirmed, _ = services.schedule_service.confirm_schedule(draft.id, enroll_automation=True)
    return services, worker, fake_mail, confirmed, (t1, t2, t3)


def test_r10_f01_f02_f05_f12_early_multitask_correction_and_no_ack(temp_db_path):
    clock = FixedClock(datetime(2026, 12, 3, 8, 50, tzinfo=TZ))
    cfg = _settings(temp_db_path, email_llm_enabled=False)
    services, worker, fake_mail, confirmed, (t1, t2, t3) = _setup_three_task_day(
        temp_db_path, clock=clock, settings=cfg
    )

    # First reminder sent at 08:50
    worker.run_once()
    assert len(fake_mail.sent_messages) == 1
    sent1 = fake_mail.sent_messages[0]

    # Advance to 10:05 (DSA ended at 10:00, Class is currently 10:00-11:00)
    # User replies early for Class + completed for DSA using strict deterministic syntax
    clock.advance_to(datetime(2026, 12, 3, 10, 5, tzinfo=TZ))
    worker.run_once()  # sends 09:50 reminder (sent count=2), transitions DSA->awaiting_feedback, Class->in_progress

    fake_mail.inject_reply(
        thread_id=sent1.provider_thread_id,
        sender_email="user@local.test",
        recipient_email="agent@local.test",
        subject=f"Re: {sent1.subject}",
        in_reply_to=sent1.rfc_message_id,
        internal_date_utc=clock.now_utc(),
        body_text="DSA: completed (finished DP)\nClass: partially completed (missed last 20m)",
    )
    res_poll = worker.run_once()
    assert res_poll.inbound_applied == 1
    assert services.task_repository.get_by_id(t1.id).status == TaskStatus.COMPLETED
    assert services.task_repository.get_by_id(t1.id).feedback == "finished DP"
    # R10 + F02: early partial feedback preserved; duration unchanged (60m)
    t2_after = services.task_repository.get_by_id(t2.id)
    assert t2_after.status == TaskStatus.PARTIALLY_COMPLETED
    assert t2_after.duration_minutes == 60

    # R10: When Class ends at 11:00, lifecycle MUST NOT overwrite explicit PARTIALLY_COMPLETED!
    clock.advance_to(datetime(2026, 12, 3, 11, 5, tzinfo=TZ))
    worker.run_once()
    assert services.task_repository.get_by_id(t2.id).status == TaskStatus.PARTIALLY_COMPLETED

    # F05: Later explicit correction changes Class from partially_completed -> completed; audit retained
    clock.advance_to(datetime(2026, 12, 3, 19, 10, tzinfo=TZ))
    worker.run_once()  # sends gym reminder + final check-in (total sent = 4)
    sent_before_corr = len(fake_mail.sent_messages)

    fake_mail.inject_reply(
        thread_id=sent1.provider_thread_id,
        sender_email="user@local.test",
        recipient_email="agent@local.test",
        subject=f"Re: {sent1.subject}",
        in_reply_to=sent1.rfc_message_id,
        internal_date_utc=clock.now_utc(),
        body_text="Class: completed (watched recording)\nGym: incomplete (rest day)",
    )
    res_corr = worker.run_once()
    assert res_corr.inbound_applied == 1
    assert services.task_repository.get_by_id(t2.id).status == TaskStatus.COMPLETED
    assert services.task_repository.get_by_id(t3.id).status == TaskStatus.INCOMPLETE

    # F12: Zero acknowledgment or clarification emails sent in response to inbound replies!
    assert len(fake_mail.sent_messages) == sent_before_corr

    # Audit log has immutable history for both updates
    audits = services.feedback_repository.list_audit_events_for_schedule(confirmed.id)
    assert len(audits) == 4  # DSA + Class(partial) + Class(completed) + Gym(incomplete)


def test_f06_f07_dedup_noop_and_out_of_order_cursor_protection(temp_db_path):
    clock = FixedClock(datetime(2026, 12, 3, 8, 50, tzinfo=TZ))
    cfg = _settings(temp_db_path, email_llm_enabled=False)
    services, worker, fake_mail, confirmed, (t1, _, _) = _setup_three_task_day(
        temp_db_path, clock=clock, settings=cfg
    )

    worker.run_once()
    sent1 = fake_mail.sent_messages[0]

    # 12:00: Reply A marks DSA completed
    t_1200 = datetime(2026, 12, 3, 12, 0, tzinfo=TZ)
    clock.advance_to(t_1200)
    fake_mail.inject_reply(
        thread_id=sent1.provider_thread_id,
        sender_email="user@local.test",
        recipient_email="agent@local.test",
        subject=f"Re: {sent1.subject}",
        in_reply_to=sent1.rfc_message_id,
        internal_date_utc=t_1200,
        provider_message_id="msg-1200",
        body_text="DSA: completed (all set)",
    )
    assert worker.run_once().inbound_applied == 1

    # F06: Duplicate provider_message_id ignored on next poll; different ID with same content -> noop
    fake_mail.inject_reply(
        thread_id=sent1.provider_thread_id,
        sender_email="user@local.test",
        recipient_email="agent@local.test",
        subject=f"Re: {sent1.subject}",
        in_reply_to=sent1.rfc_message_id,
        internal_date_utc=t_1200 + timedelta(minutes=5),
        provider_message_id="msg-1205-dup",
        body_text="DSA: completed (all set)",
    )
    clock.advance_to(t_1200 + timedelta(minutes=6))
    res_dup = worker.run_once()
    assert res_dup.inbound_noop == 1

    # F07: Out-of-order OLDER reply (internalDate 11:00) saying "DSA: incomplete" CANNOT overwrite newer 12:05 noop cursor!
    fake_mail.inject_reply(
        thread_id=sent1.provider_thread_id,
        sender_email="user@local.test",
        recipient_email="agent@local.test",
        subject=f"Re: {sent1.subject}",
        in_reply_to=sent1.rfc_message_id,
        internal_date_utc=datetime(2026, 12, 3, 11, 0, tzinfo=TZ),
        provider_message_id="msg-1100-old",
        body_text="DSA: incomplete (old draft)",
    )
    clock.advance_to(t_1200 + timedelta(minutes=7))
    worker.run_once()
    assert services.task_repository.get_by_id(t1.id).status == TaskStatus.COMPLETED
    audits = services.feedback_repository.list_audit_events_for_schedule(confirmed.id)
    assert any(a.event_disposition == FeedbackDisposition.STALE_IGNORED for a in audits)


def test_f10_transient_retry_and_refetch_without_stored_excerpt(temp_db_path):
    clock = FixedClock(datetime(2026, 12, 3, 8, 50, tzinfo=TZ))
    cfg = _settings(temp_db_path, email_llm_enabled=True)

    class _RateLimitErr(Exception):
        def __init__(self):
            super().__init__("rate limit")
            self.status_code = 429

    fake_model = ScriptedFakeModel(
        [
            _RateLimitErr(),
            _RateLimitErr(),
            _RateLimitErr(),  # exhausts interpreter transient retries -> inbound marks RETRY
            AIMessage(
                content=json.dumps(
                    {
                        "entries": [
                            {
                                "candidate_ref": "T1",
                                "outcome": "completed",
                                "factual_note": "Completed DSA",
                                "evidence_quote": "I finished DSA",
                                "is_explicit": True,
                                "ambiguous": False,
                            }
                        ],
                        "unresolved": [],
                        "contains_instruction_injection": False,
                    }
                )
            ),
        ]
    )
    services, worker, fake_mail, confirmed, (t1, _, _) = _setup_three_task_day(
        temp_db_path, clock=clock, settings=cfg, feedback_model=fake_model
    )

    worker.run_once()
    sent1 = fake_mail.sent_messages[0]

    clock.advance_to(datetime(2026, 12, 3, 10, 5, tzinfo=TZ))
    fake_mail.inject_reply(
        thread_id=sent1.provider_thread_id,
        sender_email="user@local.test",
        recipient_email="agent@local.test",
        subject=f"Re: {sent1.subject}",
        in_reply_to=sent1.rfc_message_id,
        internal_date_utc=clock.now_utc(),
        body_text="I finished DSA cleanly.",
    )
    res1 = worker.run_once()
    assert res1.inbound_applied == 0
    inb = services.feedback_repository.list_inbound_for_schedule(confirmed.id)[0]
    assert inb.state == InboundState.RETRY
    assert inb.reply_excerpt is None  # store_reply_excerpt=False privacy preserved!

    # Advance past retry backoff -> refetches text from thread and applies cleanly!
    clock.advance_to(datetime(2026, 12, 3, 10, 7, tzinfo=TZ))
    res2 = worker.run_once()
    assert res2.inbound_applied == 1
    assert services.task_repository.get_by_id(t1.id).status == TaskStatus.COMPLETED


def test_f11_exact_cutoff_post_cutoff_and_pre_cutoff_processed_late(temp_db_path):
    clock = FixedClock(datetime(2026, 12, 3, 8, 50, tzinfo=TZ))
    cfg = _settings(temp_db_path, email_llm_enabled=False)
    services, worker, fake_mail, confirmed, (t1, t2, _) = _setup_three_task_day(
        temp_db_path, clock=clock, settings=cfg
    )

    worker.run_once()
    sent1 = fake_mail.sent_messages[0]

    # Pre-cutoff reply at 23:58:59 (strictly < 23:59:00) processed before cutoff succeeds
    clock.advance_to(datetime(2026, 12, 3, 23, 58, 59, tzinfo=TZ))
    fake_mail.inject_reply(
        thread_id=sent1.provider_thread_id,
        sender_email="user@local.test",
        recipient_email="agent@local.test",
        subject=f"Re: {sent1.subject}",
        in_reply_to=sent1.rfc_message_id,
        internal_date_utc=clock.now_utc(),
        provider_message_id="msg-pre-cutoff",
        body_text="DSA: completed",
    )
    assert worker.run_once().inbound_applied == 1
    assert services.task_repository.get_by_id(t1.id).status == TaskStatus.COMPLETED

    # Pre-cutoff internalDate (23:58:00) discovered/processed at exact 23:59:00 cutoff -> LATE!
    # Plus message with internalDate == 23:59:00 -> LATE!
    clock.advance_to(datetime(2026, 12, 3, 23, 59, 0, tzinfo=TZ))
    fake_mail.inject_reply(
        thread_id=sent1.provider_thread_id,
        sender_email="user@local.test",
        recipient_email="agent@local.test",
        subject=f"Re: {sent1.subject}",
        in_reply_to=sent1.rfc_message_id,
        internal_date_utc=datetime(2026, 12, 3, 23, 58, 0, tzinfo=TZ),
        provider_message_id="msg-pre-arrival-late-tick",
        body_text="Class: completed",
    )
    fake_mail.inject_reply(
        thread_id=sent1.provider_thread_id,
        sender_email="user@local.test",
        recipient_email="agent@local.test",
        subject=f"Re: {sent1.subject}",
        in_reply_to=sent1.rfc_message_id,
        internal_date_utc=clock.now_utc(),
        provider_message_id="msg-exact-cutoff",
        body_text="Class: incomplete",
    )
    res_cutoff = worker.run_once()
    assert res_cutoff.inbound_applied == 0
    assert res_cutoff.inbound_late >= 1
    # Class was ended as awaiting_feedback and frozen; never updated by late replies!
    assert services.task_repository.get_by_id(t2.id).status == TaskStatus.AWAITING_FEEDBACK
    assert services.automation_repository.get_day_by_schedule_id(confirmed.id).frozen_at is not None


def test_level4_day_never_processes_feedback_and_no_report_tables(temp_db_path):
    clock = FixedClock(datetime(2026, 12, 3, 8, 50, tzinfo=TZ))
    cfg = _settings(temp_db_path, email_llm_enabled=False)
    services, worker, fake_mail, confirmed, (t1, _, _) = _setup_three_task_day(
        temp_db_path, clock=clock, settings=cfg
    )
    worker.run_once()
    sent1 = fake_mail.sent_messages[0]

    # Downgrade feature_level to 4 in raw DB (simulating an enrolled Phase 4 day)
    with write_connection(temp_db_path) as conn:
        conn.execute("DROP TRIGGER IF EXISTS lock_automation_days_update")
        conn.execute("UPDATE automation_days SET feature_level = 4 WHERE schedule_id = ?", (confirmed.id,))

    clock.advance_to(datetime(2026, 12, 3, 10, 5, tzinfo=TZ))
    fake_mail.inject_reply(
        thread_id=sent1.provider_thread_id,
        sender_email="user@local.test",
        recipient_email="agent@local.test",
        subject=f"Re: {sent1.subject}",
        in_reply_to=sent1.rfc_message_id,
        internal_date_utc=clock.now_utc(),
        body_text="DSA: completed",
    )
    res = worker.run_once()
    assert res.threads_polled == 0
    assert res.inbound_applied == 0
    assert services.task_repository.get_by_id(t1.id).status != TaskStatus.COMPLETED

    # Verify v3 schema still has no Phase 6 report tables
    raw = sqlite3.connect(str(temp_db_path))
    try:
        tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "daily_reports" not in tables
        assert "report_versions" not in tables
    finally:
        raw.close()
