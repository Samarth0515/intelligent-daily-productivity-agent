"""Repository for persisting same-day available planning windows."""

from __future__ import annotations

from datetime import date, datetime, time, timezone
from pathlib import Path
from sqlite3 import Connection

from database.connection import read_connection, write_connection
from models.schedule import PlanningDay
from utils.time_parser import format_time_hms


class PlanningRepository:
    def __init__(self, db_path: Path | str | None = None):
        self.db_path = db_path

    def get_window(
        self,
        schedule_date: date,
        connection: Connection | None = None,
    ) -> PlanningDay | None:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.get_window(schedule_date, conn)

        row = connection.execute(
            """
            SELECT schedule_date, start_time, end_time, updated_at
            FROM planning_days
            WHERE schedule_date = ?
            """,
            (schedule_date.isoformat(),),
        ).fetchone()
        if row is None:
            return None
        return PlanningDay.model_validate(dict(row))

    def upsert_window(
        self,
        schedule_date: date,
        start_time: time,
        end_time: time,
        *,
        updated_at: datetime | None = None,
        connection: Connection | None = None,
    ) -> PlanningDay:
        if connection is None:
            with write_connection(self.db_path) as conn:
                return self.upsert_window(
                    schedule_date,
                    start_time,
                    end_time,
                    updated_at=updated_at,
                    connection=conn,
                )

        ts = updated_at or datetime.now(timezone.utc)
        planning_day = PlanningDay(
            schedule_date=schedule_date,
            start_time=start_time,
            end_time=end_time,
            updated_at=ts,
        )

        connection.execute(
            """
            INSERT INTO planning_days (
                schedule_date,
                start_time,
                end_time,
                updated_at
            )
            VALUES (?, ?, ?, ?)
            ON CONFLICT(schedule_date)
            DO UPDATE SET
                start_time = excluded.start_time,
                end_time = excluded.end_time,
                updated_at = excluded.updated_at
            """,
            (
                planning_day.schedule_date.isoformat(),
                format_time_hms(start_time),
                format_time_hms(end_time),
                ts.isoformat(),
            ),
        )
        return planning_day
