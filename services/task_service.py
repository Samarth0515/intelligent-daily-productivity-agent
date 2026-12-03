
from datetime import date, datetime, timezone

from models.task import Task, TaskCreate, TaskStatus
from repositories.task_repository import TaskRepository

from models.schedule import ScheduleStatus
from repositories.schedule_repository import ScheduleRepository


class TaskService:

    def __init__(self, repository: TaskRepository):
        self.repository = repository


    def add_task(
        self,
        name: str,
        duration_minutes: int
    ) -> Task:

        self.ensure_schedule_unlocked()

        task_data = TaskCreate(
            name=name,
            duration_minutes=duration_minutes,
            task_date=date.today()
        )

        task = Task(**task_data.model_dump())

        return self.repository.create(task)


    def get_tasks(self) -> list[Task]:

        return self.repository.get_by_date(
            date.today()
        )


    def update_task(
        self,
        task_id: str,
        name: str | None = None,
        duration_minutes: int | None = None
    ) -> Task:

        self.ensure_schedule_unlocked()

        task = self.repository.get_by_id(task_id)

        if task is None:
            raise ValueError("Task not found.")

        if task.task_date != date.today():
            raise ValueError(
                "Only today's tasks can be modified."
            )

        if task.status != TaskStatus.PENDING:
            raise ValueError(
                "Only pending tasks can be modified."
            )

        updates = {}

        if name is not None:
            updates["name"] = name

        if duration_minutes is not None:
            updates["duration_minutes"] = duration_minutes

        if not updates:
            raise ValueError(
                "No changes were provided."
            )

        updates["updated_at"] = datetime.now(
            timezone.utc
        )

        updated_task = Task.model_validate({
            **task.model_dump(),
            **updates
        })

        return self.repository.update(updated_task)


    def delete_task(self, task_id: str) -> bool:

        self.ensure_schedule_unlocked()

        task = self.repository.get_by_id(task_id)

        if task is None:
            raise ValueError("Task not found.")

        if task.task_date != date.today():
            raise ValueError(
                "Only today's tasks can be deleted."
            )

        if task.status != TaskStatus.PENDING:
            raise ValueError(
                "Only pending tasks can be deleted."
            )

        return self.repository.delete(task_id)

    
    def ensure_schedule_unlocked(self):

        schedule = ScheduleRepository().get_by_date(
            date.today()
        )

        if (
            schedule is not None
            and schedule.status != ScheduleStatus.DRAFT
        ):
            raise ValueError(
                "Today's schedule is confirmed. "
                "Tasks cannot be added, modified or deleted."
            )

