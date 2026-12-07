"""Persistence repository for durable mail outbox, leases, and unknown-send reconciliation."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from sqlite3 import Connection

from core.errors import ErrorCode, NotFoundError, ValidationError
from database.connection import read_connection, write_connection
from models.automation import MailOutboxItem, OutboxState
from utils.clock import format_utc_iso


def _row_to_outbox(row) -> MailOutboxItem:
    return MailOutboxItem.model_validate(dict(row))


class MailRepository:
    def __init__(self, db_path: Path | str | None = None):
        self.db_path = db_path

    def enqueue_idempotent(
        self,
        item: MailOutboxItem,
        connection: Connection,
    ) -> tuple[MailOutboxItem, bool]:
        """Insert one outbox row idempotently by unique message_key; returns (item, created)."""
        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO mail_outbox (
                id, message_key, schedule_id, local_date, event_id, mail_kind,
                transport_mode, sender_account, recipient_email, subject, body_text,
                rfc_message_id, correlation_marker, task_id, report_version, not_after_utc,
                created_at_utc, due_at_utc, state, attempts, next_attempt_utc,
                lease_owner, lease_token, lease_expires_utc,
                provider_message_id, provider_thread_id, sent_at_utc,
                last_error_code, last_error_detail, updated_at_utc
            )
            VALUES (
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?
            )
            """,
            (
                item.id,
                item.message_key,
                item.schedule_id,
                item.local_date.isoformat(),
                item.event_id,
                item.mail_kind.value,
                item.transport_mode.value,
                item.sender_account,
                item.recipient_email,
                item.subject,
                item.body_text,
                item.rfc_message_id,
                item.correlation_marker,
                item.task_id,
                item.report_version,
                format_utc_iso(item.not_after_utc) if item.not_after_utc else None,
                format_utc_iso(item.created_at_utc),
                format_utc_iso(item.due_at_utc),
                item.state.value,
                item.attempts,
                format_utc_iso(item.next_attempt_utc) if item.next_attempt_utc else None,
                item.lease_owner,
                item.lease_token,
                format_utc_iso(item.lease_expires_utc) if item.lease_expires_utc else None,
                item.provider_message_id,
                item.provider_thread_id,
                format_utc_iso(item.sent_at_utc) if item.sent_at_utc else None,
                item.last_error_code,
                item.last_error_detail,
                format_utc_iso(item.updated_at_utc),
            ),
        )
        created = cursor.rowcount == 1
        row = connection.execute(
            "SELECT * FROM mail_outbox WHERE message_key = ?",
            (item.message_key,),
        ).fetchone()
        assert row is not None
        return _row_to_outbox(row), created

    def get_by_id(
        self,
        outbox_id: str,
        connection: Connection | None = None,
    ) -> MailOutboxItem | None:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.get_by_id(outbox_id, conn)

        row = connection.execute(
            "SELECT * FROM mail_outbox WHERE id = ?",
            (outbox_id,),
        ).fetchone()
        return _row_to_outbox(row) if row is not None else None

    def list_for_date(
        self,
        local_date: date,
        connection: Connection | None = None,
    ) -> list[MailOutboxItem]:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.list_for_date(local_date, conn)

        rows = connection.execute(
            """
            SELECT * FROM mail_outbox
            WHERE local_date = ?
            ORDER BY due_at_utc ASC, created_at_utc ASC, id ASC
            """,
            (local_date.isoformat(),),
        ).fetchall()
        return [_row_to_outbox(r) for r in rows]

    def list_for_schedule(
        self,
        schedule_id: str,
        connection: Connection | None = None,
    ) -> list[MailOutboxItem]:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.list_for_schedule(schedule_id, conn)

        rows = connection.execute(
            """
            SELECT * FROM mail_outbox
            WHERE schedule_id = ?
            ORDER BY due_at_utc ASC, created_at_utc ASC, id ASC
            """,
            (schedule_id,),
        ).fetchall()
        return [_row_to_outbox(r) for r in rows]

    def list_unknown(
        self,
        *,
        limit: int = 20,
        connection: Connection | None = None,
    ) -> list[MailOutboxItem]:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.list_unknown(limit=limit, connection=conn)

        rows = connection.execute(
            """
            SELECT * FROM mail_outbox
            WHERE state = 'unknown'
            ORDER BY updated_at_utc ASC, id ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [_row_to_outbox(r) for r in rows]

    def list_due_sendable(
        self,
        now_utc: datetime,
        *,
        limit: int = 20,
        connection: Connection | None = None,
    ) -> list[MailOutboxItem]:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.list_due_sendable(now_utc, limit=limit, connection=conn)

        now_str = format_utc_iso(now_utc)
        rows = connection.execute(
            """
            SELECT * FROM mail_outbox
            WHERE state IN ('queued', 'retry')
              AND due_at_utc <= ?
              AND (next_attempt_utc IS NULL OR next_attempt_utc <= ?)
            ORDER BY due_at_utc ASC, COALESCE(report_version, 0) ASC, created_at_utc ASC, id ASC
            LIMIT ?
            """,
            (now_str, now_str, limit),
        ).fetchall()
        return [_row_to_outbox(r) for r in rows]

    def has_blocking_earlier_report_version(
        self,
        schedule_id: str,
        report_version: int,
        connection: Connection | None = None,
    ) -> bool:
        """Return True when an earlier DAILY_REPORT version is queued/sending/retry/unknown."""
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.has_blocking_earlier_report_version(
                    schedule_id, report_version, conn
                )

        row = connection.execute(
            """
            SELECT 1 FROM mail_outbox
            WHERE schedule_id = ?
              AND mail_kind = 'DAILY_REPORT'
              AND report_version IS NOT NULL
              AND report_version < ?
              AND state IN ('queued', 'sending', 'retry', 'unknown')
            LIMIT 1
            """,
            (schedule_id, report_version),
        ).fetchone()
        return row is not None

    def reclaim_expired_sending_to_unknown(
        self,
        now_utc: datetime,
        connection: Connection,
    ) -> int:
        """Any expired 'sending' lease means process crashed mid-send -> mark 'unknown' (no blind resend)."""
        now_str = format_utc_iso(now_utc)
        cursor = connection.execute(
            """
            UPDATE mail_outbox
            SET
                state = 'unknown',
                lease_owner = NULL,
                lease_token = NULL,
                lease_expires_utc = NULL,
                last_error_code = 'MAIL_SEND_UNKNOWN',
                last_error_detail = 'Worker lease expired during send; reconciliation required.',
                updated_at_utc = ?
            WHERE state = 'sending'
              AND lease_expires_utc IS NOT NULL
              AND lease_expires_utc <= ?
            """,
            (now_str, now_str),
        )
        return cursor.rowcount

    def claim_for_send(
        self,
        outbox_id: str,
        *,
        owner_id: str,
        lease_token: str,
        now_utc: datetime,
        lease_seconds: int,
        connection: Connection,
    ) -> MailOutboxItem | None:
        now_str = format_utc_iso(now_utc)
        exp_str = format_utc_iso(now_utc + timedelta(seconds=lease_seconds))
        cursor = connection.execute(
            """
            UPDATE mail_outbox
            SET
                state = 'sending',
                attempts = attempts + 1,
                lease_owner = ?,
                lease_token = ?,
                lease_expires_utc = ?,
                updated_at_utc = ?
            WHERE id = ?
              AND state IN ('queued', 'retry')
              AND due_at_utc <= ?
              AND (next_attempt_utc IS NULL OR next_attempt_utc <= ?)
            """,
            (owner_id, lease_token, exp_str, now_str, outbox_id, now_str, now_str),
        )
        if cursor.rowcount != 1:
            return None
        return self.get_by_id(outbox_id, connection)

    def mark_sent(
        self,
        outbox_id: str,
        *,
        lease_token: str,
        provider_message_id: str,
        provider_thread_id: str,
        sent_at_utc: datetime,
        updated_at_utc: datetime,
        connection: Connection,
    ) -> MailOutboxItem:
        cursor = connection.execute(
            """
            UPDATE mail_outbox
            SET
                state = 'sent',
                provider_message_id = ?,
                provider_thread_id = ?,
                sent_at_utc = ?,
                lease_owner = NULL,
                lease_token = NULL,
                lease_expires_utc = NULL,
                next_attempt_utc = NULL,
                last_error_code = NULL,
                last_error_detail = NULL,
                updated_at_utc = ?
            WHERE id = ? AND state = 'sending' AND lease_token = ?
            """,
            (
                provider_message_id,
                provider_thread_id,
                format_utc_iso(sent_at_utc),
                format_utc_iso(updated_at_utc),
                outbox_id,
                lease_token,
            ),
        )
        if cursor.rowcount != 1:
            raise ValidationError("Outbox lease mismatch when recording sent status.")
        updated = self.get_by_id(outbox_id, connection)
        assert updated is not None
        return updated

    def mark_retry(
        self,
        outbox_id: str,
        *,
        lease_token: str,
        next_attempt_utc: datetime,
        error_code: str,
        error_detail: str,
        updated_at_utc: datetime,
        connection: Connection,
    ) -> MailOutboxItem:
        cursor = connection.execute(
            """
            UPDATE mail_outbox
            SET
                state = 'retry',
                next_attempt_utc = ?,
                lease_owner = NULL,
                lease_token = NULL,
                lease_expires_utc = NULL,
                last_error_code = ?,
                last_error_detail = ?,
                updated_at_utc = ?
            WHERE id = ? AND state = 'sending' AND lease_token = ?
            """,
            (
                format_utc_iso(next_attempt_utc),
                error_code,
                error_detail[:300],
                format_utc_iso(updated_at_utc),
                outbox_id,
                lease_token,
            ),
        )
        if cursor.rowcount != 1:
            raise ValidationError("Outbox lease mismatch when recording retry status.")
        updated = self.get_by_id(outbox_id, connection)
        assert updated is not None
        return updated

    def mark_unknown(
        self,
        outbox_id: str,
        *,
        lease_token: str,
        error_code: str,
        error_detail: str,
        updated_at_utc: datetime,
        connection: Connection,
    ) -> MailOutboxItem:
        cursor = connection.execute(
            """
            UPDATE mail_outbox
            SET
                state = 'unknown',
                lease_owner = NULL,
                lease_token = NULL,
                lease_expires_utc = NULL,
                last_error_code = ?,
                last_error_detail = ?,
                updated_at_utc = ?
            WHERE id = ? AND state = 'sending' AND lease_token = ?
            """,
            (
                error_code,
                error_detail[:300],
                format_utc_iso(updated_at_utc),
                outbox_id,
                lease_token,
            ),
        )
        if cursor.rowcount != 1:
            raise ValidationError("Outbox lease mismatch when recording unknown status.")
        updated = self.get_by_id(outbox_id, connection)
        assert updated is not None
        return updated

    def mark_dead(
        self,
        outbox_id: str,
        *,
        lease_token: str,
        error_code: str,
        error_detail: str,
        updated_at_utc: datetime,
        connection: Connection,
    ) -> MailOutboxItem:
        cursor = connection.execute(
            """
            UPDATE mail_outbox
            SET
                state = 'dead',
                lease_owner = NULL,
                lease_token = NULL,
                lease_expires_utc = NULL,
                last_error_code = ?,
                last_error_detail = ?,
                updated_at_utc = ?
            WHERE id = ? AND state = 'sending' AND lease_token = ?
            """,
            (
                error_code,
                error_detail[:300],
                format_utc_iso(updated_at_utc),
                outbox_id,
                lease_token,
            ),
        )
        if cursor.rowcount != 1:
            raise ValidationError("Outbox lease mismatch when recording dead status.")
        updated = self.get_by_id(outbox_id, connection)
        assert updated is not None
        return updated

    def mark_skipped_before_send(
        self,
        outbox_id: str,
        *,
        reason_code: str,
        reason_detail: str,
        updated_at_utc: datetime,
        connection: Connection,
    ) -> MailOutboxItem:
        cursor = connection.execute(
            """
            UPDATE mail_outbox
            SET
                state = 'skipped',
                lease_owner = NULL,
                lease_token = NULL,
                lease_expires_utc = NULL,
                next_attempt_utc = NULL,
                last_error_code = ?,
                last_error_detail = ?,
                updated_at_utc = ?
            WHERE id = ? AND state IN ('queued', 'retry', 'sending')
            """,
            (
                reason_code,
                reason_detail[:300],
                format_utc_iso(updated_at_utc),
                outbox_id,
            ),
        )
        if cursor.rowcount != 1:
            raise NotFoundError(
                f"Outbox row {outbox_id!r} cannot be marked skipped.",
                code=ErrorCode.INVALID_INPUT,
            )
        updated = self.get_by_id(outbox_id, connection)
        assert updated is not None
        return updated

    def resolve_unknown_as_sent(
        self,
        outbox_id: str,
        *,
        provider_message_id: str,
        provider_thread_id: str,
        sent_at_utc: datetime,
        updated_at_utc: datetime,
        connection: Connection,
    ) -> MailOutboxItem:
        cursor = connection.execute(
            """
            UPDATE mail_outbox
            SET
                state = 'sent',
                provider_message_id = ?,
                provider_thread_id = ?,
                sent_at_utc = ?,
                last_error_code = NULL,
                last_error_detail = NULL,
                updated_at_utc = ?
            WHERE id = ? AND state = 'unknown'
            """,
            (
                provider_message_id,
                provider_thread_id,
                format_utc_iso(sent_at_utc),
                format_utc_iso(updated_at_utc),
                outbox_id,
            ),
        )
        if cursor.rowcount != 1:
            raise NotFoundError(
                f"Unknown outbox row {outbox_id!r} not found or already resolved.",
                code=ErrorCode.INVALID_INPUT,
            )
        updated = self.get_by_id(outbox_id, connection)
        assert updated is not None
        return updated

    def resolve_unknown_manual_retry(
        self,
        outbox_id: str,
        *,
        due_at_utc: datetime,
        updated_at_utc: datetime,
        connection: Connection,
    ) -> MailOutboxItem:
        cursor = connection.execute(
            """
            UPDATE mail_outbox
            SET
                state = 'queued',
                next_attempt_utc = ?,
                last_error_code = 'OPERATOR_RETRY_AUTHORIZED',
                last_error_detail = 'Operator explicitly authorized retry after unknown send.',
                updated_at_utc = ?
            WHERE id = ? AND state = 'unknown'
            """,
            (
                format_utc_iso(due_at_utc),
                format_utc_iso(updated_at_utc),
                outbox_id,
            ),
        )
        if cursor.rowcount != 1:
            raise NotFoundError(
                f"Unknown outbox row {outbox_id!r} not found or already resolved.",
                code=ErrorCode.INVALID_INPUT,
            )
        updated = self.get_by_id(outbox_id, connection)
        assert updated is not None
        return updated

    def resolve_unknown_as_dead(
        self,
        outbox_id: str,
        *,
        reason_detail: str,
        updated_at_utc: datetime,
        connection: Connection,
    ) -> MailOutboxItem:
        cursor = connection.execute(
            """
            UPDATE mail_outbox
            SET
                state = 'dead',
                last_error_code = 'OPERATOR_MARKED_DEAD',
                last_error_detail = ?,
                updated_at_utc = ?
            WHERE id = ? AND state = 'unknown'
            """,
            (
                reason_detail[:300],
                format_utc_iso(updated_at_utc),
                outbox_id,
            ),
        )
        if cursor.rowcount != 1:
            raise NotFoundError(
                f"Unknown outbox row {outbox_id!r} not found or already resolved.",
                code=ErrorCode.INVALID_INPUT,
            )
        updated = self.get_by_id(outbox_id, connection)
        assert updated is not None
        return updated
