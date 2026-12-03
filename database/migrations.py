"""Versioned, transactional SQLite schema migrations."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from models.schedule import Schedule
from models.task import Task
from utils.clock import Clock, SystemClock
from utils.time_parser import format_time_hms

LATEST_SCHEMA_VERSION = 1

_KNOWN_TRIGGERS = (
    "lock_tasks_insert",
    "lock_tasks_update",
    "lock_tasks_delete",
    "lock_tasks_immutable_identity",
    "lock_tasks_structural_update",
    "invalidate_draft_insert",
    "invalidate_draft_update",
    "invalidate_draft_delete",
    "lock_schedules_insert",
    "lock_schedules_update",
    "lock_schedules_delete",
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
                elif not has_tasks and not has_schedules:
                    _apply_v1_fresh(connection, now_iso)
                else:
                    raise ValueError(
                        "Migration aborted: partial legacy schema detected. Restore from backup."
                    )
            connection.commit()
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise

    integrity_row = connection.execute("PRAGMA integrity_check").fetchone()
    if integrity_row is None or integrity_row[0] != "ok":
        raise ValueError("Database integrity_check failed after migration.")

    return LATEST_SCHEMA_VERSION
