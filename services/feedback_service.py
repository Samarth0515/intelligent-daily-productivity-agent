"""Transactional Phase 5 asynchronous email feedback polling, ordering, and cutoff service."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from config import AutomationSettings
from core.errors import (
    AuthConfigError,
    ErrorCode,
    MailAuthError,
    TransientModelError,
    WorkerLeaseLostError,
)
from core.logging_utils import get_logger, log_event
from database.connection import read_connection, write_connection
from integrations.gmail_client import MailTransport
from models.automation import AutomationDay
from models.feedback import (
    FeedbackAuditEvent,
    FeedbackDisposition,
    InboundMessage,
    InboundState,
    TaskFeedbackCursor,
)
from models.task import TaskStatus
from repositories.automation_repository import AutomationRepository
from repositories.feedback_repository import FeedbackRepository
from repositories.task_repository import TaskRepository
from services.feedback_interpreter import FeedbackInterpreter, InterpretationResult
from services.mail_parser import parse_gmail_thread_message, validate_correlation_and_eligibility
from utils.clock import Clock, SystemClock, parse_utc_iso

_LOGGER = get_logger("productivity_agent.feedback")


def _normalize_note(note: str | None) -> str:
    return " ".join((note or "").strip().split())


@dataclass
class FeedbackTickStats:
    threads_polled: int = 0
    inbound_discovered: int = 0
    inbound_rejected: int = 0
    inbound_applied: int = 0
    inbound_noop: int = 0
    inbound_ambiguous: int = 0
    inbound_late: int = 0
    inbound_retried: int = 0
    reports_generated: int = 0
    auth_required: bool = False
    last_error_code: str | None = None
    last_error_detail: str | None = None


class FeedbackService:
    def __init__(
        self,
        *,
        automation_repository: AutomationRepository,
        feedback_repository: FeedbackRepository,
        task_repository: TaskRepository,
        interpreter: FeedbackInterpreter | None = None,
        settings: AutomationSettings | None = None,
        clock: Clock | None = None,
        db_path: Path | str | None = None,
        report_service: Any | None = None,
    ):
        self.db_path = db_path or automation_repository.db_path
        self.automation_repository = automation_repository
        self.feedback_repository = feedback_repository
        self.task_repository = task_repository
        self.interpreter = interpreter or FeedbackInterpreter()
        self.clock = clock or SystemClock()
        self._explicit_settings = settings
        self.report_service = report_service

    def get_settings(self) -> AutomationSettings:
        if self._explicit_settings is not None:
            return self._explicit_settings
        return AutomationSettings.from_env(db_path=self.db_path)

    def effective_email_llm_enabled(self) -> bool:
        settings = self.get_settings()
        db_consent = self.feedback_repository.get_email_llm_consent()
        if db_consent is not None:
            return db_consent
        return settings.email_llm_enabled

    def poll_known_threads(
        self,
        transport: MailTransport,
        *,
        owner_id: str,
        fencing_token: int,
        max_threads: int = 10,
    ) -> tuple[FeedbackTickStats, dict[str, str]]:
        """Poll only known sent threads for unfrozen level-5+ days.

        Returns (stats, extracted_text_cache_by_inbound_id).
        """
        stats = FeedbackTickStats()
        text_cache: dict[str, str] = {}
        settings = self.get_settings()

        with read_connection(self.db_path) as conn:
            threads = self.feedback_repository.list_pollable_threads(
                limit=max_threads, connection=conn
            )

        for thread_info in threads:
            if str(thread_info["transport_mode"]) != transport.transport_mode:
                continue

            thread_id = str(thread_info["provider_thread_id"])
            schedule_id = str(thread_info["schedule_id"])
            sender_account = str(thread_info["sender_account"]).lower()

            try:
                # Verify mailbox account & fetch known thread OUTSIDE DB transaction
                verified_mailbox = transport.validate_account(sender_account)
                thread_data = transport.get_thread(thread_id, payload_format="full")
                stats.threads_polled += 1
            except MailAuthError as exc:
                stats.auth_required = True
                stats.last_error_code = exc.code.value
                stats.last_error_detail = exc.message
                return stats, text_cache
            except Exception as exc:
                log_event(
                    _LOGGER,
                    "feedback_thread_poll_failed",
                    thread_id=thread_id[:12],
                    error_type=type(exc).__name__,
                )
                continue

            raw_messages = (thread_data or {}).get("messages") or []
            if not raw_messages:
                continue

            now_utc = self.clock.now_utc()
            with write_connection(self.db_path) as conn:
                self.automation_repository.verify_lease(
                    owner_id, fencing_token, now_utc, conn
                )
                day = self.automation_repository.get_day_by_schedule_id(schedule_id, conn)
                if day is None or day.feature_level < 5:
                    continue
                known_prov_ids, known_rfc_ids = (
                    self.feedback_repository.list_known_outbox_identifiers_for_schedule(
                        schedule_id, conn
                    )
                )

                for raw_msg in raw_messages:
                    raw_pid = str((raw_msg or {}).get("id", "")).strip()
                    if raw_pid and self.feedback_repository.exists_inbound(
                        verified_mailbox, raw_pid, conn
                    ):
                        continue

                    parsed = parse_gmail_thread_message(
                        raw_msg,
                        known_outbox_provider_ids=known_prov_ids,
                        known_outbox_rfc_ids=known_rfc_ids,
                        max_inbound_bytes=settings.max_inbound_bytes,
                        max_inbound_chars=settings.max_inbound_chars,
                    )
                    if parsed.is_app_authored:
                        continue

                    eligible, reject_state, reason_code = (
                        validate_correlation_and_eligibility(
                            parsed,
                            day=day,
                            known_thread_id=thread_id,
                            known_outbox_rfc_ids=known_rfc_ids,
                            mailbox_account=verified_mailbox,
                        )
                    )

                    if eligible:
                        state = InboundState.RECEIVED
                        detail = None
                    elif reject_state == "late":
                        state = InboundState.LATE
                        detail = "Message received at/after cutoff or day freeze."
                    elif reject_state == "ambiguous":
                        state = InboundState.AMBIGUOUS
                        detail = parsed.reject_detail or "Ambiguous reply formatting."
                    else:
                        state = InboundState.REJECTED
                        detail = parsed.reject_detail or f"Rejected ({reason_code})."

                    excerpt = (
                        parsed.extracted_text[:1024]
                        if (eligible and settings.store_reply_excerpt and parsed.extracted_text)
                        else None
                    )
                    inb = InboundMessage(
                        mailbox_account=verified_mailbox,
                        provider_message_id=parsed.provider_message_id,
                        provider_thread_id=parsed.provider_thread_id,
                        schedule_id=day.schedule_id,
                        local_date=day.local_date,
                        rfc_message_id=parsed.rfc_message_id or None,
                        in_reply_to=parsed.in_reply_to or None,
                        references_header=parsed.references or None,
                        sender_email=parsed.sender_email,
                        recipient_email=parsed.recipient_email or None,
                        provider_internal_date_utc=parsed.internal_date_utc or now_utc,
                        discovered_at_utc=now_utc,
                        content_hash=parsed.content_hash,
                        reply_excerpt=excerpt,
                        state=state,
                        processed_at_utc=None if eligible else now_utc,
                        reason_code=None if eligible else reason_code,
                        reason_detail=detail,
                    )
                    saved, created = self.feedback_repository.insert_inbound_idempotent(
                        inb, conn
                    )
                    if created:
                        if eligible:
                            stats.inbound_discovered += 1
                            text_cache[saved.id] = parsed.extracted_text
                        elif state == InboundState.LATE:
                            stats.inbound_late += 1
                        elif state == InboundState.AMBIGUOUS:
                            stats.inbound_ambiguous += 1
                        else:
                            stats.inbound_rejected += 1
                        log_event(
                            _LOGGER,
                            "inbound_persisted",
                            inbound_id=saved.id[:8],
                            state=state.value,
                            code=reason_code,
                        )

        return stats, text_cache

    def _refetch_reply_text(
        self,
        inbound: InboundMessage,
        day: AutomationDay,
        transport: MailTransport,
    ) -> str | None:
        settings = self.get_settings()
        known_prov_ids, known_rfc_ids = (
            self.feedback_repository.list_known_outbox_identifiers_for_schedule(
                day.schedule_id
            )
        )
        thread_data = transport.get_thread(
            inbound.provider_thread_id, payload_format="full"
        )
        for raw_msg in (thread_data or {}).get("messages") or []:
            if str((raw_msg or {}).get("id", "")).strip() == inbound.provider_message_id:
                parsed = parse_gmail_thread_message(
                    raw_msg,
                    known_outbox_provider_ids=known_prov_ids,
                    known_outbox_rfc_ids=known_rfc_ids,
                    max_inbound_bytes=settings.max_inbound_bytes,
                    max_inbound_chars=settings.max_inbound_chars,
                )
                return parsed.extracted_text or None
        return None

    def process_pending_inbound(
        self,
        transport: MailTransport,
        *,
        owner_id: str,
        fencing_token: int,
        text_cache: dict[str, str] | None = None,
        batch_limit: int = 10,
    ) -> FeedbackTickStats:
        """Interpret and atomically commit eligible inbound feedback messages."""
        stats = FeedbackTickStats()
        settings = self.get_settings()
        cache = text_cache or {}

        with write_connection(self.db_path) as conn:
            now_utc = self.clock.now_utc()
            self.automation_repository.verify_lease(
                owner_id, fencing_token, now_utc, conn
            )
            self.feedback_repository.reclaim_expired_inbound_leases(now_utc, conn)
            candidates = self.feedback_repository.list_eligible_inbound(
                now_utc, limit=batch_limit, connection=conn
            )

        for candidate in candidates:
            now_utc = self.clock.now_utc()
            lease_token = str(uuid4())

            # 1. Claim in short write txn after verifying cutoff and feature level
            with write_connection(self.db_path) as conn:
                self.automation_repository.verify_lease(
                    owner_id, fencing_token, now_utc, conn
                )
                fresh = self.feedback_repository.get_inbound_by_id(candidate.id, conn)
                if fresh is None or fresh.state not in {
                    InboundState.RECEIVED,
                    InboundState.RETRY,
                }:
                    continue

                if not fresh.schedule_id:
                    self.feedback_repository.update_inbound_outcome(
                        fresh.id,
                        state=InboundState.REJECTED,
                        processed_at_utc=now_utc,
                        reason_code="SCHEDULE_NOT_FOUND",
                        reason_detail="Inbound message has no enrolled schedule.",
                        connection=conn,
                    )
                    stats.inbound_rejected += 1
                    continue

                day = self.automation_repository.get_day_by_schedule_id(
                    fresh.schedule_id, conn
                )
                if day is None or day.feature_level < 5:
                    self.feedback_repository.update_inbound_outcome(
                        fresh.id,
                        state=InboundState.REJECTED,
                        processed_at_utc=now_utc,
                        reason_code="FEATURE_LEVEL_INELIGIBLE",
                        reason_detail="Day enrollment is below feature level 5.",
                        connection=conn,
                    )
                    stats.inbound_rejected += 1
                    continue

                if (
                    day.frozen_at is not None
                    or now_utc >= day.cutoff_utc
                    or fresh.provider_internal_date_utc >= day.cutoff_utc
                ):
                    self.feedback_repository.update_inbound_outcome(
                        fresh.id,
                        state=InboundState.LATE,
                        processed_at_utc=now_utc,
                        reason_code=ErrorCode.FEEDBACK_CUTOFF.value,
                        reason_detail="23:59 local cutoff reached before feedback acceptance.",
                        connection=conn,
                    )
                    stats.inbound_late += 1
                    continue

                claimed = self.feedback_repository.claim_inbound(
                    fresh.id,
                    owner_id=owner_id,
                    lease_token=lease_token,
                    now_utc=now_utc,
                    lease_seconds=settings.lease_ttl_seconds,
                    connection=conn,
                )
                if claimed is None:
                    continue

                snapshots = self.automation_repository.get_tasks_for_schedule(
                    day.schedule_id, conn
                )
                tasks_list = self.task_repository.get_by_date(day.local_date, conn)
                task_map = {t.id: t for t in tasks_list}

            # 2. Obtain reply text and interpret OUTSIDE any DB write lock
            reply_text = cache.get(claimed.id) or claimed.reply_excerpt
            if not reply_text:
                if day.transport_mode.value != transport.transport_mode:
                    with write_connection(self.db_path) as conn:
                        self.feedback_repository.update_inbound_outcome(
                            claimed.id,
                            state=InboundState.REJECTED,
                            processed_at_utc=self.clock.now_utc(),
                            reason_code=ErrorCode.AUTOMATION_CONFIG_ERROR.value,
                            reason_detail="Transport mismatch while refetching reply text.",
                            lease_token=lease_token,
                            connection=conn,
                        )
                    stats.inbound_rejected += 1
                    continue
                try:
                    reply_text = self._refetch_reply_text(claimed, day, transport)
                except MailAuthError as exc:
                    with write_connection(self.db_path) as conn:
                        self.feedback_repository.update_inbound_outcome(
                            claimed.id,
                            state=InboundState.RETRY,
                            processed_at_utc=self.clock.now_utc(),
                            reason_code=exc.code.value,
                            reason_detail=exc.message,
                            next_attempt_utc=self.clock.now_utc() + timedelta(seconds=30),
                            lease_token=lease_token,
                            connection=conn,
                        )
                    stats.auth_required = True
                    stats.inbound_retried += 1
                    return stats
                except Exception as exc:
                    reply_text = None
                    log_event(
                        _LOGGER,
                        "inbound_refetch_failed",
                        inbound_id=claimed.id[:8],
                        error_type=type(exc).__name__,
                    )

            if not reply_text:
                with write_connection(self.db_path) as conn:
                    self.feedback_repository.update_inbound_outcome(
                        claimed.id,
                        state=InboundState.RETRY
                        if claimed.attempts < settings.max_inbound_attempts
                        else InboundState.DEAD,
                        processed_at_utc=self.clock.now_utc(),
                        reason_code="EMPTY_OR_UNAVAILABLE_BODY",
                        reason_detail="Could not retrieve reply text for processing.",
                        next_attempt_utc=(
                            self.clock.now_utc() + timedelta(seconds=30)
                            if claimed.attempts < settings.max_inbound_attempts
                            else None
                        ),
                        lease_token=lease_token,
                        connection=conn,
                    )
                if claimed.attempts < settings.max_inbound_attempts:
                    stats.inbound_retried += 1
                continue

            llm_enabled = self.effective_email_llm_enabled()
            try:
                interp: InterpretationResult = self.interpreter.interpret(
                    reply_text=reply_text,
                    local_date=day.local_date,
                    snapshots=snapshots,
                    current_tasks=task_map,
                    email_llm_enabled=llm_enabled,
                )
            except TransientModelError as exc:
                retry_now = self.clock.now_utc()
                next_try = retry_now + timedelta(
                    seconds=min(300, 30 * (2 ** max(0, claimed.attempts - 1)))
                )
                with write_connection(self.db_path) as conn:
                    self.automation_repository.verify_lease(
                        owner_id, fencing_token, retry_now, conn
                    )
                    if retry_now >= day.cutoff_utc:
                        self.feedback_repository.update_inbound_outcome(
                            claimed.id,
                            state=InboundState.LATE,
                            processed_at_utc=retry_now,
                            reason_code=ErrorCode.FEEDBACK_CUTOFF.value,
                            reason_detail="Cutoff reached during interpreter retry.",
                            lease_token=lease_token,
                            connection=conn,
                        )
                        stats.inbound_late += 1
                    elif claimed.attempts >= settings.max_inbound_attempts:
                        self.feedback_repository.update_inbound_outcome(
                            claimed.id,
                            state=InboundState.DEAD,
                            processed_at_utc=retry_now,
                            reason_code=exc.code.value,
                            reason_detail=exc.message,
                            lease_token=lease_token,
                            connection=conn,
                        )
                    else:
                        self.feedback_repository.update_inbound_outcome(
                            claimed.id,
                            state=InboundState.RETRY,
                            processed_at_utc=retry_now,
                            reason_code=exc.code.value,
                            reason_detail=exc.message,
                            next_attempt_utc=next_try,
                            lease_token=lease_token,
                            connection=conn,
                        )
                        stats.inbound_retried += 1
                continue
            except AuthConfigError as exc:
                err_now = self.clock.now_utc()
                with write_connection(self.db_path) as conn:
                    self.feedback_repository.update_inbound_outcome(
                        claimed.id,
                        state=InboundState.RETRY,
                        processed_at_utc=err_now,
                        reason_code=exc.code.value,
                        reason_detail=exc.message,
                        next_attempt_utc=err_now + timedelta(seconds=60),
                        lease_token=lease_token,
                        connection=conn,
                    )
                stats.auth_required = True
                stats.last_error_code = exc.code.value
                stats.last_error_detail = exc.message
                return stats
            except Exception as exc:
                err_now = self.clock.now_utc()
                with write_connection(self.db_path) as conn:
                    self.feedback_repository.update_inbound_outcome(
                        claimed.id,
                        state=InboundState.AMBIGUOUS,
                        processed_at_utc=err_now,
                        reason_code="INTERPRETATION_ERROR",
                        reason_detail=type(exc).__name__,
                        lease_token=lease_token,
                        connection=conn,
                    )
                stats.inbound_ambiguous += 1
                continue

            # Pre-compute optional LLM report narrative strictly OUTSIDE any write lock
            prepared_report_narrative = None
            precheck_now = self.clock.now_utc()
            if (
                self.report_service is not None
                and day.feature_level >= 6
                and interp.status == "resolved"
                and interp.entries
                and precheck_now >= day.last_task_end_utc
                and precheck_now < day.cutoff_utc
                and self.report_service.effective_report_llm_enabled()
            ):
                from services.report_metrics import compute_daily_metrics

                with read_connection(self.db_path) as rconn:
                    snaps = self.automation_repository.get_tasks_for_schedule(
                        day.schedule_id, rconn
                    )
                    sched = self.report_service.schedule_repository.get_by_date(
                        day.local_date, rconn
                    )
                    projected_tasks = {
                        t.id: t
                        for t in self.task_repository.get_by_date(day.local_date, rconn)
                    }
                    for entry in interp.entries:
                        t_obj = projected_tasks.get(entry.task_id)
                        if t_obj is not None:
                            projected_tasks[entry.task_id] = t_obj.model_copy(
                                update={
                                    "status": TaskStatus(entry.outcome.value),
                                    "feedback": _normalize_note(entry.factual_note) or None,
                                }
                            )
                    projected_metrics = compute_daily_metrics(
                        day=day,
                        schedule=sched,
                        task_snapshots=snaps,
                        tasks_by_id=projected_tasks,
                    )
                prepared_report_narrative = (
                    self.report_service.prepare_narrative_outside_lock(projected_metrics)
                )

            # 3. Atomic commit transaction: re-verify lease, freeze, cutoff, dedup, cursors, audit
            commit_now = self.clock.now_utc()
            with write_connection(self.db_path) as conn:
                self.automation_repository.verify_lease(
                    owner_id, fencing_token, commit_now, conn
                )
                latest_day = self.automation_repository.get_day_by_schedule_id(
                    day.schedule_id, conn
                )
                if (
                    latest_day is None
                    or latest_day.feature_level < 5
                    or latest_day.frozen_at is not None
                    or commit_now >= latest_day.cutoff_utc
                    or claimed.provider_internal_date_utc >= latest_day.cutoff_utc
                ):
                    self.feedback_repository.update_inbound_outcome(
                        claimed.id,
                        state=InboundState.LATE,
                        processed_at_utc=commit_now,
                        reason_code=ErrorCode.FEEDBACK_CUTOFF.value,
                        reason_detail="Day frozen or 23:59 local cutoff reached before commit.",
                        lease_token=lease_token,
                        connection=conn,
                    )
                    stats.inbound_late += 1
                    continue

                if interp.status != "resolved" or not interp.entries:
                    self.feedback_repository.update_inbound_outcome(
                        claimed.id,
                        state=InboundState.AMBIGUOUS,
                        processed_at_utc=commit_now,
                        reason_code=interp.reason_code,
                        reason_detail=interp.reason_detail,
                        lease_token=lease_token,
                        connection=conn,
                    )
                    stats.inbound_ambiguous += 1
                    continue

                # Content-hash dedup against the immediately preceding processed message
                latest_hash = self.feedback_repository.latest_processed_content_hash(
                    latest_day.schedule_id,
                    exclude_inbound_id=claimed.id,
                    connection=conn,
                )
                if latest_hash == claimed.content_hash:
                    self.feedback_repository.update_inbound_outcome(
                        claimed.id,
                        state=InboundState.NOOP,
                        processed_at_utc=commit_now,
                        reason_code="DUPLICATE_CONTENT",
                        reason_detail="Duplicate feedback content already processed for this day.",
                        lease_token=lease_token,
                        connection=conn,
                    )
                    stats.inbound_noop += 1
                    continue

                any_applied = False
                any_noop = False
                applied_event_ids: list[str] = []
                for entry in interp.entries:
                    cur_task = self.task_repository.get_by_id(entry.task_id, conn)
                    if cur_task is None or cur_task.task_date != latest_day.local_date:
                        continue

                    cursor = self.feedback_repository.get_cursor(cur_task.id, conn)
                    incoming_key = (
                        claimed.provider_internal_date_utc,
                        claimed.provider_message_id,
                    )
                    if cursor is not None:
                        cursor_key = (
                            cursor.last_internal_date_utc,
                            cursor.last_provider_message_id,
                        )
                        if incoming_key <= cursor_key:
                            self.feedback_repository.insert_feedback_audit(
                                FeedbackAuditEvent(
                                    inbound_id=claimed.id,
                                    schedule_id=latest_day.schedule_id,
                                    task_id=cur_task.id,
                                    local_date=latest_day.local_date,
                                    outcome=entry.outcome,
                                    feedback_note=entry.factual_note or None,
                                    evidence_quote=entry.evidence_quote,
                                    source_internal_date_utc=claimed.provider_internal_date_utc,
                                    source_provider_message_id=claimed.provider_message_id,
                                    received_at_utc=claimed.discovered_at_utc,
                                    applied_at_utc=commit_now,
                                    event_disposition=FeedbackDisposition.STALE_IGNORED,
                                    before_status=cur_task.status.value,
                                    before_feedback=cur_task.feedback,
                                    after_status=cur_task.status.value,
                                    after_feedback=cur_task.feedback,
                                ),
                                conn,
                            )
                            any_noop = True
                            continue

                    norm_incoming_note = _normalize_note(entry.factual_note)
                    norm_existing_note = _normalize_note(cur_task.feedback)
                    is_same_as_current = (
                        cur_task.status.value == entry.outcome.value
                        and norm_existing_note == norm_incoming_note
                    )

                    if is_same_as_current:
                        # Update ordering cursor even on no-op so older conflicting replies cannot overwrite!
                        self.feedback_repository.upsert_cursor(
                            TaskFeedbackCursor(
                                task_id=cur_task.id,
                                schedule_id=latest_day.schedule_id,
                                last_inbound_id=claimed.id,
                                last_internal_date_utc=claimed.provider_internal_date_utc,
                                last_provider_message_id=claimed.provider_message_id,
                                last_outcome=entry.outcome,
                                last_normalized_note=norm_incoming_note,
                                updated_at_utc=commit_now,
                            ),
                            conn,
                        )
                        self.feedback_repository.insert_feedback_audit(
                            FeedbackAuditEvent(
                                inbound_id=claimed.id,
                                schedule_id=latest_day.schedule_id,
                                task_id=cur_task.id,
                                local_date=latest_day.local_date,
                                outcome=entry.outcome,
                                feedback_note=norm_incoming_note or None,
                                evidence_quote=entry.evidence_quote,
                                source_internal_date_utc=claimed.provider_internal_date_utc,
                                source_provider_message_id=claimed.provider_message_id,
                                received_at_utc=claimed.discovered_at_utc,
                                applied_at_utc=commit_now,
                                event_disposition=FeedbackDisposition.NOOP,
                                before_status=cur_task.status.value,
                                before_feedback=cur_task.feedback,
                                after_status=cur_task.status.value,
                                after_feedback=cur_task.feedback,
                            ),
                            conn,
                        )
                        any_noop = True
                    else:
                        new_status = TaskStatus(entry.outcome.value)
                        updated_task = self.task_repository.update_status_and_feedback(
                            cur_task.id,
                            new_status,
                            norm_incoming_note or None,
                            commit_now,
                            connection=conn,
                        )
                        self.feedback_repository.upsert_cursor(
                            TaskFeedbackCursor(
                                task_id=cur_task.id,
                                schedule_id=latest_day.schedule_id,
                                last_inbound_id=claimed.id,
                                last_internal_date_utc=claimed.provider_internal_date_utc,
                                last_provider_message_id=claimed.provider_message_id,
                                last_outcome=entry.outcome,
                                last_normalized_note=norm_incoming_note,
                                updated_at_utc=commit_now,
                            ),
                            conn,
                        )
                        audit_ev = FeedbackAuditEvent(
                            inbound_id=claimed.id,
                            schedule_id=latest_day.schedule_id,
                            task_id=cur_task.id,
                            local_date=latest_day.local_date,
                            outcome=entry.outcome,
                            feedback_note=norm_incoming_note or None,
                            evidence_quote=entry.evidence_quote,
                            source_internal_date_utc=claimed.provider_internal_date_utc,
                            source_provider_message_id=claimed.provider_message_id,
                            received_at_utc=claimed.discovered_at_utc,
                            applied_at_utc=commit_now,
                            event_disposition=FeedbackDisposition.APPLIED,
                            before_status=cur_task.status.value,
                            before_feedback=cur_task.feedback,
                            after_status=updated_task.status.value,
                            after_feedback=updated_task.feedback,
                        )
                        self.feedback_repository.insert_feedback_audit(audit_ev, conn)
                        applied_event_ids.append(audit_ev.id)
                        any_applied = True

                final_state = InboundState.APPLIED if any_applied else InboundState.NOOP
                unresolved_note = (
                    f" ({len(interp.unresolved)} unresolved item(s))"
                    if interp.unresolved
                    else ""
                )
                self.feedback_repository.update_inbound_outcome(
                    claimed.id,
                    state=final_state,
                    processed_at_utc=commit_now,
                    reason_code="OK" if any_applied else "NO_OP",
                    reason_detail=(
                        f"{interp.reason_detail}{unresolved_note}"[:300]
                        if interp.reason_detail
                        else None
                    ),
                    lease_token=lease_token,
                    connection=conn,
                )
                if (
                    any_applied
                    and self.report_service is not None
                    and latest_day.feature_level >= 6
                ):
                    created_ver = self.report_service.on_feedback_committed_in_txn(
                        latest_day,
                        now_utc=commit_now,
                        trigger_inbound_id=claimed.id,
                        feedback_event_ids=applied_event_ids,
                        connection=conn,
                        prepared_narrative=prepared_report_narrative,
                    )
                    if created_ver is not None:
                        stats.reports_generated += 1
                if any_applied:
                    stats.inbound_applied += 1
                elif any_noop:
                    stats.inbound_noop += 1

        return stats
