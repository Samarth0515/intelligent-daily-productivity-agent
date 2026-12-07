"""Versioned, transactional SQLite schema migrations."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from models.schedule import Schedule
from models.task import Task
from utils.clock import Clock, SystemClock
from utils.time_parser import format_time_hms

LATEST_SCHEMA_VERSION = 4

_KNOWN_TRIGGERS = (
    "lock_tasks_insert",
    "lock_tasks_update",
    "lock_tasks_delete",
    "lock_tasks_immutable_identity",
    "lock_tasks_structural_update",
    "lock_tasks_frozen_update",
    "invalidate_draft_insert",
    "invalidate_draft_update",
    "invalidate_draft_delete",
    "lock_schedules_insert",
    "lock_schedules_update",
    "lock_schedules_delete",
    "lock_automation_days_update",
    "lock_automation_days_delete",
    "lock_automation_tasks_update",
    "lock_automation_tasks_delete",
    "lock_feedback_events_update",
    "lock_feedback_events_delete",
    "lock_feedback_events_frozen_insert",
    "lock_task_feedback_cursors_frozen_insert",
    "lock_task_feedback_cursors_frozen_update",
    "lock_report_versions_update",
    "lock_report_versions_delete",
    "lock_daily_reports_finalized_update",
    "lock_daily_reports_delete",
    "lock_report_versions_finalized_insert",
)


def _table_exists(connection: sqlite3.Connection, table_name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _table_columns(connection: sqlite3.Connection, table_name: str) -> set[str]:
    rows = connection.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {row["name"] for row in rows}


def _validate_legacy_data(connection: sqlite3.Connection) -> list[Schedule]:
    """Validate existing v0 tasks and schedules before altering any schema."""
    task_rows = connection.execute("SELECT * FROM tasks").fetchall()
    for row in task_rows:
        row_dict = dict(row)
        row_dict.setdefault("preferred_start_time", None)
        try:
            Task.model_validate(row_dict)
        except Exception as exc:
            raise ValueError(
                f"Migration aborted: invalid legacy task row id={row_dict.get('id')!r}. "
                "Create a backup and repair or restore the database before migrating."
            ) from exc

    parsed_schedules: list[Schedule] = []
    schedule_rows = connection.execute("SELECT * FROM schedules").fetchall()
    for row in schedule_rows:
        row_dict = dict(row)
        try:
            parsed = Schedule.model_validate_json(row_dict["schedule_json"])
        except Exception as exc:
            raise ValueError(
                f"Migration aborted: corrupt schedule JSON for schedule id={row_dict.get('id')!r}. "
                "Restore from backup before retrying migration."
            ) from exc

        if (
            parsed.id != row_dict["id"]
            or parsed.schedule_date.isoformat() != row_dict["schedule_date"]
            or parsed.status.value != row_dict["status"]
        ):
            raise ValueError(
                f"Migration aborted: relational/JSON mismatch on schedule id={row_dict.get('id')!r}. "
                "Restore from backup before retrying migration."
            )
        parsed_schedules.append(parsed)

    return parsed_schedules


def _create_v1_triggers(connection: sqlite3.Connection) -> None:
    for trig in _KNOWN_TRIGGERS:
        connection.execute(f"DROP TRIGGER IF EXISTS {trig}")

    # Task locking on confirmed/ended dates (allows future status/feedback-only updates).
    connection.execute("""
        CREATE TRIGGER lock_tasks_insert
        BEFORE INSERT ON tasks
        WHEN EXISTS (
            SELECT 1 FROM schedules
            WHERE schedule_date = NEW.task_date
            AND status IN ('confirmed', 'ended')
        )
        BEGIN
            SELECT RAISE(ABORT, 'Schedule is locked for this day.');
        END
    """)

    connection.execute("""
        CREATE TRIGGER lock_tasks_delete
        BEFORE DELETE ON tasks
        WHEN EXISTS (
            SELECT 1 FROM schedules
            WHERE schedule_date = OLD.task_date
            AND status IN ('confirmed', 'ended')
        )
        BEGIN
            SELECT RAISE(ABORT, 'Schedule is locked for this day.');
        END
    """)

    connection.execute("""
        CREATE TRIGGER lock_tasks_immutable_identity
        BEFORE UPDATE ON tasks
        WHEN (
            NEW.id != OLD.id
            OR NEW.task_date != OLD.task_date
            OR NEW.created_at != OLD.created_at
        )
        BEGIN
            SELECT RAISE(ABORT, 'Task id, task_date, and created_at are immutable.');
        END
    """)

    connection.execute("""
        CREATE TRIGGER lock_tasks_structural_update
        BEFORE UPDATE ON tasks
        WHEN (
            NEW.name != OLD.name
            OR NEW.duration_minutes != OLD.duration_minutes
            OR COALESCE(NEW.preferred_start_time, '') != COALESCE(OLD.preferred_start_time, '')
        )
        AND EXISTS (
            SELECT 1 FROM schedules
            WHERE schedule_date = OLD.task_date
            AND status IN ('confirmed', 'ended')
        )
        BEGIN
            SELECT RAISE(ABORT, 'Schedule is locked for this day.');
        END
    """)

    # Draft invalidation only on structural task changes (no-op and status/feedback updates preserve drafts).
    connection.execute("""
        CREATE TRIGGER invalidate_draft_insert
        AFTER INSERT ON tasks
        BEGIN
            DELETE FROM schedules
            WHERE schedule_date = NEW.task_date
            AND status = 'draft';
        END
    """)

    connection.execute("""
        CREATE TRIGGER invalidate_draft_delete
        AFTER DELETE ON tasks
        BEGIN
            DELETE FROM schedules
            WHERE schedule_date = OLD.task_date
            AND status = 'draft';
        END
    """)

    connection.execute("""
        CREATE TRIGGER invalidate_draft_update
        AFTER UPDATE ON tasks
        WHEN (
            NEW.name != OLD.name
            OR NEW.duration_minutes != OLD.duration_minutes
            OR COALESCE(NEW.preferred_start_time, '') != COALESCE(OLD.preferred_start_time, '')
        )
        BEGIN
            DELETE FROM schedules
            WHERE schedule_date = OLD.task_date
            AND status = 'draft';
        END
    """)

    # Schedule table locking: draft-only replacement/delete, legal confirmed -> ended transition.
    connection.execute("""
        CREATE TRIGGER lock_schedules_insert
        BEFORE INSERT ON schedules
        WHEN NEW.status != 'draft'
        BEGIN
            SELECT RAISE(ABORT, 'New schedules must be inserted with draft status.');
        END
    """)

    connection.execute("""
        CREATE TRIGGER lock_schedules_delete
        BEFORE DELETE ON schedules
        WHEN OLD.status IN ('confirmed', 'ended')
        BEGIN
            SELECT RAISE(ABORT, 'Locked schedule cannot be deleted.');
        END
    """)

    connection.execute("""
        CREATE TRIGGER lock_schedules_update
        BEFORE UPDATE ON schedules
        WHEN (
            OLD.status = 'ended'
            OR (OLD.status = 'confirmed' AND NEW.status != 'ended')
            OR (
                OLD.status = 'confirmed'
                AND NEW.status = 'ended'
                AND (
                    NEW.id != OLD.id
                    OR NEW.schedule_date != OLD.schedule_date
                    OR NEW.legacy_unverified != OLD.legacy_unverified
                )
            )
            OR (NEW.status = 'confirmed' AND NEW.legacy_unverified != 0)
        )
        BEGIN
            SELECT RAISE(ABORT, 'Locked or unverified schedule transition is forbidden.');
        END
    """)


def _apply_v1_fresh(connection: sqlite3.Connection, now_iso: str) -> None:
    connection.execute("""
        CREATE TABLE IF NOT EXISTS tasks (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL CHECK(length(trim(name)) > 0),
            duration_minutes INTEGER NOT NULL CHECK(duration_minutes > 0 AND duration_minutes <= 1440),
            task_date TEXT NOT NULL,
            preferred_start_time TEXT,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK(status IN (
                    'pending',
                    'in_progress',
                    'awaiting_feedback',
                    'completed',
                    'partially_completed',
                    'incomplete'
                )),
            feedback TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)

    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_tasks_date
        ON tasks(task_date)
    """)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS schedules (
            id TEXT PRIMARY KEY,
            schedule_date TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL CHECK(status IN ('draft', 'confirmed', 'ended')),
            schedule_json TEXT NOT NULL,
            legacy_unverified INTEGER NOT NULL DEFAULT 0 CHECK(legacy_unverified IN (0, 1))
        )
    """)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS planning_days (
            schedule_date TEXT PRIMARY KEY,
            start_time TEXT,
            end_time TEXT,
            updated_at TEXT NOT NULL,
            CHECK (
                (start_time IS NULL AND end_time IS NULL)
                OR (start_time IS NOT NULL AND end_time IS NOT NULL AND start_time < end_time)
            )
        )
    """)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS operation_receipts (
            operation_id TEXT PRIMARY KEY,
            operation_type TEXT NOT NULL,
            request_hash TEXT NOT NULL,
            schedule_date TEXT,
            status TEXT NOT NULL,
            result_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)

    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_receipts_date
        ON operation_receipts(schedule_date, created_at)
    """)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL,
            notes TEXT NOT NULL
        )
    """)

    _create_v1_triggers(connection)

    connection.execute(
        """
        INSERT OR IGNORE INTO schema_migrations (version, applied_at, notes)
        VALUES (?, ?, ?)
        """,
        (1, now_iso, "Phase 3 schema v1 initialized"),
    )
    connection.execute("PRAGMA user_version = 1")


def _migrate_v0_to_v1(connection: sqlite3.Connection, now_iso: str) -> None:
    parsed_schedules = _validate_legacy_data(connection)

    task_cols = _table_columns(connection, "tasks")
    if "preferred_start_time" not in task_cols:
        connection.execute("ALTER TABLE tasks ADD COLUMN preferred_start_time TEXT")

    schedule_cols = _table_columns(connection, "schedules")
    if "legacy_unverified" not in schedule_cols:
        connection.execute(
            "ALTER TABLE schedules ADD COLUMN legacy_unverified INTEGER NOT NULL DEFAULT 0"
        )

    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_tasks_date
        ON tasks(task_date)
    """)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS planning_days (
            schedule_date TEXT PRIMARY KEY,
            start_time TEXT,
            end_time TEXT,
            updated_at TEXT NOT NULL,
            CHECK (
                (start_time IS NULL AND end_time IS NULL)
                OR (start_time IS NOT NULL AND end_time IS NOT NULL AND start_time < end_time)
            )
        )
    """)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS operation_receipts (
            operation_id TEXT PRIMARY KEY,
            operation_type TEXT NOT NULL,
            request_hash TEXT NOT NULL,
            schedule_date TEXT,
            status TEXT NOT NULL,
            result_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)

    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_receipts_date
        ON operation_receipts(schedule_date, created_at)
    """)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL,
            notes TEXT NOT NULL
        )
    """)

    # Backfill planning_days window from existing schedules without altering schedule_json.
    for sched in parsed_schedules:
        connection.execute(
            """
            INSERT OR IGNORE INTO planning_days (
                schedule_date, start_time, end_time, updated_at
            )
            VALUES (?, ?, ?, ?)
            """,
            (
                sched.schedule_date.isoformat(),
                format_time_hms(sched.start_time),
                format_time_hms(sched.end_time),
                now_iso,
            ),
        )

    # Flag existing draft schedules as legacy_unverified; never fabricate preferences or mutate confirmed JSON.
    connection.execute(
        """
        UPDATE schedules
        SET legacy_unverified = 1
        WHERE status = 'draft'
        """
    )

    _create_v1_triggers(connection)

    connection.execute(
        """
        INSERT OR IGNORE INTO schema_migrations (version, applied_at, notes)
        VALUES (?, ?, ?)
        """,
        (1, now_iso, "Migrated v0 schema to Phase 3 v1"),
    )
    connection.execute("PRAGMA user_version = 1")


def _create_v2_triggers(connection: sqlite3.Connection) -> None:
    """Install complete v2 trigger set (v1 structural locks + v2 freeze/ended/snapshot guards)."""
    _create_v1_triggers(connection)

    # Tighten confirmed -> ended schedule transition: only status may change in JSON.
    connection.execute("DROP TRIGGER IF EXISTS lock_schedules_update")
    connection.execute("""
        CREATE TRIGGER lock_schedules_update
        BEFORE UPDATE ON schedules
        WHEN (
            OLD.status = 'ended'
            OR (OLD.status = 'confirmed' AND NEW.status != 'ended')
            OR (
                OLD.status = 'confirmed'
                AND NEW.status = 'ended'
                AND (
                    NEW.id != OLD.id
                    OR NEW.schedule_date != OLD.schedule_date
                    OR NEW.legacy_unverified != OLD.legacy_unverified
                    OR json(NEW.schedule_json) != json(json_set(OLD.schedule_json, '$.status', 'ended'))
                )
            )
            OR (NEW.status = 'confirmed' AND NEW.legacy_unverified != 0)
        )
        BEGIN
            SELECT RAISE(ABORT, 'Locked or unverified schedule transition is forbidden.');
        END
    """)

    # Block task status/feedback updates once the automation day is frozen.
    connection.execute("""
        CREATE TRIGGER lock_tasks_frozen_update
        BEFORE UPDATE ON tasks
        WHEN (
            NEW.status != OLD.status
            OR COALESCE(NEW.feedback, '') != COALESCE(OLD.feedback, '')
            OR (NEW.feedback IS NULL) != (OLD.feedback IS NULL)
            OR NEW.updated_at != OLD.updated_at
        )
        AND EXISTS (
            SELECT 1 FROM automation_days
            WHERE local_date = OLD.task_date
            AND frozen_at IS NOT NULL
        )
        BEGIN
            SELECT RAISE(ABORT, 'Automation day is frozen; task status and feedback cannot be modified.');
        END
    """)

    # Protect automation_days immutable fields and freeze markers.
    connection.execute("""
        CREATE TRIGGER lock_automation_days_delete
        BEFORE DELETE ON automation_days
        BEGIN
            SELECT RAISE(ABORT, 'Automation day snapshots cannot be deleted.');
        END
    """)

    connection.execute("""
        CREATE TRIGGER lock_automation_days_update
        BEFORE UPDATE ON automation_days
        WHEN (
            NEW.schedule_id != OLD.schedule_id
            OR NEW.local_date != OLD.local_date
            OR NEW.timezone != OLD.timezone
            OR NEW.activated_at != OLD.activated_at
            OR NEW.cutoff_utc != OLD.cutoff_utc
            OR NEW.last_task_end_utc != OLD.last_task_end_utc
            OR NEW.transport_mode != OLD.transport_mode
            OR NEW.sender_account != OLD.sender_account
            OR NEW.recipient_email != OLD.recipient_email
            OR NEW.feature_level != OLD.feature_level
            OR NEW.correlation_marker != OLD.correlation_marker
            OR (
                OLD.frozen_at IS NOT NULL
                AND (NEW.frozen_at IS NULL OR NEW.frozen_at != OLD.frozen_at)
            )
            OR (OLD.enrollment_status = 'frozen' AND NEW.enrollment_status != 'frozen')
        )
        BEGIN
            SELECT RAISE(ABORT, 'Automation day immutable fields and freeze markers cannot be altered.');
        END
    """)

    # Protect automation_tasks frozen snapshots.
    connection.execute("""
        CREATE TRIGGER lock_automation_tasks_update
        BEFORE UPDATE ON automation_tasks
        BEGIN
            SELECT RAISE(ABORT, 'Frozen automation task snapshots are immutable.');
        END
    """)

    connection.execute("""
        CREATE TRIGGER lock_automation_tasks_delete
        BEFORE DELETE ON automation_tasks
        BEGIN
            SELECT RAISE(ABORT, 'Frozen automation task snapshots cannot be deleted.');
        END
    """)


def _validate_v1_before_v2(connection: sqlite3.Connection) -> None:
    """Ensure required v1 tables and rows are valid before upgrading to v2."""
    for required in ("tasks", "schedules", "planning_days", "operation_receipts", "schema_migrations"):
        if not _table_exists(connection, required):
            raise ValueError(
                f"Migration aborted: missing expected v1 table {required!r}. Restore from backup."
            )
    _validate_legacy_data(connection)


def _migrate_v1_to_v2(connection: sqlite3.Connection, now_iso: str) -> None:
    _validate_v1_before_v2(connection)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS automation_days (
            schedule_id TEXT PRIMARY KEY REFERENCES schedules(id) ON DELETE RESTRICT,
            local_date TEXT NOT NULL UNIQUE,
            timezone TEXT NOT NULL CHECK(length(trim(timezone)) > 0),
            activated_at TEXT NOT NULL,
            cutoff_utc TEXT NOT NULL,
            last_task_end_utc TEXT NOT NULL,
            transport_mode TEXT NOT NULL CHECK(transport_mode IN ('fake', 'gmail')),
            sender_account TEXT NOT NULL CHECK(length(trim(sender_account)) > 0),
            recipient_email TEXT NOT NULL CHECK(length(trim(recipient_email)) > 0),
            feature_level INTEGER NOT NULL DEFAULT 4 CHECK(feature_level IN (4, 5, 6)),
            enrollment_status TEXT NOT NULL DEFAULT 'active'
                CHECK(enrollment_status IN ('active', 'frozen', 'disabled')),
            frozen_at TEXT,
            freeze_reason TEXT,
            correlation_marker TEXT NOT NULL CHECK(length(trim(correlation_marker)) > 0)
        )
    """)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS automation_tasks (
            id TEXT PRIMARY KEY,
            schedule_id TEXT NOT NULL REFERENCES automation_days(schedule_id) ON DELETE RESTRICT,
            task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE RESTRICT,
            task_order INTEGER NOT NULL CHECK(task_order >= 0),
            task_name TEXT NOT NULL CHECK(length(trim(task_name)) > 0),
            duration_minutes INTEGER NOT NULL CHECK(duration_minutes > 0 AND duration_minutes <= 1440),
            start_time_local TEXT NOT NULL,
            end_time_local TEXT NOT NULL,
            start_time_utc TEXT NOT NULL,
            end_time_utc TEXT NOT NULL,
            is_preferred INTEGER NOT NULL CHECK(is_preferred IN (0, 1)),
            UNIQUE(schedule_id, task_id),
            UNIQUE(schedule_id, task_order)
        )
    """)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS automation_events (
            id TEXT PRIMARY KEY,
            event_key TEXT NOT NULL UNIQUE,
            schedule_id TEXT NOT NULL REFERENCES automation_days(schedule_id) ON DELETE RESTRICT,
            local_date TEXT NOT NULL,
            task_id TEXT REFERENCES tasks(id) ON DELETE RESTRICT,
            event_kind TEXT NOT NULL CHECK(
                event_kind IN (
                    'TASK_END',
                    'TASK_START',
                    'REMINDER',
                    'FINAL_FEEDBACK_REQUEST',
                    'DAY_CUTOFF'
                )
            ),
            due_at_utc TEXT NOT NULL,
            priority INTEGER NOT NULL CHECK(priority >= 0),
            state TEXT NOT NULL DEFAULT 'pending'
                CHECK(state IN ('pending', 'leased', 'done', 'skipped', 'failed')),
            attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
            next_attempt_utc TEXT,
            lease_owner TEXT,
            lease_token TEXT,
            lease_expires_utc TEXT,
            processed_at_utc TEXT,
            error_code TEXT,
            error_detail TEXT
        )
    """)

    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_automation_events_due
        ON automation_events(state, due_at_utc, priority, event_key)
    """)
    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_automation_events_sched
        ON automation_events(schedule_id, state)
    """)
    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_automation_events_lease
        ON automation_events(state, lease_expires_utc)
    """)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS mail_outbox (
            id TEXT PRIMARY KEY,
            message_key TEXT NOT NULL UNIQUE,
            schedule_id TEXT NOT NULL REFERENCES automation_days(schedule_id) ON DELETE RESTRICT,
            local_date TEXT NOT NULL,
            event_id TEXT REFERENCES automation_events(id) ON DELETE RESTRICT,
            mail_kind TEXT NOT NULL CHECK(mail_kind IN ('REMINDER', 'FINAL_FEEDBACK_REQUEST')),
            transport_mode TEXT NOT NULL CHECK(transport_mode IN ('fake', 'gmail')),
            sender_account TEXT NOT NULL CHECK(length(trim(sender_account)) > 0),
            recipient_email TEXT NOT NULL CHECK(length(trim(recipient_email)) > 0),
            subject TEXT NOT NULL CHECK(length(trim(subject)) > 0),
            body_text TEXT NOT NULL CHECK(length(trim(body_text)) > 0),
            rfc_message_id TEXT NOT NULL UNIQUE,
            correlation_marker TEXT NOT NULL,
            task_id TEXT,
            not_after_utc TEXT,
            created_at_utc TEXT NOT NULL,
            due_at_utc TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'queued'
                CHECK(state IN ('queued', 'sending', 'sent', 'retry', 'unknown', 'dead', 'skipped')),
            attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
            next_attempt_utc TEXT,
            lease_owner TEXT,
            lease_token TEXT,
            lease_expires_utc TEXT,
            provider_message_id TEXT,
            provider_thread_id TEXT,
            sent_at_utc TEXT,
            last_error_code TEXT,
            last_error_detail TEXT,
            updated_at_utc TEXT NOT NULL
        )
    """)

    connection.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_outbox_provider_msg_id
        ON mail_outbox(provider_message_id)
        WHERE provider_message_id IS NOT NULL
    """)
    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_mail_outbox_due
        ON mail_outbox(state, due_at_utc, next_attempt_utc, created_at_utc)
    """)
    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_mail_outbox_sched
        ON mail_outbox(schedule_id, state)
    """)
    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_mail_outbox_lease
        ON mail_outbox(state, lease_expires_utc)
    """)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS worker_lease (
            id INTEGER PRIMARY KEY CHECK(id = 1),
            owner_id TEXT,
            fencing_token INTEGER NOT NULL DEFAULT 0 CHECK(fencing_token >= 0),
            acquired_at_utc TEXT,
            expires_at_utc TEXT,
            last_heartbeat_utc TEXT,
            released_at_utc TEXT
        )
    """)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS worker_health (
            id INTEGER PRIMARY KEY CHECK(id = 1),
            worker_status TEXT NOT NULL DEFAULT 'idle'
                CHECK(worker_status IN ('idle', 'running', 'auth_required', 'stopped', 'error')),
            owner_id TEXT,
            fencing_token INTEGER NOT NULL DEFAULT 0 CHECK(fencing_token >= 0),
            transport_mode TEXT,
            database_path_hint TEXT,
            timezone_name TEXT,
            last_tick_started_utc TEXT,
            last_tick_finished_utc TEXT,
            last_success_utc TEXT,
            last_error_code TEXT,
            last_error_detail TEXT,
            ticks_total INTEGER NOT NULL DEFAULT 0 CHECK(ticks_total >= 0),
            events_processed_total INTEGER NOT NULL DEFAULT 0 CHECK(events_processed_total >= 0),
            emails_sent_total INTEGER NOT NULL DEFAULT 0 CHECK(emails_sent_total >= 0),
            emails_skipped_total INTEGER NOT NULL DEFAULT 0 CHECK(emails_skipped_total >= 0),
            emails_failed_total INTEGER NOT NULL DEFAULT 0 CHECK(emails_failed_total >= 0),
            updated_at_utc TEXT
        )
    """)

    _create_v2_triggers(connection)

    connection.execute(
        """
        INSERT OR IGNORE INTO schema_migrations (version, applied_at, notes)
        VALUES (?, ?, ?)
        """,
        (2, now_iso, "Phase 4 schema v2: automation, outbox, worker lease and freeze guards"),
    )
    connection.execute("PRAGMA user_version = 2")


def _create_v3_triggers(connection: sqlite3.Connection) -> None:
    """Install complete v3 triggers (v2 locks + immutable feedback audit & freeze guards)."""
    _create_v2_triggers(connection)

    connection.execute("""
        CREATE TRIGGER lock_feedback_events_update
        BEFORE UPDATE ON feedback_events
        BEGIN
            SELECT RAISE(ABORT, 'Feedback audit events are immutable.');
        END
    """)

    connection.execute("""
        CREATE TRIGGER lock_feedback_events_delete
        BEFORE DELETE ON feedback_events
        BEGIN
            SELECT RAISE(ABORT, 'Feedback audit events cannot be deleted.');
        END
    """)

    connection.execute("""
        CREATE TRIGGER lock_feedback_events_frozen_insert
        BEFORE INSERT ON feedback_events
        WHEN EXISTS (
            SELECT 1 FROM automation_days
            WHERE schedule_id = NEW.schedule_id
            AND frozen_at IS NOT NULL
        )
        BEGIN
            SELECT RAISE(ABORT, 'Automation day is frozen; feedback audit events cannot be added.');
        END
    """)

    connection.execute("""
        CREATE TRIGGER lock_task_feedback_cursors_frozen_insert
        BEFORE INSERT ON task_feedback_cursors
        WHEN EXISTS (
            SELECT 1 FROM automation_days
            WHERE schedule_id = NEW.schedule_id
            AND frozen_at IS NOT NULL
        )
        BEGIN
            SELECT RAISE(ABORT, 'Automation day is frozen; feedback cursors cannot be modified.');
        END
    """)

    connection.execute("""
        CREATE TRIGGER lock_task_feedback_cursors_frozen_update
        BEFORE UPDATE ON task_feedback_cursors
        WHEN EXISTS (
            SELECT 1 FROM automation_days
            WHERE schedule_id = NEW.schedule_id
            AND frozen_at IS NOT NULL
        )
        BEGIN
            SELECT RAISE(ABORT, 'Automation day is frozen; feedback cursors cannot be modified.');
        END
    """)


def _validate_v2_before_v3(connection: sqlite3.Connection) -> None:
    for required in (
        "tasks",
        "schedules",
        "automation_days",
        "automation_tasks",
        "automation_events",
        "mail_outbox",
        "worker_lease",
        "worker_health",
    ):
        if not _table_exists(connection, required):
            raise ValueError(
                f"Migration aborted: missing expected v2 table {required!r}. Restore from backup."
            )
    _validate_legacy_data(connection)


def _migrate_v2_to_v3(connection: sqlite3.Connection, now_iso: str) -> None:
    _validate_v2_before_v3(connection)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS inbound_messages (
            id TEXT PRIMARY KEY,
            mailbox_account TEXT NOT NULL CHECK(length(trim(mailbox_account)) > 0),
            provider_message_id TEXT NOT NULL CHECK(length(trim(provider_message_id)) > 0),
            provider_thread_id TEXT NOT NULL CHECK(length(trim(provider_thread_id)) > 0),
            schedule_id TEXT REFERENCES automation_days(schedule_id) ON DELETE RESTRICT,
            local_date TEXT,
            rfc_message_id TEXT,
            in_reply_to TEXT,
            references_header TEXT,
            sender_email TEXT NOT NULL CHECK(length(trim(sender_email)) > 0),
            recipient_email TEXT,
            provider_internal_date_utc TEXT NOT NULL,
            discovered_at_utc TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            reply_excerpt TEXT,
            state TEXT NOT NULL DEFAULT 'received'
                CHECK(state IN (
                    'received',
                    'processing',
                    'applied',
                    'noop',
                    'rejected',
                    'ambiguous',
                    'retry',
                    'late',
                    'dead'
                )),
            attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
            next_attempt_utc TEXT,
            lease_owner TEXT,
            lease_token TEXT,
            lease_expires_utc TEXT,
            processed_at_utc TEXT,
            reason_code TEXT,
            reason_detail TEXT,
            UNIQUE(mailbox_account, provider_message_id)
        )
    """)

    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_inbound_state_due
        ON inbound_messages(state, next_attempt_utc, provider_internal_date_utc, provider_message_id)
    """)
    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_inbound_sched
        ON inbound_messages(schedule_id, state)
    """)
    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_inbound_lease
        ON inbound_messages(state, lease_expires_utc)
    """)
    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_inbound_content_hash
        ON inbound_messages(schedule_id, content_hash)
    """)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS feedback_events (
            id TEXT PRIMARY KEY,
            inbound_id TEXT NOT NULL REFERENCES inbound_messages(id) ON DELETE RESTRICT,
            schedule_id TEXT NOT NULL REFERENCES automation_days(schedule_id) ON DELETE RESTRICT,
            task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE RESTRICT,
            local_date TEXT NOT NULL,
            outcome TEXT NOT NULL CHECK(outcome IN ('completed', 'partially_completed', 'incomplete')),
            feedback_note TEXT,
            evidence_quote TEXT,
            source_internal_date_utc TEXT NOT NULL,
            source_provider_message_id TEXT NOT NULL,
            received_at_utc TEXT NOT NULL,
            applied_at_utc TEXT NOT NULL,
            event_disposition TEXT NOT NULL CHECK(event_disposition IN ('applied', 'noop', 'stale_ignored')),
            before_status TEXT NOT NULL,
            before_feedback TEXT,
            after_status TEXT NOT NULL,
            after_feedback TEXT,
            UNIQUE(inbound_id, task_id)
        )
    """)

    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_feedback_events_sched
        ON feedback_events(schedule_id, applied_at_utc)
    """)
    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_feedback_events_task
        ON feedback_events(task_id, source_internal_date_utc, source_provider_message_id)
    """)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS task_feedback_cursors (
            task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE RESTRICT,
            schedule_id TEXT NOT NULL REFERENCES automation_days(schedule_id) ON DELETE RESTRICT,
            last_inbound_id TEXT NOT NULL REFERENCES inbound_messages(id) ON DELETE RESTRICT,
            last_internal_date_utc TEXT NOT NULL,
            last_provider_message_id TEXT NOT NULL,
            last_outcome TEXT NOT NULL CHECK(last_outcome IN ('completed', 'partially_completed', 'incomplete')),
            last_normalized_note TEXT NOT NULL DEFAULT '',
            updated_at_utc TEXT NOT NULL
        )
    """)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS automation_preferences (
            pref_key TEXT PRIMARY KEY,
            pref_value TEXT NOT NULL,
            updated_at_utc TEXT NOT NULL
        )
    """)

    _create_v3_triggers(connection)

    connection.execute(
        """
        INSERT OR IGNORE INTO schema_migrations (version, applied_at, notes)
        VALUES (?, ?, ?)
        """,
        (3, now_iso, "Phase 5 schema v3: inbound messages, immutable feedback audit, cursors and consent"),
    )
    connection.execute("PRAGMA user_version = 3")


def _create_v4_triggers(connection: sqlite3.Connection) -> None:
    """Enforce immutable report_versions and finalized daily_reports rows."""
    for name in (
        "lock_report_versions_update",
        "lock_report_versions_delete",
        "lock_daily_reports_finalized_update",
        "lock_daily_reports_delete",
        "lock_report_versions_finalized_insert",
    ):
        connection.execute(f"DROP TRIGGER IF EXISTS {name}")

    connection.execute("""
        CREATE TRIGGER lock_report_versions_update
        BEFORE UPDATE ON report_versions
        BEGIN
            SELECT RAISE(ABORT, 'report_versions rows are immutable once written.');
        END
    """)

    connection.execute("""
        CREATE TRIGGER lock_report_versions_delete
        BEFORE DELETE ON report_versions
        BEGIN
            SELECT RAISE(ABORT, 'report_versions rows cannot be deleted.');
        END
    """)

    connection.execute("""
        CREATE TRIGGER lock_daily_reports_delete
        BEFORE DELETE ON daily_reports
        BEGIN
            SELECT RAISE(ABORT, 'daily_reports rows cannot be deleted.');
        END
    """)

    connection.execute("""
        CREATE TRIGGER lock_daily_reports_finalized_update
        BEFORE UPDATE ON daily_reports
        WHEN OLD.state = 'finalized' OR OLD.finalized_at_utc IS NOT NULL
        BEGIN
            SELECT RAISE(ABORT, 'Finalized daily_reports rows are immutable and cannot be altered.');
        END
    """)

    connection.execute("""
        CREATE TRIGGER lock_report_versions_finalized_insert
        BEFORE INSERT ON report_versions
        WHEN EXISTS (
            SELECT 1 FROM daily_reports
            WHERE schedule_id = NEW.schedule_id
            AND (state = 'finalized' OR finalized_at_utc IS NOT NULL)
        )
        BEGIN
            SELECT RAISE(ABORT, 'Daily report is finalized; no new report_versions may be appended.');
        END
    """)


def _validate_v3_before_v4(connection: sqlite3.Connection) -> None:
    for required in (
        "tasks",
        "schedules",
        "automation_days",
        "automation_tasks",
        "automation_events",
        "mail_outbox",
        "worker_lease",
        "worker_health",
        "inbound_messages",
        "feedback_events",
        "task_feedback_cursors",
        "automation_preferences",
    ):
        if not _table_exists(connection, required):
            raise ValueError(
                f"Migration aborted: missing expected v3 table {required!r}. Restore from backup."
            )
    _validate_legacy_data(connection)


def _migrate_v3_to_v4(connection: sqlite3.Connection, now_iso: str) -> None:
    _validate_v3_before_v4(connection)

    if "report_version" not in _table_columns(connection, "mail_outbox"):
        connection.execute("""
            CREATE TABLE mail_outbox_v4 (
                id TEXT PRIMARY KEY,
                message_key TEXT NOT NULL UNIQUE,
                schedule_id TEXT NOT NULL REFERENCES automation_days(schedule_id) ON DELETE RESTRICT,
                local_date TEXT NOT NULL,
                event_id TEXT REFERENCES automation_events(id) ON DELETE RESTRICT,
                mail_kind TEXT NOT NULL CHECK(mail_kind IN ('REMINDER', 'FINAL_FEEDBACK_REQUEST', 'DAILY_REPORT')),
                transport_mode TEXT NOT NULL CHECK(transport_mode IN ('fake', 'gmail')),
                sender_account TEXT NOT NULL CHECK(length(trim(sender_account)) > 0),
                recipient_email TEXT NOT NULL CHECK(length(trim(recipient_email)) > 0),
                subject TEXT NOT NULL CHECK(length(trim(subject)) > 0),
                body_text TEXT NOT NULL CHECK(length(trim(body_text)) > 0),
                rfc_message_id TEXT NOT NULL UNIQUE,
                correlation_marker TEXT NOT NULL,
                task_id TEXT,
                report_version INTEGER CHECK(report_version IS NULL OR report_version >= 1),
                not_after_utc TEXT,
                created_at_utc TEXT NOT NULL,
                due_at_utc TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'queued'
                    CHECK(state IN ('queued', 'sending', 'sent', 'retry', 'unknown', 'dead', 'skipped')),
                attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
                next_attempt_utc TEXT,
                lease_owner TEXT,
                lease_token TEXT,
                lease_expires_utc TEXT,
                provider_message_id TEXT,
                provider_thread_id TEXT,
                sent_at_utc TEXT,
                last_error_code TEXT,
                last_error_detail TEXT,
                updated_at_utc TEXT NOT NULL
            )
        """)
        connection.execute("""
            INSERT INTO mail_outbox_v4 (
                id, message_key, schedule_id, local_date, event_id, mail_kind,
                transport_mode, sender_account, recipient_email, subject, body_text,
                rfc_message_id, correlation_marker, task_id, report_version, not_after_utc,
                created_at_utc, due_at_utc, state, attempts, next_attempt_utc,
                lease_owner, lease_token, lease_expires_utc, provider_message_id,
                provider_thread_id, sent_at_utc, last_error_code, last_error_detail,
                updated_at_utc
            )
            SELECT
                id, message_key, schedule_id, local_date, event_id, mail_kind,
                transport_mode, sender_account, recipient_email, subject, body_text,
                rfc_message_id, correlation_marker, task_id, NULL, not_after_utc,
                created_at_utc, due_at_utc, state, attempts, next_attempt_utc,
                lease_owner, lease_token, lease_expires_utc, provider_message_id,
                provider_thread_id, sent_at_utc, last_error_code, last_error_detail,
                updated_at_utc
            FROM mail_outbox
        """)
        connection.execute("DROP TABLE mail_outbox")
        connection.execute("ALTER TABLE mail_outbox_v4 RENAME TO mail_outbox")

    connection.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_outbox_provider_msg_id
        ON mail_outbox(provider_message_id)
        WHERE provider_message_id IS NOT NULL
    """)
    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_mail_outbox_due
        ON mail_outbox(state, due_at_utc, next_attempt_utc, created_at_utc)
    """)
    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_mail_outbox_sched
        ON mail_outbox(schedule_id, state)
    """)
    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_mail_outbox_lease
        ON mail_outbox(state, lease_expires_utc)
    """)
    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_mail_outbox_report_ver
        ON mail_outbox(schedule_id, mail_kind, report_version)
    """)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS daily_reports (
            schedule_id TEXT PRIMARY KEY REFERENCES automation_days(schedule_id) ON DELETE RESTRICT,
            local_date TEXT NOT NULL UNIQUE,
            state TEXT NOT NULL DEFAULT 'generated'
                CHECK(state IN ('not_generated', 'generated', 'finalized')),
            current_version INTEGER NOT NULL DEFAULT 1 CHECK(current_version >= 1),
            latest_meaningful_digest TEXT NOT NULL CHECK(length(trim(latest_meaningful_digest)) >= 16),
            cutoff_utc TEXT NOT NULL,
            finalized_at_utc TEXT,
            created_at_utc TEXT NOT NULL,
            updated_at_utc TEXT NOT NULL
        )
    """)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS report_versions (
            id TEXT PRIMARY KEY,
            schedule_id TEXT NOT NULL REFERENCES daily_reports(schedule_id) ON DELETE RESTRICT,
            local_date TEXT NOT NULL,
            version INTEGER NOT NULL CHECK(version >= 1),
            is_final_version INTEGER NOT NULL DEFAULT 0 CHECK(is_final_version IN (0, 1)),
            generation_reason TEXT NOT NULL CHECK(
                generation_reason IN (
                    'last_task_end_ready',
                    'last_task_feedback_arrived',
                    'feedback_revision',
                    'cutoff_finalization',
                    'recovery_finalization'
                )
            ),
            meaningful_digest TEXT NOT NULL CHECK(length(trim(meaningful_digest)) >= 16),
            metrics_json TEXT NOT NULL,
            narrative_summary TEXT NOT NULL CHECK(length(trim(narrative_summary)) > 0),
            suggestions_json TEXT NOT NULL DEFAULT '[]',
            narrative_source TEXT NOT NULL
                CHECK(narrative_source IN ('deterministic', 'llm_verified', 'llm_fallback_deterministic')),
            trigger_inbound_id TEXT,
            feedback_event_ids_json TEXT NOT NULL DEFAULT '[]',
            created_at_utc TEXT NOT NULL,
            UNIQUE(schedule_id, version),
            UNIQUE(schedule_id, meaningful_digest)
        )
    """)
    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_report_versions_sched
        ON report_versions(schedule_id, version)
    """)

    _create_v4_triggers(connection)

    connection.execute(
        """
        INSERT OR IGNORE INTO schema_migrations (version, applied_at, notes)
        VALUES (?, ?, ?)
        """,
        (4, now_iso, "Phase 6 schema v4: daily reports, immutable report versions, ordered report outbox"),
    )
    connection.execute("PRAGMA user_version = 4")


def run_migrations(
    connection: sqlite3.Connection,
    *,
    clock: Clock | None = None,
) -> int:
    """Run idempotent, transactional SQLite migrations up to LATEST_SCHEMA_VERSION."""
    effective_clock = clock or SystemClock()
    now_iso = effective_clock.now_utc().isoformat()

    current_version = connection.execute("PRAGMA user_version").fetchone()[0]
    if current_version > LATEST_SCHEMA_VERSION:
        raise ValueError(
            f"Database schema version {current_version} is newer than supported version {LATEST_SCHEMA_VERSION}."
        )

    if current_version < LATEST_SCHEMA_VERSION:
        connection.execute("BEGIN IMMEDIATE")
        try:
            current_version = connection.execute("PRAGMA user_version").fetchone()[0]
            if current_version == 0:
                has_tasks = _table_exists(connection, "tasks")
                has_schedules = _table_exists(connection, "schedules")
                if has_tasks and has_schedules:
                    _migrate_v0_to_v1(connection, now_iso)
                    current_version = 1
                elif not has_tasks and not has_schedules:
                    _apply_v1_fresh(connection, now_iso)
                    current_version = 1
                else:
                    raise ValueError(
                        "Migration aborted: partial legacy schema detected. Restore from backup."
                    )
            if current_version == 1:
                _migrate_v1_to_v2(connection, now_iso)
                current_version = 2
            if current_version == 2:
                _migrate_v2_to_v3(connection, now_iso)
                current_version = 3
            if current_version == 3:
                _migrate_v3_to_v4(connection, now_iso)
                current_version = 4
            connection.commit()
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise

    integrity_row = connection.execute("PRAGMA integrity_check").fetchone()
    if integrity_row is None or integrity_row[0] != "ok":
        raise ValueError("Database integrity_check failed after migration.")

    return LATEST_SCHEMA_VERSION
