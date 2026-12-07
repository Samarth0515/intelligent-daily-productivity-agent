"""Repository for Phase 5 inbound messages, immutable feedback audits, cursors, and consent."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from sqlite3 import Connection

from database.connection import read_connection, write_connection
from models.feedback import (
    FeedbackAuditEvent,
    FeedbackOutcome,
    InboundMessage,
    InboundState,
    TaskFeedbackCursor,
)
from utils.clock import format_utc_iso


class FeedbackRepository:
    def __init__(self, db_path: Path | str | None = None):
        self.db_path = db_path

    def insert_inbound_idempotent(
        self,
        inbound: InboundMessage,
        connection: Connection,
    ) -> tuple[InboundMessage, bool]:
        """Insert inbound message idempotently by (mailbox_account, provider_message_id)."""
        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO inbound_messages (
                id, mailbox_account, provider_message_id, provider_thread_id,
                schedule_id, local_date, rfc_message_id, in_reply_to,
                references_header, sender_email, recipient_email,
                provider_internal_date_utc, discovered_at_utc, content_hash,
                reply_excerpt, state, attempts, next_attempt_utc,
                lease_owner, lease_token, lease_expires_utc,
                processed_at_utc, reason_code, reason_detail
            )
            VALUES (
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?
            )
            """,
            (
                inbound.id,
                inbound.mailbox_account,
                inbound.provider_message_id,
                inbound.provider_thread_id,
                inbound.schedule_id,
                inbound.local_date.isoformat() if inbound.local_date else None,
                inbound.rfc_message_id,
                inbound.in_reply_to,
                inbound.references_header,
                inbound.sender_email,
                inbound.recipient_email,
                format_utc_iso(inbound.provider_internal_date_utc),
                format_utc_iso(inbound.discovered_at_utc),
                inbound.content_hash,
                inbound.reply_excerpt,
                inbound.state.value,
                inbound.attempts,
                format_utc_iso(inbound.next_attempt_utc)
                if inbound.next_attempt_utc
                else None,
                inbound.lease_owner,
                inbound.lease_token,
                format_utc_iso(inbound.lease_expires_utc)
                if inbound.lease_expires_utc
                else None,
                format_utc_iso(inbound.processed_at_utc)
                if inbound.processed_at_utc
                else None,
                inbound.reason_code,
                inbound.reason_detail[:300] if inbound.reason_detail else None,
            ),
        )
        created = cursor.rowcount == 1
        row = connection.execute(
            """
            SELECT * FROM inbound_messages
            WHERE mailbox_account = ? AND provider_message_id = ?
            """,
            (inbound.mailbox_account, inbound.provider_message_id),
        ).fetchone()
        assert row is not None
        return InboundMessage.from_row(row), created

    def get_inbound_by_id(
        self,
        inbound_id: str,
        connection: Connection | None = None,
    ) -> InboundMessage | None:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.get_inbound_by_id(inbound_id, conn)
        row = connection.execute(
            "SELECT * FROM inbound_messages WHERE id = ?",
            (inbound_id,),
        ).fetchone()
        return InboundMessage.from_row(row) if row is not None else None

    def exists_inbound(
        self,
        mailbox_account: str,
        provider_message_id: str,
        connection: Connection | None = None,
    ) -> bool:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.exists_inbound(mailbox_account, provider_message_id, conn)
        row = connection.execute(
            """
            SELECT 1 FROM inbound_messages
            WHERE mailbox_account = ? AND provider_message_id = ?
            """,
            (mailbox_account, provider_message_id),
        ).fetchone()
        return row is not None

    def latest_processed_content_hash(
        self,
        schedule_id: str,
        *,
        exclude_inbound_id: str,
        connection: Connection,
    ) -> str | None:
        row = connection.execute(
            """
            SELECT content_hash FROM inbound_messages
            WHERE schedule_id = ?
              AND id != ?
              AND state IN ('applied', 'noop')
            ORDER BY provider_internal_date_utc DESC, provider_message_id DESC
            LIMIT 1
            """,
            (schedule_id, exclude_inbound_id),
        ).fetchone()
        return str(row["content_hash"]) if row is not None else None

    def reclaim_expired_inbound_leases(
        self,
        now_utc: datetime,
        connection: Connection,
    ) -> int:
        now_str = format_utc_iso(now_utc)
        cursor = connection.execute(
            """
            UPDATE inbound_messages
            SET
                state = 'retry',
                lease_owner = NULL,
                lease_token = NULL,
                lease_expires_utc = NULL,
                next_attempt_utc = COALESCE(next_attempt_utc, ?)
            WHERE state = 'processing'
              AND lease_expires_utc IS NOT NULL
              AND lease_expires_utc <= ?
            """,
            (now_str, now_str),
        )
        return cursor.rowcount

    def list_eligible_inbound(
        self,
        now_utc: datetime,
        *,
        limit: int = 20,
        connection: Connection | None = None,
    ) -> list[InboundMessage]:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.list_eligible_inbound(now_utc, limit=limit, connection=conn)
        now_str = format_utc_iso(now_utc)
        rows = connection.execute(
            """
            SELECT im.* FROM inbound_messages im
            LEFT JOIN automation_days ad ON ad.schedule_id = im.schedule_id
            WHERE im.state IN ('received', 'retry')
              AND (im.next_attempt_utc IS NULL OR im.next_attempt_utc <= ?)
            ORDER BY
              COALESCE(ad.cutoff_utc, '9999-12-31T23:59:59+00:00') ASC,
              im.provider_internal_date_utc ASC,
              im.provider_message_id ASC
            LIMIT ?
            """,
            (now_str, limit),
        ).fetchall()
        return [InboundMessage.from_row(r) for r in rows]

    def claim_inbound(
        self,
        inbound_id: str,
        *,
        owner_id: str,
        lease_token: str,
        now_utc: datetime,
        lease_seconds: int,
        connection: Connection,
    ) -> InboundMessage | None:
        now_str = format_utc_iso(now_utc)
        exp_str = format_utc_iso(now_utc + timedelta(seconds=lease_seconds))
        cursor = connection.execute(
            """
            UPDATE inbound_messages
            SET
                state = 'processing',
                attempts = attempts + 1,
                lease_owner = ?,
                lease_token = ?,
                lease_expires_utc = ?
            WHERE id = ?
              AND state IN ('received', 'retry')
              AND (next_attempt_utc IS NULL OR next_attempt_utc <= ?)
            """,
            (owner_id, lease_token, exp_str, inbound_id, now_str),
        )
        if cursor.rowcount != 1:
            return None
        return self.get_inbound_by_id(inbound_id, connection)

    def update_inbound_outcome(
        self,
        inbound_id: str,
        *,
        state: InboundState,
        processed_at_utc: datetime,
        reason_code: str | None = None,
        reason_detail: str | None = None,
        next_attempt_utc: datetime | None = None,
        lease_token: str | None = None,
        connection: Connection,
    ) -> InboundMessage:
        where_clause = "WHERE id = ?"
        params: list[object] = [
            state.value,
            format_utc_iso(processed_at_utc),
            reason_code,
            reason_detail[:300] if reason_detail else None,
            format_utc_iso(next_attempt_utc) if next_attempt_utc else None,
            inbound_id,
        ]
        if lease_token is not None:
            where_clause += " AND lease_token = ?"
            params.append(lease_token)

        connection.execute(
            f"""
            UPDATE inbound_messages
            SET
                state = ?,
                processed_at_utc = ?,
                reason_code = ?,
                reason_detail = ?,
                next_attempt_utc = ?,
                lease_owner = NULL,
                lease_token = NULL,
                lease_expires_utc = NULL
            {where_clause}
            """,
            tuple(params),
        )
        updated = self.get_inbound_by_id(inbound_id, connection)
        assert updated is not None
        return updated

    def mark_pending_inbound_late_for_schedule(
        self,
        schedule_id: str,
        *,
        now_utc: datetime,
        connection: Connection,
    ) -> int:
        cursor = connection.execute(
            """
            UPDATE inbound_messages
            SET
                state = 'late',
                processed_at_utc = ?,
                reason_code = 'FEEDBACK_CUTOFF',
                reason_detail = 'Day reached 23:59 local cutoff before feedback commit.',
                lease_owner = NULL,
                lease_token = NULL,
                lease_expires_utc = NULL
            WHERE schedule_id = ?
              AND state IN ('received', 'processing', 'retry')
            """,
            (format_utc_iso(now_utc), schedule_id),
        )
        return cursor.rowcount

    def list_inbound_for_schedule(
        self,
        schedule_id: str,
        connection: Connection | None = None,
    ) -> list[InboundMessage]:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.list_inbound_for_schedule(schedule_id, conn)
        rows = connection.execute(
            """
            SELECT * FROM inbound_messages
            WHERE schedule_id = ?
            ORDER BY provider_internal_date_utc DESC, provider_message_id DESC
            """,
            (schedule_id,),
        ).fetchall()
        return [InboundMessage.from_row(r) for r in rows]

    def get_cursor(
        self,
        task_id: str,
        connection: Connection,
    ) -> TaskFeedbackCursor | None:
        row = connection.execute(
            "SELECT * FROM task_feedback_cursors WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        return TaskFeedbackCursor.from_row(row) if row is not None else None

    def upsert_cursor(
        self,
        cursor_obj: TaskFeedbackCursor,
        connection: Connection,
    ) -> TaskFeedbackCursor:
        connection.execute(
            """
            INSERT INTO task_feedback_cursors (
                task_id, schedule_id, last_inbound_id, last_internal_date_utc,
                last_provider_message_id, last_outcome, last_normalized_note, updated_at_utc
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                last_inbound_id = excluded.last_inbound_id,
                last_internal_date_utc = excluded.last_internal_date_utc,
                last_provider_message_id = excluded.last_provider_message_id,
                last_outcome = excluded.last_outcome,
                last_normalized_note = excluded.last_normalized_note,
                updated_at_utc = excluded.updated_at_utc
            """,
            (
                cursor_obj.task_id,
                cursor_obj.schedule_id,
                cursor_obj.last_inbound_id,
                format_utc_iso(cursor_obj.last_internal_date_utc),
                cursor_obj.last_provider_message_id,
                cursor_obj.last_outcome.value,
                cursor_obj.last_normalized_note,
                format_utc_iso(cursor_obj.updated_at_utc),
            ),
        )
        saved = self.get_cursor(cursor_obj.task_id, connection)
        assert saved is not None
        return saved

    def insert_feedback_audit(
        self,
        event: FeedbackAuditEvent,
        connection: Connection,
    ) -> FeedbackAuditEvent:
        connection.execute(
            """
            INSERT OR IGNORE INTO feedback_events (
                id, inbound_id, schedule_id, task_id, local_date, outcome,
                feedback_note, evidence_quote, source_internal_date_utc,
                source_provider_message_id, received_at_utc, applied_at_utc,
                event_disposition, before_status, before_feedback,
                after_status, after_feedback
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.id,
                event.inbound_id,
                event.schedule_id,
                event.task_id,
                event.local_date.isoformat(),
                event.outcome.value,
                event.feedback_note,
                event.evidence_quote,
                format_utc_iso(event.source_internal_date_utc),
                event.source_provider_message_id,
                format_utc_iso(event.received_at_utc),
                format_utc_iso(event.applied_at_utc),
                event.event_disposition.value,
                event.before_status,
                event.before_feedback,
                event.after_status,
                event.after_feedback,
            ),
        )
        row = connection.execute(
            "SELECT * FROM feedback_events WHERE inbound_id = ? AND task_id = ?",
            (event.inbound_id, event.task_id),
        ).fetchone()
        assert row is not None
        return FeedbackAuditEvent.from_row(row)

    def list_audit_events_for_schedule(
        self,
        schedule_id: str,
        connection: Connection | None = None,
    ) -> list[FeedbackAuditEvent]:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.list_audit_events_for_schedule(schedule_id, conn)
        rows = connection.execute(
            """
            SELECT * FROM feedback_events
            WHERE schedule_id = ?
            ORDER BY applied_at_utc DESC, id DESC
            """,
            (schedule_id,),
        ).fetchall()
        return [FeedbackAuditEvent.from_row(r) for r in rows]

    def list_pollable_threads(
        self,
        *,
        limit: int = 20,
        connection: Connection | None = None,
    ) -> list[dict[str, object]]:
        """List distinct known sent provider_thread_id rows for unfrozen level-5+ days."""
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.list_pollable_threads(limit=limit, connection=conn)
        rows = connection.execute(
            """
            SELECT
                mo.provider_thread_id,
                mo.schedule_id,
                ad.local_date,
                ad.sender_account,
                ad.recipient_email,
                ad.transport_mode,
                ad.activated_at,
                ad.cutoff_utc,
                ad.correlation_marker,
                ad.feature_level
            FROM mail_outbox mo
            JOIN automation_days ad ON ad.schedule_id = mo.schedule_id
            WHERE mo.state = 'sent'
              AND mo.provider_thread_id IS NOT NULL
              AND ad.frozen_at IS NULL
              AND ad.feature_level >= 5
            GROUP BY mo.provider_thread_id, mo.schedule_id
            ORDER BY MAX(mo.sent_at_utc) DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_known_outbox_identifiers_for_schedule(
        self,
        schedule_id: str,
        connection: Connection | None = None,
    ) -> tuple[set[str], set[str]]:
        """Return (known_provider_message_ids, known_rfc_message_ids) for app outbound exclusion."""
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.list_known_outbox_identifiers_for_schedule(schedule_id, conn)
        rows = connection.execute(
            """
            SELECT provider_message_id, rfc_message_id
            FROM mail_outbox
            WHERE schedule_id = ?
            """,
            (schedule_id,),
        ).fetchall()
        prov_ids = {
            str(r["provider_message_id"]).strip()
            for r in rows
            if r["provider_message_id"]
        }
        rfc_ids = {
            str(r["rfc_message_id"]).strip().lower()
            for r in rows
            if r["rfc_message_id"]
        }
        return prov_ids, rfc_ids

    def get_email_llm_consent(
        self,
        connection: Connection | None = None,
    ) -> bool | None:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.get_email_llm_consent(conn)
        row = connection.execute(
            "SELECT pref_value FROM automation_preferences WHERE pref_key = 'email_llm_consent'"
        ).fetchone()
        if row is None:
            return None
        val = str(row["pref_value"]).strip().lower()
        if val == "true":
            return True
        if val == "false":
            return False
        return None

    def set_email_llm_consent(
        self,
        granted: bool,
        *,
        now_utc: datetime,
        connection: Connection | None = None,
    ) -> None:
        if connection is None:
            with write_connection(self.db_path) as conn:
                self.set_email_llm_consent(granted, now_utc=now_utc, connection=conn)
                return
        connection.execute(
            """
            INSERT INTO automation_preferences (pref_key, pref_value, updated_at_utc)
            VALUES ('email_llm_consent', ?, ?)
            ON CONFLICT(pref_key) DO UPDATE SET
                pref_value = excluded.pref_value,
                updated_at_utc = excluded.updated_at_utc
            """,
            ("true" if granted else "false", format_utc_iso(now_utc)),
        )
