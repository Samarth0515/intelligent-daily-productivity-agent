"""Single-tick worker runtime with DB lease fencing, recovery, and error isolation (Phase 4)."""

from __future__ import annotations

import os
import socket
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from config import AutomationSettings
from core.errors import ErrorCode, WorkerLeaseLostError
from core.logging_utils import get_logger, log_event
from database.connection import read_connection, write_connection
from integrations.gmail_client import MailTransport
from models.automation import (
    AutomationEvent,
    AutomationEventKind,
    WorkerStatus,
)
from repositories.automation_repository import AutomationRepository
from repositories.feedback_repository import FeedbackRepository
from repositories.mail_repository import MailRepository
from repositories.receipt_repository import ReceiptRepository
from repositories.report_repository import ReportRepository
from repositories.schedule_repository import ScheduleRepository
from repositories.task_repository import TaskRepository
from services.feedback_interpreter import FeedbackInterpreter
from services.feedback_service import FeedbackService
from services.lifecycle_service import LifecycleService
from services.outbox_service import OutboxService
from services.reminder_service import ReminderService
from services.report_narrator import ReportNarrator
from services.report_service import ReportService
from utils.clock import Clock, SystemClock

_LOGGER = get_logger("productivity_agent.worker")


@dataclass
class WorkerTickResult:
    owner_id: str
    fencing_token: int
    events_processed: int = 0
    events_skipped: int = 0
    events_failed: int = 0
    emails_sent: int = 0
    emails_skipped: int = 0
    emails_retried: int = 0
    emails_unknown: int = 0
    emails_failed: int = 0
    reconciled_sent: int = 0
    threads_polled: int = 0
    inbound_discovered: int = 0
    inbound_applied: int = 0
    inbound_noop: int = 0
    inbound_ambiguous: int = 0
    inbound_rejected: int = 0
    inbound_late: int = 0
    reports_generated: int = 0
    auth_required: bool = False
    worker_status: WorkerStatus = WorkerStatus.IDLE
    last_error_code: str | None = None
    last_error_detail: str | None = None


class WorkerRuntime:
    """Stateless-memory worker runtime driven by durable SQLite events and outbox."""

    def __init__(
        self,
        *,
        settings: AutomationSettings,
        clock: Clock | None = None,
        mail_transport: MailTransport,
        automation_repository: AutomationRepository | None = None,
        mail_repository: MailRepository | None = None,
        task_repository: TaskRepository | None = None,
        schedule_repository: ScheduleRepository | None = None,
        receipt_repository: ReceiptRepository | None = None,
        feedback_repository: FeedbackRepository | None = None,
        report_repository: ReportRepository | None = None,
        feedback_model: object | None = None,
        report_model: object | None = None,
        owner_id: str | None = None,
    ):
        self.settings = settings
        self.db_path: Path = settings.database_path
        self.clock = clock or SystemClock(settings.timezone_name)
        self.mail_transport = mail_transport
        self.automation_repository = automation_repository or AutomationRepository(
            db_path=self.db_path
        )
        self.mail_repository = mail_repository or MailRepository(db_path=self.db_path)
        self.task_repository = task_repository or TaskRepository(db_path=self.db_path)
        self.schedule_repository = schedule_repository or ScheduleRepository(
            db_path=self.db_path
        )
        self.receipt_repository = receipt_repository or ReceiptRepository(
            db_path=self.db_path
        )
        self.feedback_repository = feedback_repository or FeedbackRepository(
            db_path=self.db_path
        )
        self.report_repository = report_repository or ReportRepository(
            db_path=self.db_path
        )
        self.lifecycle_service = LifecycleService(
            task_repository=self.task_repository,
            schedule_repository=self.schedule_repository,
            automation_repository=self.automation_repository,
            feedback_repository=self.feedback_repository,
        )
        self.reminder_service = ReminderService(
            automation_repository=self.automation_repository,
            task_repository=self.task_repository,
            mail_repository=self.mail_repository,
        )
        self.outbox_service = OutboxService(
            mail_repository=self.mail_repository,
            automation_repository=self.automation_repository,
            receipt_repository=self.receipt_repository,
            settings=self.settings,
            clock=self.clock,
            db_path=self.db_path,
        )
        self.report_service = ReportService(
            automation_repository=self.automation_repository,
            report_repository=self.report_repository,
            task_repository=self.task_repository,
            schedule_repository=self.schedule_repository,
            mail_repository=self.mail_repository,
            narrator=ReportNarrator(
                model=report_model,
                enabled=self.settings.report_llm_enabled,
            ),
            settings=self.settings,
            clock=self.clock,
            db_path=self.db_path,
        )
        self.feedback_service = FeedbackService(
            automation_repository=self.automation_repository,
            feedback_repository=self.feedback_repository,
            task_repository=self.task_repository,
            interpreter=FeedbackInterpreter(model=feedback_model),
            settings=self.settings,
            clock=self.clock,
            db_path=self.db_path,
            report_service=self.report_service,
        )
        host = socket.gethostname() or "local"
        self.owner_id = owner_id or f"{host}-{os.getpid()}-{str(uuid4())[:8]}"
        self.fencing_token: int | None = None
        self._last_cutoff_reports_generated: int = 0

    def _acquire_or_renew(self) -> int:
        now_utc = self.clock.now_utc()
        lease = self.automation_repository.acquire_or_renew_lease(
            self.owner_id,
            now_utc,
            self.settings.lease_ttl_seconds,
            expected_fencing_token=self.fencing_token,
        )
        self.fencing_token = lease.fencing_token
        return lease.fencing_token

    def release_lease(self) -> bool:
        if self.fencing_token is None:
            return False
        released = self.automation_repository.release_lease(
            self.owner_id,
            self.fencing_token,
            self.clock.now_utc(),
        )
        self.fencing_token = None
        return released

    def _process_single_event(
        self,
        candidate: AutomationEvent,
        *,
        fencing_token: int,
        prepared_cutoff_narrative: Any | None = None,
    ) -> str:
        """Claim and execute one durable event inside a short write transaction.

        Returns 'done', 'skipped', or 'failed'.
        """
        lease_token = str(uuid4())
        now_utc = self.clock.now_utc()
        with write_connection(self.db_path) as conn:
            self.automation_repository.verify_lease(
                self.owner_id, fencing_token, now_utc, conn
            )
            claimed = self.automation_repository.claim_event(
                candidate.id,
                owner_id=self.owner_id,
                lease_token=lease_token,
                now_utc=now_utc,
                lease_seconds=self.settings.lease_ttl_seconds,
                connection=conn,
            )
            if claimed is None:
                return "skipped"

            day = self.automation_repository.get_day_by_schedule_id(
                claimed.schedule_id, conn
            )
            if day is None:
                self.automation_repository.mark_event_failed(
                    claimed.id,
                    lease_token=lease_token,
                    now_utc=now_utc,
                    error_code=ErrorCode.SCHEDULE_NOT_FOUND.value,
                    error_detail="Enrolled automation day missing.",
                    connection=conn,
                )
                return "failed"

            if day.frozen_at is not None:
                self.automation_repository.mark_event_skipped(
                    claimed.id,
                    lease_token=lease_token,
                    now_utc=now_utc,
                    reason_code=ErrorCode.DAY_FROZEN.value,
                    reason_detail="Automation day is already frozen.",
                    connection=conn,
                )
                return "skipped"

            try:
                if claimed.event_kind == AutomationEventKind.TASK_START:
                    snapshots = self.automation_repository.get_tasks_for_schedule(
                        day.schedule_id, conn
                    )
                    snap = next(
                        (s for s in snapshots if s.task_id == claimed.task_id), None
                    )
                    if snap is None:
                        self.automation_repository.mark_event_skipped(
                            claimed.id,
                            lease_token=lease_token,
                            now_utc=now_utc,
                            reason_code="TASK_NOT_FOUND",
                            reason_detail="Task snapshot not found.",
                            connection=conn,
                        )
                        return "skipped"
                    if now_utc >= day.cutoff_utc:
                        self.automation_repository.mark_event_skipped(
                            claimed.id,
                            lease_token=lease_token,
                            now_utc=now_utc,
                            reason_code=ErrorCode.CUTOFF_EXCEEDED.value,
                            reason_detail="Cutoff reached before TASK_START.",
                            connection=conn,
                        )
                        return "skipped"
                    self.lifecycle_service.handle_task_start(
                        day, snap, now_utc=now_utc, connection=conn
                    )
                    self.automation_repository.mark_event_done(
                        claimed.id,
                        lease_token=lease_token,
                        now_utc=now_utc,
                        connection=conn,
                    )
                    return "done"

                if claimed.event_kind == AutomationEventKind.TASK_END:
                    snapshots = self.automation_repository.get_tasks_for_schedule(
                        day.schedule_id, conn
                    )
                    snap = next(
                        (s for s in snapshots if s.task_id == claimed.task_id), None
                    )
                    if snap is None:
                        self.automation_repository.mark_event_skipped(
                            claimed.id,
                            lease_token=lease_token,
                            now_utc=now_utc,
                            reason_code="TASK_NOT_FOUND",
                            reason_detail="Task snapshot not found.",
                            connection=conn,
                        )
                        return "skipped"
                    allow_recovery = now_utc >= day.cutoff_utc and snap.end_time_utc <= day.cutoff_utc
                    self.lifecycle_service.handle_task_end(
                        day,
                        snap,
                        now_utc=now_utc,
                        connection=conn,
                        allow_during_freeze_recovery=allow_recovery,
                    )
                    self.automation_repository.mark_event_done(
                        claimed.id,
                        lease_token=lease_token,
                        now_utc=now_utc,
                        connection=conn,
                    )
                    return "done"

                if claimed.event_kind == AutomationEventKind.REMINDER:
                    _, skip_code = self.reminder_service.enqueue_reminder_for_event(
                        day, claimed, now_utc=now_utc, connection=conn
                    )
                    if skip_code is not None:
                        self.automation_repository.mark_event_skipped(
                            claimed.id,
                            lease_token=lease_token,
                            now_utc=now_utc,
                            reason_code=skip_code,
                            reason_detail=f"Reminder skipped ({skip_code}).",
                            connection=conn,
                        )
                        return "skipped"
                    self.automation_repository.mark_event_done(
                        claimed.id,
                        lease_token=lease_token,
                        now_utc=now_utc,
                        connection=conn,
                    )
                    return "done"

                if claimed.event_kind == AutomationEventKind.FINAL_FEEDBACK_REQUEST:
                    _, skip_code = (
                        self.reminder_service.enqueue_final_feedback_request(
                            day, claimed, now_utc=now_utc, connection=conn
                        )
                    )
                    if skip_code is not None:
                        self.automation_repository.mark_event_skipped(
                            claimed.id,
                            lease_token=lease_token,
                            now_utc=now_utc,
                            reason_code=skip_code,
                            reason_detail=f"Final feedback request skipped ({skip_code}).",
                            connection=conn,
                        )
                        return "skipped"
                    self.automation_repository.mark_event_done(
                        claimed.id,
                        lease_token=lease_token,
                        now_utc=now_utc,
                        connection=conn,
                    )
                    return "done"

                if claimed.event_kind == AutomationEventKind.DAY_CUTOFF:
                    self.lifecycle_service.handle_day_cutoff(
                        day, now_utc=now_utc, connection=conn
                    )
                    if day.feature_level >= 6:
                        _, created_report = self.report_service.finalize_at_cutoff_in_txn(
                            day,
                            now_utc=now_utc,
                            connection=conn,
                            prepared_narrative=prepared_cutoff_narrative,
                        )
                        if created_report is not None:
                            self._last_cutoff_reports_generated += 1
                    self.automation_repository.mark_event_done(
                        claimed.id,
                        lease_token=lease_token,
                        now_utc=now_utc,
                        connection=conn,
                    )
                    return "done"

                self.automation_repository.mark_event_failed(
                    claimed.id,
                    lease_token=lease_token,
                    now_utc=now_utc,
                    error_code=ErrorCode.INVALID_INPUT.value,
                    error_detail=f"Unsupported event kind {claimed.event_kind.value}.",
                    connection=conn,
                )
                return "failed"
            except Exception as exc:
                self.automation_repository.mark_event_failed(
                    claimed.id,
                    lease_token=lease_token,
                    now_utc=now_utc,
                    error_code=ErrorCode.INTERNAL_ERROR.value,
                    error_detail=type(exc).__name__,
                    connection=conn,
                )
                log_event(
                    _LOGGER,
                    "worker_event_failed",
                    event_id=claimed.id[:8],
                    kind=claimed.event_kind.value,
                    error_type=type(exc).__name__,
                )
                return "failed"

    def run_once(self, *, event_batch_limit: int = 50, outbox_batch_limit: int = 20) -> WorkerTickResult:
        """Execute one serial bounded worker tick."""
        tick_started = self.clock.now_utc()
        fencing_token = self._acquire_or_renew()
        result = WorkerTickResult(
            owner_id=self.owner_id,
            fencing_token=fencing_token,
        )

        # 1. Reclaim expired event leases and reconcile expired/unknown outbox sends
        with write_connection(self.db_path) as conn:
            now_utc = self.clock.now_utc()
            self.automation_repository.verify_lease(
                self.owner_id, fencing_token, now_utc, conn
            )
            reclaimed_events = self.automation_repository.reclaim_expired_event_leases(
                now_utc, conn
            )
            if reclaimed_events > 0:
                log_event(_LOGGER, "worker_reclaimed_event_leases", count=reclaimed_events)

        reconciled_sent, reconcile_auth_err = self.outbox_service.reconcile_unknown_sends(
            self.mail_transport,
            owner_id=self.owner_id,
            fencing_token=fencing_token,
        )
        result.reconciled_sent = reconciled_sent
        if reconcile_auth_err:
            result.auth_required = True
            result.last_error_code = ErrorCode.MAIL_AUTH_REQUIRED.value
            result.last_error_detail = "Gmail OAuth reauthorization required."

        # 2. Drain due non-cutoff automation events in canonical chronological & priority order
        fencing_token = self._acquire_or_renew()
        due_events = self.automation_repository.list_due_pending_events(
            self.clock.now_utc(),
            limit=event_batch_limit,
        )
        non_cutoff_events = [
            ev for ev in due_events if ev.event_kind != AutomationEventKind.DAY_CUTOFF
        ]
        cutoff_events = [
            ev for ev in due_events if ev.event_kind == AutomationEventKind.DAY_CUTOFF
        ]

        for ev in non_cutoff_events:
            outcome = self._process_single_event(ev, fencing_token=fencing_token)
            if outcome == "done":
                result.events_processed += 1
            elif outcome == "skipped":
                result.events_skipped += 1
            else:
                result.events_failed += 1

        # 3. Poll known threads and process eligible inbound feedback BEFORE cutoff freeze
        if not result.auth_required:
            fencing_token = self._acquire_or_renew()
            poll_stats, text_cache = self.feedback_service.poll_known_threads(
                self.mail_transport,
                owner_id=self.owner_id,
                fencing_token=fencing_token,
            )
            result.threads_polled = poll_stats.threads_polled
            result.inbound_discovered = poll_stats.inbound_discovered
            result.inbound_rejected += poll_stats.inbound_rejected
            result.inbound_ambiguous += poll_stats.inbound_ambiguous
            result.inbound_late += poll_stats.inbound_late
            if poll_stats.auth_required:
                result.auth_required = True
                result.last_error_code = poll_stats.last_error_code
                result.last_error_detail = poll_stats.last_error_detail

            if not result.auth_required:
                fencing_token = self._acquire_or_renew()
                fb_stats = self.feedback_service.process_pending_inbound(
                    self.mail_transport,
                    owner_id=self.owner_id,
                    fencing_token=fencing_token,
                    text_cache=text_cache,
                )
                result.inbound_applied += fb_stats.inbound_applied
                result.inbound_noop += fb_stats.inbound_noop
                result.inbound_ambiguous += fb_stats.inbound_ambiguous
                result.inbound_rejected += fb_stats.inbound_rejected
                result.inbound_late += fb_stats.inbound_late
                result.reports_generated += fb_stats.reports_generated
                if fb_stats.auth_required:
                    result.auth_required = True
                    result.last_error_code = fb_stats.last_error_code
                    result.last_error_detail = fb_stats.last_error_detail

        # 4. Generate initial reports after last_task_end and recover frozen unfinalized days
        fencing_token = self._acquire_or_renew()
        result.reports_generated += self.report_service.run_pending_report_generation(
            owner_id=self.owner_id,
            fencing_token=fencing_token,
        )

        # 5. Process due DAY_CUTOFF freeze events after feedback admission window
        if cutoff_events:
            fencing_token = self._acquire_or_renew()
            for ev in cutoff_events:
                prepared_cutoff = None
                if self.report_service.effective_report_llm_enabled():
                    with read_connection(self.db_path) as rconn:
                        c_day = self.automation_repository.get_day_by_schedule_id(
                            ev.schedule_id, rconn
                        )
                        if c_day is not None and c_day.feature_level >= 6:
                            c_metrics, _, _ = (
                                self.report_service.compute_day_metrics_and_digest(
                                    c_day, rconn
                                )
                            )
                            prepared_cutoff = (
                                self.report_service.prepare_narrative_outside_lock(
                                    c_metrics
                                )
                            )
                self._last_cutoff_reports_generated = 0
                outcome = self._process_single_event(
                    ev,
                    fencing_token=fencing_token,
                    prepared_cutoff_narrative=prepared_cutoff,
                )
                result.reports_generated += self._last_cutoff_reports_generated
                if outcome == "done":
                    result.events_processed += 1
                elif outcome == "skipped":
                    result.events_skipped += 1
                else:
                    result.events_failed += 1

        # 6. Flush due outbox rows (ordered DAILY_REPORT versions, no blind resends)
        if not result.auth_required:
            fencing_token = self._acquire_or_renew()
            flush_stats = self.outbox_service.flush_due_outbox(
                self.mail_transport,
                owner_id=self.owner_id,
                fencing_token=fencing_token,
                batch_limit=outbox_batch_limit,
            )
            result.emails_sent = flush_stats.sent
            result.emails_skipped = flush_stats.skipped
            result.emails_retried = flush_stats.retried
            result.emails_unknown = flush_stats.unknown
            result.emails_failed = flush_stats.failed
            result.auth_required = flush_stats.auth_required
            if flush_stats.last_error_code:
                result.last_error_code = flush_stats.last_error_code
                result.last_error_detail = flush_stats.last_error_detail

        # 4. Record worker health under verified lease
        tick_finished = self.clock.now_utc()
        if result.auth_required:
            result.worker_status = WorkerStatus.AUTH_REQUIRED
        elif result.events_failed > 0 or result.emails_failed > 0:
            result.worker_status = WorkerStatus.ERROR
        else:
            result.worker_status = WorkerStatus.IDLE

        tick_ok = (
            not result.auth_required
            and result.events_failed == 0
            and result.emails_failed == 0
        )
        with write_connection(self.db_path) as conn:
            self.automation_repository.verify_lease(
                self.owner_id, fencing_token, tick_finished, conn
            )
            self.automation_repository.record_tick_health(
                worker_status=result.worker_status,
                owner_id=self.owner_id,
                fencing_token=fencing_token,
                transport_mode=self.mail_transport.transport_mode,
                database_path_hint=str(self.db_path),
                timezone_name=self.settings.timezone_name,
                tick_started_utc=tick_started,
                tick_finished_utc=tick_finished,
                tick_succeeded=tick_ok,
                events_processed_delta=result.events_processed + result.events_skipped,
                emails_sent_delta=result.emails_sent + result.reconciled_sent,
                emails_skipped_delta=result.emails_skipped,
                emails_failed_delta=result.emails_failed,
                error_code=result.last_error_code,
                error_detail=result.last_error_detail,
                connection=conn,
            )

        log_event(
            _LOGGER,
            "worker_tick_complete",
            status=result.worker_status.value,
            events_processed=result.events_processed,
            events_skipped=result.events_skipped,
            emails_sent=result.emails_sent,
            emails_skipped=result.emails_skipped,
            emails_unknown=result.emails_unknown,
        )
        return result
