"""Schedule persistence repository with relational/JSON consistency checks."""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
from sqlite3 import Connection

from core.errors import (
    ErrorCode,
    LegacyDraftError,
    NotFoundError,
    ScheduleLockedError,
    StaleDraftError,
)
from database.connection import read_connection, write_connection
from models.schedule import Schedule, ScheduleStatus


class ScheduleRepository:
    def __init__(self, db_path: Path | str | None = None):
        self.db_path = db_path

    def get_by_date(
        self,
        schedule_date: date,
        connection: Connection | None = None,
    ) -> Schedule | None:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.get_by_date(schedule_date, conn)

        row = connection.execute(
            """
            SELECT id, schedule_date, status, schedule_json, legacy_unverified
            FROM schedules
            WHERE schedule_date = ?
            """,
            (schedule_date.isoformat(),),
        ).fetchone()

        if row is None:
            return None

        schedule = Schedule.model_validate_json(row["schedule_json"])
        if (
            schedule.id != row["id"]
            or schedule.schedule_date.isoformat() != row["schedule_date"]
            or schedule.status.value != row["status"]
        ):
            raise ValueError(
                f"Schedule consistency mismatch for date {schedule_date.isoformat()}."
            )
        schedule.legacy_unverified = bool(row["legacy_unverified"])
        return schedule

    def save_draft(
        self,
        schedule: Schedule,
        connection: Connection,
        *,
        legacy_unverified: bool = False,
    ) -> Schedule:
        if schedule.status != ScheduleStatus.DRAFT:
            raise ScheduleLockedError("Only draft schedules can be saved.")

        schedule.legacy_unverified = legacy_unverified
        payload_json = schedule.model_dump_json(exclude={"legacy_unverified"})

        cursor = connection.execute(
            """
            INSERT INTO schedules (
                id,
                schedule_date,
                status,
                schedule_json,
                legacy_unverified
            )
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(schedule_date)
            DO UPDATE SET
                id = excluded.id,
                status = excluded.status,
                schedule_json = excluded.schedule_json,
                legacy_unverified = excluded.legacy_unverified
            WHERE schedules.status = 'draft'
            """,
            (
                schedule.id,
                schedule.schedule_date.isoformat(),
                schedule.status.value,
                payload_json,
                1 if legacy_unverified else 0,
            ),
        )

        if cursor.rowcount != 1:
            raise ScheduleLockedError("A confirmed or ended schedule cannot be replaced.")

        return schedule

    def delete_draft(
        self,
        schedule_date: date,
        connection: Connection,
    ) -> bool:
        existing = self.get_by_date(schedule_date, connection)
        if existing is None:
            return False
        if existing.status != ScheduleStatus.DRAFT:
            raise ScheduleLockedError("Locked schedules cannot be deleted.")
        cursor = connection.execute(
            """
            DELETE FROM schedules
            WHERE schedule_date = ? AND status = 'draft'
            """,
            (schedule_date.isoformat(),),
        )
        return cursor.rowcount > 0

    def confirm(
        self,
        schedule_date: date,
        expected_schedule_id: str,
        *,
        confirmed_at: datetime | None = None,
        connection: Connection | None = None,
    ) -> tuple[Schedule, bool]:
        """Confirm a reviewed draft schedule; returns (schedule, already_confirmed)."""
        if connection is None:
            with write_connection(self.db_path) as conn:
                return self.confirm(
                    schedule_date,
                    expected_schedule_id,
                    confirmed_at=confirmed_at,
                    connection=conn,
                )

        schedule = self.get_by_date(schedule_date, connection)
        if schedule is None:
            raise NotFoundError(
                "No schedule exists for today to confirm.",
                code=ErrorCode.SCHEDULE_NOT_FOUND,
            )

        if schedule.id != expected_schedule_id:
            raise StaleDraftError(
                "The schedule has changed since it was rendered. Review the latest draft first."
            )

        if schedule.status == ScheduleStatus.CONFIRMED:
            return schedule, True

        if schedule.status == ScheduleStatus.ENDED:
            raise ScheduleLockedError("This day's schedule has already ended.")

        if schedule.legacy_unverified:
            raise LegacyDraftError(
                "This legacy draft was created before preference persistence and must be regenerated before confirming."
            )

        schedule.status = ScheduleStatus.CONFIRMED
        schedule.confirmed_at = confirmed_at or datetime.now(timezone.utc)
        payload_json = schedule.model_dump_json(exclude={"legacy_unverified"})

        cursor = connection.execute(
            """
            UPDATE schedules
            SET status = ?, schedule_json = ?
            WHERE id = ? AND status = 'draft' AND legacy_unverified = 0
            """,
            (
                schedule.status.value,
                payload_json,
                schedule.id,
            ),
        )

        if cursor.rowcount != 1:
            raise StaleDraftError("Schedule confirmation failed due to a concurrent update.")

        return schedule, False

    def mark_ended(
        self,
        schedule_date: date,
        expected_schedule_id: str,
        *,
        connection: Connection | None = None,
    ) -> tuple[Schedule, bool]:
        """Transition a confirmed schedule to ended without mutating any snapshot contents.

        Returns (schedule, already_ended).
        """
        if connection is None:
            with write_connection(self.db_path) as conn:
                return self.mark_ended(
                    schedule_date,
                    expected_schedule_id,
                    connection=conn,
                )

        schedule = self.get_by_date(schedule_date, connection)
        if schedule is None:
            raise NotFoundError(
                "No schedule exists for the requested date.",
                code=ErrorCode.SCHEDULE_NOT_FOUND,
            )

        if schedule.id != expected_schedule_id:
            raise ScheduleLockedError(
                "Schedule ID mismatch when attempting to mark schedule ended."
            )

        if schedule.status == ScheduleStatus.ENDED:
            return schedule, True

        if schedule.status != ScheduleStatus.CONFIRMED:
            raise ScheduleLockedError(
                "Only confirmed schedules can transition to ended."
            )

        schedule.status = ScheduleStatus.ENDED
        payload_json = schedule.model_dump_json(exclude={"legacy_unverified"})

        cursor = connection.execute(
            """
            UPDATE schedules
            SET status = 'ended', schedule_json = ?
            WHERE id = ? AND schedule_date = ? AND status = 'confirmed'
            """,
            (
                payload_json,
                schedule.id,
                schedule_date.isoformat(),
            ),
        )
        if cursor.rowcount != 1:
            raise ScheduleLockedError(
                "Schedule could not transition to ended due to concurrent state change."
            )

        return schedule, False
