
from datetime import date, datetime, timezone
from sqlite3 import Connection

from database.connection import get_connection
from models.schedule import Schedule, ScheduleStatus


class ScheduleRepository:

    def get_by_date(
        self,
        schedule_date: date,
        connection: Connection | None = None
    ) -> Schedule | None:

        if connection is None:
            with get_connection() as conn:
                return self.get_by_date(
                    schedule_date, conn
                )

        row = connection.execute("""
            SELECT schedule_json
            FROM schedules
            WHERE schedule_date = ?
        """, (schedule_date.isoformat(),)).fetchone()

        if row is None:
            return None

        return Schedule.model_validate_json(
            row["schedule_json"]
        )


    def save_draft(
        self,
        schedule: Schedule,
        connection: Connection
    ) -> Schedule:

        if schedule.status != ScheduleStatus.DRAFT:
            raise ValueError(
                "Only draft schedules can be saved."
            )   

        cursor = connection.execute("""
            INSERT INTO schedules (
                id,
                schedule_date,
                status,
                schedule_json
            )
            VALUES (?, ?, ?, ?)

            ON CONFLICT(schedule_date)
            DO UPDATE SET
                id = excluded.id,
                status = excluded.status,
                schedule_json = excluded.schedule_json

            WHERE schedules.status = 'draft'
        """, (
            schedule.id,
            schedule.schedule_date.isoformat(),
            schedule.status.value,
            schedule.model_dump_json()
        ))

        if cursor.rowcount != 1:
            raise ValueError(
                "A confirmed schedule cannot be replaced."
            )

        return schedule


    def confirm(
        self,
        schedule_date: date,
        expected_schedule_id: str
    ) -> Schedule:

        with get_connection() as connection:

            connection.execute("BEGIN IMMEDIATE")

            schedule = self.get_by_date(
                schedule_date,
                connection
            )

            if schedule is None:
                raise ValueError(
                    "No draft schedule exists."
                )

            if schedule.id != expected_schedule_id:
                raise ValueError(
                    "The schedule has changed. "
                    "Review the latest draft first."
                )

            if schedule.status != ScheduleStatus.DRAFT:
                raise ValueError(
                    "Schedule is already locked."
                )

            schedule.status = ScheduleStatus.CONFIRMED

            schedule.confirmed_at = datetime.now(
                timezone.utc
            )

            cursor = connection.execute("""
                UPDATE schedules
                SET status = ?, schedule_json = ?
                WHERE id = ? AND status = 'draft'
            """, (
                schedule.status.value,
                schedule.model_dump_json(),
                schedule.id
            ))

            if cursor.rowcount != 1:
                raise ValueError(
                    "Schedule confirmation failed."
                )

            return schedule
