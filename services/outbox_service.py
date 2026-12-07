"""Durable outbox delivery, backoff retry, and Sent-folder reconciliation service (Phase 4)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from config import AutomationSettings
from core.errors import (
    AutomationConfigError,
    ErrorCode,
    MailAuthError,
    MailPermanentError,
    MailSendUncertainError,
    MailTransientError,
    NotFoundError,
    ValidationError,
    WorkerLeaseLostError,
)
from core.logging_utils import get_logger, log_event
from database.connection import write_connection
from integrations.gmail_client import MailTransport
from models.automation import MailKind, MailOutboxItem, MailSendRequest, OutboxState
from repositories.automation_repository import AutomationRepository
from repositories.mail_repository import MailRepository
from repositories.receipt_repository import ReceiptRepository, canonical_request_hash
from utils.clock import Clock, SystemClock

_LOGGER = get_logger("productivity_agent.outbox")


@dataclass
class OutboxFlushStats:
    sent: int = 0
    skipped: int = 0
    retried: int = 0
    unknown: int = 0
    failed: int = 0
    reconciled_sent: int = 0
    auth_required: bool = False
    last_error_code: str | None = None
    last_error_detail: str | None = None


class OutboxService:
    def __init__(
        self,
        *,
        mail_repository: MailRepository,
        automation_repository: AutomationRepository,
        receipt_repository: ReceiptRepository | None = None,
        settings: AutomationSettings | None = None,
        clock: Clock | None = None,
        db_path: Path | str | None = None,
    ):
        self.db_path = db_path or mail_repository.db_path
        self.mail_repository = mail_repository
        self.automation_repository = automation_repository
        self.receipt_repository = receipt_repository or ReceiptRepository(
            db_path=self.db_path
        )
        self.clock = clock or SystemClock()
        self._explicit_settings = settings

    def get_settings(self) -> AutomationSettings:
        if self._explicit_settings is not None:
            return self._explicit_settings
        return AutomationSettings.from_env(db_path=self.db_path)

    def _compute_backoff_seconds(self, attempts: int, retry_after: float | None) -> int:
        settings = self.get_settings()
        exp_delay = min(
            settings.retry_backoff_max_seconds,
            settings.retry_backoff_base_seconds * (2 ** max(0, attempts - 1)),
        )
        if retry_after is not None:
            return min(settings.retry_backoff_max_seconds, max(int(retry_after), exp_delay))
        return int(exp_delay)

    def reconcile_unknown_sends(
        self,
        transport: MailTransport,
        *,
        owner_id: str,
        fencing_token: int,
        max_items: int = 5,
    ) -> tuple[int, bool]:
        """Reconcile expired 'sending' leases and 'unknown' items against Sent mail.

        Returns (reconciled_sent_count, auth_required).
        """
        now_utc = self.clock.now_utc()
        with write_connection(self.db_path) as conn:
            self.automation_repository.verify_lease(
                owner_id, fencing_token, now_utc, conn
            )
            reclaimed = self.mail_repository.reclaim_expired_sending_to_unknown(
                now_utc, conn
            )
            if reclaimed > 0:
                log_event(_LOGGER, "outbox_sending_lease_expired", count=reclaimed)
            unknown_items = self.mail_repository.list_unknown(
                limit=max_items, connection=conn
            )

        reconciled_count = 0
        for item in unknown_items:
            if item.transport_mode.value != transport.transport_mode:
                continue
            try:
                found = transport.find_sent_by_rfc_message_id(
                    item.rfc_message_id,
                    expected_sender=item.sender_account,
                    expected_recipient=item.recipient_email,
                )
            except MailAuthError as exc:
                log_event(
                    _LOGGER,
                    "outbox_reconcile_auth_required",
                    outbox_id=item.id[:8],
                    code=exc.code.value,
                )
                return reconciled_count, True
            except Exception as exc:
                log_event(
                    _LOGGER,
                    "outbox_reconcile_deferred",
                    outbox_id=item.id[:8],
                    error_type=type(exc).__name__,
                )
                continue

            if found is not None:
                update_now = self.clock.now_utc()
                with write_connection(self.db_path) as conn:
                    self.automation_repository.verify_lease(
                        owner_id, fencing_token, update_now, conn
                    )
                    self.mail_repository.resolve_unknown_as_sent(
                        item.id,
                        provider_message_id=found.provider_message_id,
                        provider_thread_id=found.provider_thread_id,
                        sent_at_utc=found.sent_at_utc or update_now,
                        updated_at_utc=update_now,
                        connection=conn,
                    )
                    reconciled_count += 1
                    log_event(
                        _LOGGER,
                        "outbox_unknown_reconciled_sent",
                        outbox_id=item.id[:8],
                        mail_kind=item.mail_kind.value,
                    )

        return reconciled_count, False

    def flush_due_outbox(
        self,
        transport: MailTransport,
        *,
        owner_id: str,
        fencing_token: int,
        batch_limit: int = 10,
    ) -> OutboxFlushStats:
        """Send due outbox items with short transactions and zero network under DB lock."""
        stats = OutboxFlushStats()
        settings = self.get_settings()

        with write_connection(self.db_path) as conn:
            now_utc = self.clock.now_utc()
            self.automation_repository.verify_lease(
                owner_id, fencing_token, now_utc, conn
            )
            due_items = self.mail_repository.list_due_sendable(
                now_utc, limit=batch_limit, connection=conn
            )

        for candidate in due_items:
            now_utc = self.clock.now_utc()
            lease_token = str(uuid4())

            # Fail closed on transport mismatch without touching or sending via wrong transport
            if candidate.transport_mode.value != transport.transport_mode:
                stats.failed += 1
                stats.last_error_code = ErrorCode.AUTOMATION_CONFIG_ERROR.value
                stats.last_error_detail = (
                    f"Outbox item transport {candidate.transport_mode.value!r} "
                    f"does not match worker transport {transport.transport_mode!r}."
                )
                log_event(
                    _LOGGER,
                    "outbox_transport_mismatch",
                    outbox_id=candidate.id[:8],
                    expected=candidate.transport_mode.value,
                    actual=transport.transport_mode,
                )
                continue

            with write_connection(self.db_path) as conn:
                self.automation_repository.verify_lease(
                    owner_id, fencing_token, now_utc, conn
                )
                fresh = self.mail_repository.get_by_id(candidate.id, conn)
                if fresh is None or fresh.state not in {
                    OutboxState.QUEUED,
                    OutboxState.RETRY,
                }:
                    continue

                if (
                    fresh.mail_kind == MailKind.DAILY_REPORT
                    and fresh.report_version is not None
                    and fresh.report_version > 1
                    and self.mail_repository.has_blocking_earlier_report_version(
                        fresh.schedule_id, fresh.report_version, conn
                    )
                ):
                    continue

                if (
                    fresh.mail_kind != MailKind.DAILY_REPORT
                    and fresh.not_after_utc is not None
                    and now_utc >= fresh.not_after_utc
                ):
                    reason_code = (
                        "STALE_REMINDER_AFTER_START"
                        if fresh.mail_kind.value == "REMINDER"
                        else "CUTOFF_EXCEEDED"
                    )
                    self.mail_repository.mark_skipped_before_send(
                        fresh.id,
                        reason_code=reason_code,
                        reason_detail="Delivery window expired before send attempt.",
                        updated_at_utc=now_utc,
                        connection=conn,
                    )
                    stats.skipped += 1
                    log_event(
                        _LOGGER,
                        "outbox_skipped_stale",
                        outbox_id=fresh.id[:8],
                        code=reason_code,
                    )
                    continue

                claimed = self.mail_repository.claim_for_send(
                    fresh.id,
                    owner_id=owner_id,
                    lease_token=lease_token,
                    now_utc=now_utc,
                    lease_seconds=settings.lease_ttl_seconds,
                    connection=conn,
                )
                if claimed is None:
                    continue

            # Network call strictly OUTSIDE any SQLite transaction
            send_req = MailSendRequest(
                sender_account=claimed.sender_account,
                recipient_email=claimed.recipient_email,
                subject=claimed.subject,
                body_text=claimed.body_text,
                rfc_message_id=claimed.rfc_message_id,
                correlation_marker=claimed.correlation_marker,
                mail_kind=claimed.mail_kind,
                local_date=claimed.local_date,
            )

            outcome_kind = "sent"
            send_result = None
            err_obj: Exception | None = None
            try:
                transport.validate_account(claimed.sender_account)
                send_result = transport.send_message(send_req)
            except MailAuthError as exc:
                outcome_kind = "auth"
                err_obj = exc
            except MailSendUncertainError as exc:
                outcome_kind = "unknown"
                err_obj = exc
            except MailTransientError as exc:
                outcome_kind = "transient"
                err_obj = exc
            except MailPermanentError as exc:
                outcome_kind = "permanent"
                err_obj = exc
            except Exception as exc:
                outcome_kind = "unknown"
                err_obj = exc

            done_utc = self.clock.now_utc()
            with write_connection(self.db_path) as conn:
                try:
                    self.automation_repository.verify_lease(
                        owner_id, fencing_token, done_utc, conn
                    )
                except WorkerLeaseLostError:
                    # Do not commit under lost lease; expired sending lease will reconcile to unknown.
                    raise

                if outcome_kind == "sent" and send_result is not None:
                    self.mail_repository.mark_sent(
                        claimed.id,
                        lease_token=lease_token,
                        provider_message_id=send_result.provider_message_id,
                        provider_thread_id=send_result.provider_thread_id,
                        sent_at_utc=send_result.sent_at_utc,
                        updated_at_utc=done_utc,
                        connection=conn,
                    )
                    stats.sent += 1
                    log_event(
                        _LOGGER,
                        "outbox_sent",
                        outbox_id=claimed.id[:8],
                        mail_kind=claimed.mail_kind.value,
                    )
                elif outcome_kind == "unknown":
                    detail = str(err_obj) if err_obj else "Uncertain send outcome."
                    self.mail_repository.mark_unknown(
                        claimed.id,
                        lease_token=lease_token,
                        error_code=ErrorCode.MAIL_SEND_UNKNOWN.value,
                        error_detail=detail,
                        updated_at_utc=done_utc,
                        connection=conn,
                    )
                    stats.unknown += 1
                    stats.last_error_code = ErrorCode.MAIL_SEND_UNKNOWN.value
                    stats.last_error_detail = detail[:200]
                    log_event(
                        _LOGGER,
                        "outbox_send_unknown",
                        outbox_id=claimed.id[:8],
                        code=ErrorCode.MAIL_SEND_UNKNOWN.value,
                    )
                elif outcome_kind == "auth":
                    detail = str(err_obj) if err_obj else "Gmail reauthorization required."
                    # Keep retryable after operator reauthorizes, unless max attempts exceeded
                    next_try = done_utc + timedelta(seconds=settings.retry_backoff_base_seconds)
                    self.mail_repository.mark_retry(
                        claimed.id,
                        lease_token=lease_token,
                        next_attempt_utc=next_try,
                        error_code=ErrorCode.MAIL_AUTH_REQUIRED.value,
                        error_detail=detail,
                        updated_at_utc=done_utc,
                        connection=conn,
                    )
                    stats.auth_required = True
                    stats.retried += 1
                    stats.last_error_code = ErrorCode.MAIL_AUTH_REQUIRED.value
                    stats.last_error_detail = detail[:200]
                    log_event(
                        _LOGGER,
                        "outbox_auth_paused",
                        outbox_id=claimed.id[:8],
                        code=ErrorCode.MAIL_AUTH_REQUIRED.value,
                    )
                    break
                elif outcome_kind == "transient":
                    retry_after = (
                        err_obj.retry_after_seconds
                        if isinstance(err_obj, MailTransientError)
                        else None
                    )
                    delay = self._compute_backoff_seconds(claimed.attempts, retry_after)
                    next_try = done_utc + timedelta(seconds=delay)
                    if claimed.not_after_utc is not None and next_try >= claimed.not_after_utc:
                        self.mail_repository.mark_skipped_before_send(
                            claimed.id,
                            reason_code="STALE_RETRY_SKIPPED",
                            reason_detail="Next retry would occur after task start or cutoff.",
                            updated_at_utc=done_utc,
                            connection=conn,
                        )
                        stats.skipped += 1
                    elif claimed.attempts >= settings.max_send_attempts:
                        detail = str(err_obj) if err_obj else "Retry budget exhausted."
                        self.mail_repository.mark_dead(
                            claimed.id,
                            lease_token=lease_token,
                            error_code=ErrorCode.MAIL_TRANSIENT.value,
                            error_detail=f"Exhausted {settings.max_send_attempts} attempts: {detail}",
                            updated_at_utc=done_utc,
                            connection=conn,
                        )
                        stats.failed += 1
                        stats.last_error_code = ErrorCode.MAIL_TRANSIENT.value
                        stats.last_error_detail = detail[:200]
                    else:
                        detail = str(err_obj) if err_obj else "Temporary transport error."
                        self.mail_repository.mark_retry(
                            claimed.id,
                            lease_token=lease_token,
                            next_attempt_utc=next_try,
                            error_code=ErrorCode.MAIL_TRANSIENT.value,
                            error_detail=detail,
                            updated_at_utc=done_utc,
                            connection=conn,
                        )
                        stats.retried += 1
                        stats.last_error_code = ErrorCode.MAIL_TRANSIENT.value
                        stats.last_error_detail = detail[:200]
                else:
                    detail = str(err_obj) if err_obj else "Permanent send rejection."
                    self.mail_repository.mark_dead(
                        claimed.id,
                        lease_token=lease_token,
                        error_code=ErrorCode.MAIL_PERMANENT_FAILURE.value,
                        error_detail=detail,
                        updated_at_utc=done_utc,
                        connection=conn,
                    )
                    stats.failed += 1
                    stats.last_error_code = ErrorCode.MAIL_PERMANENT_FAILURE.value
                    stats.last_error_detail = detail[:200]

        return stats

    def operator_reconcile_unknown(
        self,
        outbox_id: str,
        transport: MailTransport,
    ) -> dict[str, Any]:
        """Explicit operator reconciliation check for one unknown outbox item."""
        item = self.mail_repository.get_by_id(outbox_id)
        if item is None:
            raise NotFoundError(f"Outbox item {outbox_id!r} not found.")
        if item.state != OutboxState.UNKNOWN:
            return {"resolved": False, "state": item.state.value, "message": "Item is not in unknown state."}
        if item.transport_mode.value != transport.transport_mode:
            raise AutomationConfigError(
                f"Cannot reconcile {item.transport_mode.value!r} item using {transport.transport_mode!r} transport."
            )

        found = transport.find_sent_by_rfc_message_id(
            item.rfc_message_id,
            expected_sender=item.sender_account,
            expected_recipient=item.recipient_email,
        )
        if found is None:
            return {
                "resolved": False,
                "state": item.state.value,
                "message": "Message not found in Sent mail yet. Remains unknown for operator review.",
            }

        now_utc = self.clock.now_utc()
        with write_connection(self.db_path) as conn:
            updated = self.mail_repository.resolve_unknown_as_sent(
                item.id,
                provider_message_id=found.provider_message_id,
                provider_thread_id=found.provider_thread_id,
                sent_at_utc=found.sent_at_utc or now_utc,
                updated_at_utc=now_utc,
                connection=conn,
            )
        return {
            "resolved": True,
            "state": updated.state.value,
            "message": "Verified in Sent mail and marked sent.",
        }

    def operator_retry_unknown(
        self,
        outbox_id: str,
        *,
        duplicate_risk_acknowledged: bool,
        operation_id: str | None = None,
    ) -> MailOutboxItem:
        """Explicitly re-queue an unknown item ONLY when operator acknowledges duplicate risk."""
        if not duplicate_risk_acknowledged:
            raise ValidationError(
                "Operator must explicitly acknowledge duplicate email risk before retrying an unknown send."
            )

        now_utc = self.clock.now_utc()
        req_hash = canonical_request_hash(
            {"op": "operator_retry_unknown", "outbox_id": outbox_id}
        )
        with write_connection(self.db_path) as conn:
            if operation_id:
                replay = self.receipt_repository.check_replay(operation_id, req_hash, conn)
                if replay is not None:
                    return MailOutboxItem.model_validate(replay["item"])

            updated = self.mail_repository.resolve_unknown_manual_retry(
                outbox_id,
                due_at_utc=now_utc,
                updated_at_utc=now_utc,
                connection=conn,
            )
            if operation_id:
                self.receipt_repository.save_receipt(
                    operation_id=operation_id,
                    operation_type="operator_retry_unknown",
                    request_hash=req_hash,
                    schedule_date=updated.local_date,
                    status="ok",
                    result_dict={"item": updated.model_dump(mode="json")},
                    created_at=now_utc,
                    connection=conn,
                )
            log_event(
                _LOGGER,
                "operator_retry_unknown_authorized",
                outbox_id=updated.id[:8],
            )
            return updated

    def operator_mark_unknown_abandoned(
        self,
        outbox_id: str,
        *,
        operation_id: str | None = None,
    ) -> MailOutboxItem:
        """Mark an unknown item dead/abandoned so it is never resent."""
        now_utc = self.clock.now_utc()
        req_hash = canonical_request_hash(
            {"op": "operator_abandon_unknown", "outbox_id": outbox_id}
        )
        with write_connection(self.db_path) as conn:
            if operation_id:
                replay = self.receipt_repository.check_replay(operation_id, req_hash, conn)
                if replay is not None:
                    return MailOutboxItem.model_validate(replay["item"])

            updated = self.mail_repository.resolve_unknown_as_dead(
                outbox_id,
                reason_detail="Operator marked unknown send as abandoned without resend.",
                updated_at_utc=now_utc,
                connection=conn,
            )
            if operation_id:
                self.receipt_repository.save_receipt(
                    operation_id=operation_id,
                    operation_type="operator_abandon_unknown",
                    request_hash=req_hash,
                    schedule_date=updated.local_date,
                    status="ok",
                    result_dict={"item": updated.model_dump(mode="json")},
                    created_at=now_utc,
                    connection=conn,
                )
            return updated
