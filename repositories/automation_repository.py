"""Persistence repository for automation days, frozen tasks, events, leases, and health."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from sqlite3 import Connection

from core.errors import DayFrozenError, WorkerLeaseLostError
from database.connection import read_connection, write_connection
from models.automation import (
    AutomationDay,
    AutomationEvent,
    AutomationEventKind,
    AutomationEventState,
    AutomationTaskSnapshot,
    EnrollmentStatus,
    WorkerHealth,
    WorkerLease,
    WorkerStatus,
)
from utils.clock import format_utc_iso, parse_utc_iso


def _row_to_day(row) -> AutomationDay:
    return AutomationDay.model_validate(dict(row))


def _row_to_task_snapshot(row) -> AutomationTaskSnapshot:
    data = dict(row)
    data["is_preferred"] = bool(data["is_preferred"])
    return AutomationTaskSnapshot.model_validate(data)


def _row_to_event(row) -> AutomationEvent:
    return AutomationEvent.model_validate(dict(row))


class AutomationRepository:
    def __init__(self, db_path: Path | str | None = None):
        self.db_path = db_path

    def create_activation(
        self,
        day: AutomationDay,
        tasks: list[AutomationTaskSnapshot],
        events: list[AutomationEvent],
        connection: Connection | None = None,
    ) -> AutomationDay:
        """Persist automation_days, automation_tasks, and idempotent events atomically."""
        if connection is None:
            with write_connection(self.db_path) as conn:
                return self.create_activation(day, tasks, events, conn)

        connection.execute(
            """
            INSERT OR IGNORE INTO automation_days (
                schedule_id,
                local_date,
                timezone,
                activated_at,
                cutoff_utc,
                last_task_end_utc,
                transport_mode,
                sender_account,
                recipient_email,
                feature_level,
                enrollment_status,
                frozen_at,
                freeze_reason,
                correlation_marker
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                day.schedule_id,
                day.local_date.isoformat(),
                day.timezone,
                format_utc_iso(day.activated_at),
                format_utc_iso(day.cutoff_utc),
                format_utc_iso(day.last_task_end_utc),
                day.transport_mode.value,
                day.sender_account,
                day.recipient_email,
                day.feature_level,
                day.enrollment_status.value,
                format_utc_iso(day.frozen_at) if day.frozen_at else None,
                day.freeze_reason,
                day.correlation_marker,
            ),
        )

        for task in tasks:
            connection.execute(
                """
                INSERT OR IGNORE INTO automation_tasks (
                    id,
                    schedule_id,
                    task_id,
                    task_order,
                    task_name,
                    duration_minutes,
                    start_time_local,
                    end_time_local,
                    start_time_utc,
                    end_time_utc,
                    is_preferred
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task.id,
                    task.schedule_id,
                    task.task_id,
                    task.task_order,
                    task.task_name,
                    task.duration_minutes,
                    task.start_time_local.strftime("%H:%M:%S"),
                    task.end_time_local.strftime("%H:%M:%S"),
                    format_utc_iso(task.start_time_utc),
                    format_utc_iso(task.end_time_utc),
                    1 if task.is_preferred else 0,
                ),
            )

        for ev in events:
            connection.execute(
                """
                INSERT OR IGNORE INTO automation_events (
                    id,
                    event_key,
                    schedule_id,
                    local_date,
                    task_id,
                    event_kind,
                    due_at_utc,
                    priority,
                    state,
                    attempts,
                    next_attempt_utc,
                    lease_owner,
                    lease_token,
                    lease_expires_utc,
                    processed_at_utc,
                    error_code,
                    error_detail
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ev.id,
                    ev.event_key,
                    ev.schedule_id,
                    ev.local_date.isoformat(),
                    ev.task_id,
                    ev.event_kind.value,
                    format_utc_iso(ev.due_at_utc),
                    ev.priority,
                    ev.state.value,
                    ev.attempts,
                    format_utc_iso(ev.next_attempt_utc) if ev.next_attempt_utc else None,
                    ev.lease_owner,
                    ev.lease_token,
                    format_utc_iso(ev.lease_expires_utc) if ev.lease_expires_utc else None,
                    format_utc_iso(ev.processed_at_utc) if ev.processed_at_utc else None,
                    ev.error_code,
                    ev.error_detail,
                ),
            )

        saved = self.get_day_by_schedule_id(day.schedule_id, connection)
        assert saved is not None
        return saved

    def get_day_by_date(
        self,
        local_date: date,
        connection: Connection | None = None,
    ) -> AutomationDay | None:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.get_day_by_date(local_date, conn)

        row = connection.execute(
            "SELECT * FROM automation_days WHERE local_date = ?",
            (local_date.isoformat(),),
        ).fetchone()
        return _row_to_day(row) if row is not None else None

    def get_day_by_schedule_id(
        self,
        schedule_id: str,
        connection: Connection | None = None,
    ) -> AutomationDay | None:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.get_day_by_schedule_id(schedule_id, conn)

        row = connection.execute(
            "SELECT * FROM automation_days WHERE schedule_id = ?",
            (schedule_id,),
        ).fetchone()
        return _row_to_day(row) if row is not None else None

    def list_unfrozen_days(
        self,
        connection: Connection | None = None,
    ) -> list[AutomationDay]:
        """List only activated automation days that are not yet frozen."""
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.list_unfrozen_days(conn)

        rows = connection.execute(
            """
            SELECT * FROM automation_days
            WHERE frozen_at IS NULL
            ORDER BY local_date ASC
            """
        ).fetchall()
        return [_row_to_day(r) for r in rows]

    def list_recent_days(
        self,
        limit: int = 14,
        connection: Connection | None = None,
    ) -> list[AutomationDay]:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.list_recent_days(limit, conn)

        rows = connection.execute(
            """
            SELECT * FROM automation_days
            ORDER BY local_date DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [_row_to_day(r) for r in rows]

    def get_tasks_for_schedule(
        self,
        schedule_id: str,
        connection: Connection | None = None,
    ) -> list[AutomationTaskSnapshot]:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.get_tasks_for_schedule(schedule_id, conn)

        rows = connection.execute(
            """
            SELECT * FROM automation_tasks
            WHERE schedule_id = ?
            ORDER BY task_order ASC
            """,
            (schedule_id,),
        ).fetchall()
        return [_row_to_task_snapshot(r) for r in rows]

    def get_events_for_schedule(
        self,
        schedule_id: str,
        connection: Connection | None = None,
    ) -> list[AutomationEvent]:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.get_events_for_schedule(schedule_id, conn)

        rows = connection.execute(
            """
            SELECT * FROM automation_events
            WHERE schedule_id = ?
            ORDER BY due_at_utc ASC, priority ASC, event_key ASC
            """,
            (schedule_id,),
        ).fetchall()
        return [_row_to_event(r) for r in rows]

    def reclaim_expired_event_leases(
        self,
        now_utc: datetime,
        connection: Connection,
    ) -> int:
        now_str = format_utc_iso(now_utc)
        cursor = connection.execute(
            """
            UPDATE automation_events
            SET
                state = 'pending',
                lease_owner = NULL,
                lease_token = NULL,
                lease_expires_utc = NULL
            WHERE state = 'leased' AND lease_expires_utc IS NOT NULL AND lease_expires_utc <= ?
            """,
            (now_str,),
        )
        return cursor.rowcount

    def list_due_pending_events(
        self,
        now_utc: datetime,
        *,
        limit: int = 50,
        connection: Connection | None = None,
    ) -> list[AutomationEvent]:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.list_due_pending_events(now_utc, limit=limit, connection=conn)

        now_str = format_utc_iso(now_utc)
        rows = connection.execute(
            """
            SELECT * FROM automation_events
            WHERE state = 'pending'
              AND due_at_utc <= ?
              AND (next_attempt_utc IS NULL OR next_attempt_utc <= ?)
            ORDER BY due_at_utc ASC, priority ASC, event_key ASC
            LIMIT ?
            """,
            (now_str, now_str, limit),
        ).fetchall()
        return [_row_to_event(r) for r in rows]

    def claim_event(
        self,
        event_id: str,
        *,
        owner_id: str,
        lease_token: str,
        now_utc: datetime,
        lease_seconds: int,
        connection: Connection,
    ) -> AutomationEvent | None:
        now_str = format_utc_iso(now_utc)
        exp_str = format_utc_iso(now_utc + timedelta(seconds=lease_seconds))
        cursor = connection.execute(
            """
            UPDATE automation_events
            SET
                state = 'leased',
                lease_owner = ?,
                lease_token = ?,
                lease_expires_utc = ?,
                attempts = attempts + 1
            WHERE id = ?
              AND state = 'pending'
              AND due_at_utc <= ?
            """,
            (owner_id, lease_token, exp_str, event_id, now_str),
        )
        if cursor.rowcount != 1:
            return None
        row = connection.execute(
            "SELECT * FROM automation_events WHERE id = ?",
            (event_id,),
        ).fetchone()
        return _row_to_event(row) if row is not None else None

    def mark_event_done(
        self,
        event_id: str,
        *,
        lease_token: str,
        now_utc: datetime,
        connection: Connection,
    ) -> None:
        connection.execute(
            """
            UPDATE automation_events
            SET
                state = 'done',
                processed_at_utc = ?,
                lease_owner = NULL,
                lease_token = NULL,
                lease_expires_utc = NULL,
                error_code = NULL,
                error_detail = NULL
            WHERE id = ? AND state = 'leased' AND lease_token = ?
            """,
            (format_utc_iso(now_utc), event_id, lease_token),
        )

    def mark_event_skipped(
        self,
        event_id: str,
        *,
        lease_token: str,
        now_utc: datetime,
        reason_code: str,
        reason_detail: str,
        connection: Connection,
    ) -> None:
        connection.execute(
            """
            UPDATE automation_events
            SET
                state = 'skipped',
                processed_at_utc = ?,
                lease_owner = NULL,
                lease_token = NULL,
                lease_expires_utc = NULL,
                error_code = ?,
                error_detail = ?
            WHERE id = ? AND state = 'leased' AND lease_token = ?
            """,
            (
                format_utc_iso(now_utc),
                reason_code,
                reason_detail[:300],
                event_id,
                lease_token,
            ),
        )

    def mark_event_failed(
        self,
        event_id: str,
        *,
        lease_token: str,
        now_utc: datetime,
        error_code: str,
        error_detail: str,
        connection: Connection,
    ) -> None:
        connection.execute(
            """
            UPDATE automation_events
            SET
                state = 'failed',
                processed_at_utc = ?,
                lease_owner = NULL,
                lease_token = NULL,
                lease_expires_utc = NULL,
                error_code = ?,
                error_detail = ?
            WHERE id = ? AND state = 'leased' AND lease_token = ?
            """,
            (
                format_utc_iso(now_utc),
                error_code,
                error_detail[:300],
                event_id,
                lease_token,
            ),
        )

    def freeze_day(
        self,
        schedule_id: str,
        frozen_at_utc: datetime,
        *,
        reason: str = "day_cutoff",
        connection: Connection,
    ) -> tuple[AutomationDay, bool]:
        """Idempotently freeze an automation day; returns (day, already_frozen)."""
        day = self.get_day_by_schedule_id(schedule_id, connection)
        if day is None:
            raise DayFrozenError(f"Automation day {schedule_id!r} not found.")
        if day.frozen_at is not None:
            return day, True

        cursor = connection.execute(
            """
            UPDATE automation_days
            SET
                enrollment_status = 'frozen',
                frozen_at = ?,
                freeze_reason = ?
            WHERE schedule_id = ? AND frozen_at IS NULL
            """,
            (format_utc_iso(frozen_at_utc), reason[:200], schedule_id),
        )
        if cursor.rowcount != 1:
            updated = self.get_day_by_schedule_id(schedule_id, connection)
            assert updated is not None
            return updated, True
        updated = self.get_day_by_schedule_id(schedule_id, connection)
        assert updated is not None
        return updated, False

    def acquire_or_renew_lease(
        self,
        owner_id: str,
        now_utc: datetime,
        ttl_seconds: int,
        *,
        expected_fencing_token: int | None = None,
        connection: Connection | None = None,
    ) -> WorkerLease:
        """Acquire or renew singleton worker lease with monotonic fencing token."""
        if connection is None:
            with write_connection(self.db_path) as conn:
                return self.acquire_or_renew_lease(
                    owner_id,
                    now_utc,
                    ttl_seconds,
                    expected_fencing_token=expected_fencing_token,
                    connection=conn,
                )

        now_str = format_utc_iso(now_utc)
        exp_str = format_utc_iso(now_utc + timedelta(seconds=ttl_seconds))
        row = connection.execute("SELECT * FROM worker_lease WHERE id = 1").fetchone()

        if row is None:
            token = 1
            connection.execute(
                """
                INSERT INTO worker_lease (
                    id, owner_id, fencing_token, acquired_at_utc, expires_at_utc, last_heartbeat_utc, released_at_utc
                )
                VALUES (1, ?, ?, ?, ?, ?, NULL)
                """,
                (owner_id, token, now_str, exp_str, now_str),
            )
        else:
            cur_owner = row["owner_id"]
            cur_token = int(row["fencing_token"])
            cur_exp = parse_utc_iso(row["expires_at_utc"]) if row["expires_at_utc"] else None
            released = row["released_at_utc"] is not None
            is_expired = cur_exp is None or cur_exp <= now_utc

            if cur_owner == owner_id and not released and not is_expired:
                if (
                    expected_fencing_token is not None
                    and cur_token != expected_fencing_token
                ):
                    raise WorkerLeaseLostError("Worker fencing token mismatch.")
                token = cur_token
                connection.execute(
                    """
                    UPDATE worker_lease
                    SET expires_at_utc = ?, last_heartbeat_utc = ?
                    WHERE id = 1 AND owner_id = ? AND fencing_token = ?
                    """,
                    (exp_str, now_str, owner_id, token),
                )
            elif released or is_expired or cur_owner is None:
                token = cur_token + 1
                connection.execute(
                    """
                    UPDATE worker_lease
                    SET
                        owner_id = ?,
                        fencing_token = ?,
                        acquired_at_utc = ?,
                        expires_at_utc = ?,
                        last_heartbeat_utc = ?,
                        released_at_utc = NULL
                    WHERE id = 1
                    """,
                    (owner_id, token, now_str, exp_str, now_str),
                )
            else:
                raise WorkerLeaseLostError(
                    f"Another active worker ({cur_owner}) holds the DB lease until {cur_exp.isoformat()}."
                )

        lease = self.get_lease(connection)
        assert lease is not None
        return lease

    def verify_lease(
        self,
        owner_id: str,
        fencing_token: int,
        now_utc: datetime,
        connection: Connection,
    ) -> WorkerLease:
        lease = self.get_lease(connection)
        if (
            lease is None
            or lease.owner_id != owner_id
            or lease.fencing_token != fencing_token
            or lease.released_at_utc is not None
            or lease.expires_at_utc is None
            or lease.expires_at_utc <= now_utc
        ):
            raise WorkerLeaseLostError("Worker lease was lost or expired.")
        return lease

    def release_lease(
        self,
        owner_id: str,
        fencing_token: int,
        now_utc: datetime,
        connection: Connection | None = None,
    ) -> bool:
        if connection is None:
            with write_connection(self.db_path) as conn:
                return self.release_lease(owner_id, fencing_token, now_utc, conn)

        now_str = format_utc_iso(now_utc)
        cursor = connection.execute(
            """
            UPDATE worker_lease
            SET released_at_utc = ?, last_heartbeat_utc = ?
            WHERE id = 1 AND owner_id = ? AND fencing_token = ? AND released_at_utc IS NULL
            """,
            (now_str, now_str, owner_id, fencing_token),
        )
        return cursor.rowcount == 1

    def get_lease(self, connection: Connection | None = None) -> WorkerLease | None:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.get_lease(conn)

        row = connection.execute(
            """
            SELECT owner_id, fencing_token, acquired_at_utc, expires_at_utc, last_heartbeat_utc, released_at_utc
            FROM worker_lease WHERE id = 1
            """
        ).fetchone()
        return WorkerLease.model_validate(dict(row)) if row is not None else None

    def get_health(self, connection: Connection | None = None) -> WorkerHealth | None:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.get_health(conn)

        row = connection.execute(
            """
            SELECT
                worker_status, owner_id, fencing_token, transport_mode,
                database_path_hint, timezone_name, last_tick_started_utc,
                last_tick_finished_utc, last_success_utc, last_error_code,
                last_error_detail, ticks_total, events_processed_total,
                emails_sent_total, emails_skipped_total, emails_failed_total,
                updated_at_utc
            FROM worker_health WHERE id = 1
            """
        ).fetchone()
        return WorkerHealth.model_validate(dict(row)) if row is not None else None

    def record_tick_health(
        self,
        *,
        worker_status: WorkerStatus,
        owner_id: str,
        fencing_token: int,
        transport_mode: str,
        database_path_hint: str,
        timezone_name: str,
        tick_started_utc: datetime,
        tick_finished_utc: datetime,
        tick_succeeded: bool,
        events_processed_delta: int,
        emails_sent_delta: int,
        emails_skipped_delta: int,
        emails_failed_delta: int,
        error_code: str | None = None,
        error_detail: str | None = None,
        connection: Connection | None = None,
    ) -> WorkerHealth:
        if connection is None:
            with write_connection(self.db_path) as conn:
                return self.record_tick_health(
                    worker_status=worker_status,
                    owner_id=owner_id,
                    fencing_token=fencing_token,
                    transport_mode=transport_mode,
                    database_path_hint=database_path_hint,
                    timezone_name=timezone_name,
                    tick_started_utc=tick_started_utc,
                    tick_finished_utc=tick_finished_utc,
                    tick_succeeded=tick_succeeded,
                    events_processed_delta=events_processed_delta,
                    emails_sent_delta=emails_sent_delta,
                    emails_skipped_delta=emails_skipped_delta,
                    emails_failed_delta=emails_failed_delta,
                    error_code=error_code,
                    error_detail=error_detail,
                    connection=conn,
                )

        existing = self.get_health(connection)
        finished_str = format_utc_iso(tick_finished_utc)
        started_str = format_utc_iso(tick_started_utc)
        last_success_str = (
            finished_str
            if tick_succeeded
            else (
                format_utc_iso(existing.last_success_utc)
                if existing and existing.last_success_utc
                else None
            )
        )

        ticks_total = (existing.ticks_total if existing else 0) + 1
        events_total = (existing.events_processed_total if existing else 0) + max(
            0, events_processed_delta
        )
        sent_total = (existing.emails_sent_total if existing else 0) + max(
            0, emails_sent_delta
        )
        skipped_total = (existing.emails_skipped_total if existing else 0) + max(
            0, emails_skipped_delta
        )
        failed_total = (existing.emails_failed_total if existing else 0) + max(
            0, emails_failed_delta
        )

        connection.execute(
            """
            INSERT INTO worker_health (
                id, worker_status, owner_id, fencing_token, transport_mode,
                database_path_hint, timezone_name, last_tick_started_utc,
                last_tick_finished_utc, last_success_utc, last_error_code,
                last_error_detail, ticks_total, events_processed_total,
                emails_sent_total, emails_skipped_total, emails_failed_total,
                updated_at_utc
            )
            VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                worker_status = excluded.worker_status,
                owner_id = excluded.owner_id,
                fencing_token = excluded.fencing_token,
                transport_mode = excluded.transport_mode,
                database_path_hint = excluded.database_path_hint,
                timezone_name = excluded.timezone_name,
                last_tick_started_utc = excluded.last_tick_started_utc,
                last_tick_finished_utc = excluded.last_tick_finished_utc,
                last_success_utc = excluded.last_success_utc,
                last_error_code = excluded.last_error_code,
                last_error_detail = excluded.last_error_detail,
                ticks_total = excluded.ticks_total,
                events_processed_total = excluded.events_processed_total,
                emails_sent_total = excluded.emails_sent_total,
                emails_skipped_total = excluded.emails_skipped_total,
                emails_failed_total = excluded.emails_failed_total,
                updated_at_utc = excluded.updated_at_utc
            """,
            (
                worker_status.value,
                owner_id,
                fencing_token,
                transport_mode,
                database_path_hint,
                timezone_name,
                started_str,
                finished_str,
                last_success_str,
                error_code,
                error_detail[:300] if error_detail else None,
                ticks_total,
                events_total,
                sent_total,
                skipped_total,
                failed_total,
                finished_str,
            ),
        )
        health = self.get_health(connection)
        assert health is not None
        return health
