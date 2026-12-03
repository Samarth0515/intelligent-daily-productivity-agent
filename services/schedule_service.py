
from datetime import date

from database.connection import get_connection

from models.task import Task
from models.schedule import (
    Schedule,
    ScheduleRequest,
    ScheduleStatus
)

from repositories.schedule_repository import (
    ScheduleRepository
)

from services.scheduling_engine import (
    SchedulingEngine
)


class ScheduleService:

    def __init__(
        self,
        repository: ScheduleRepository,
        engine: SchedulingEngine
    ):

        self.repository = repository
        self.engine = engine


    def create_schedule(
        self,
        request: ScheduleRequest
    ) -> Schedule:

        today = date.today()

        with get_connection() as connection:

            connection.execute("BEGIN IMMEDIATE")

            existing = self.repository.get_by_date(
                today,
                connection
            )

            if (
                existing is not None
                and existing.status != ScheduleStatus.DRAFT
            ):
                raise ValueError(
                    "Today's schedule is already locked."
                )

            rows = connection.execute("""
                SELECT * FROM tasks
                WHERE task_date = ?
                ORDER BY created_at, id
            """, (today.isoformat(),)).fetchall()

            tasks = [
                Task.model_validate(dict(row))
                for row in rows
            ]

            scheduled_tasks = self.engine.allocate(
                tasks,
                request
            )

            schedule = Schedule(
                schedule_date=today,
                start_time=request.start_time,
                end_time=request.end_time,
                preferred_slots=request.preferred_slots,
                tasks=scheduled_tasks
            )

            return self.repository.save_draft(
                schedule,
                connection
            )


    def get_schedule(self) -> Schedule | None:

        return self.repository.get_by_date(
            date.today()
        )


    def confirm_schedule(
        self,
        schedule_id: str
    ) -> Schedule:

        return self.repository.confirm(
            date.today(),
            schedule_id
        )
