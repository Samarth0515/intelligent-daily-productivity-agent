"""Task persistence repository with optional shared SQLite connection."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from sqlite3 import Connection

from core.errors import ErrorCode, NotFoundError
from database.connection import read_connection, write_connection
from models.task import Task, TaskStatus
from utils.time_parser import format_time_hms


def _task_to_row(task: Task) -> dict[str, object]:
    return {
        "id": task.id,
        "name": task.name,
        "duration_minutes": task.duration_minutes,
        "task_date": task.task_date.isoformat(),
        "preferred_start_time": (
            format_time_hms(task.preferred_start_time)
            if task.preferred_start_time is not None
            else None
        ),
        "status": task.status.value,
        "feedback": task.feedback,
        "created_at": task.created_at.isoformat(),
        "updated_at": task.updated_at.isoformat(),
    }


def _row_to_task(row) -> Task:
    return Task.model_validate(dict(row))


class TaskRepository:
    def __init__(self, db_path: Path | str | None = None):
        self.db_path = db_path

    def create(
        self,
        task: Task,
        connection: Connection | None = None,
    ) -> Task:
        if connection is None:
            with write_connection(self.db_path) as conn:
                return self.create(task, conn)

        data = _task_to_row(task)
        connection.execute(
            """
            INSERT INTO tasks (
                id,
                name,
                duration_minutes,
                task_date,
                preferred_start_time,
                status,
                feedback,
                created_at,
                updated_at
            )
            VALUES (
                :id,
                :name,
                :duration_minutes,
                :task_date,
                :preferred_start_time,
                :status,
                :feedback,
                :created_at,
                :updated_at
            )
            """,
            data,
        )
        return task

    def create_many(
        self,
        tasks: list[Task],
        connection: Connection | None = None,
    ) -> list[Task]:
        if connection is None:
            with write_connection(self.db_path) as conn:
                return self.create_many(tasks, conn)

        for task in tasks:
            self.create(task, connection)
        return tasks

    def get_by_id(
        self,
        task_id: str,
        connection: Connection | None = None,
    ) -> Task | None:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.get_by_id(task_id, conn)

        row = connection.execute(
            "SELECT * FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        if row is None:
            return None
        return _row_to_task(row)

    def get_by_date(
        self,
        task_date: date,
        connection: Connection | None = None,
    ) -> list[Task]:
        if connection is None:
            with read_connection(self.db_path) as conn:
                return self.get_by_date(task_date, conn)

        rows = connection.execute(
            """
            SELECT * FROM tasks
            WHERE task_date = ?
            ORDER BY created_at ASC, id ASC
            """,
            (task_date.isoformat(),),
        ).fetchall()
        return [_row_to_task(row) for row in rows]

    def update(
        self,
        task: Task,
        connection: Connection | None = None,
    ) -> Task:
        """Update structural planning fields only (never status or feedback)."""
        if connection is None:
            with write_connection(self.db_path) as conn:
                return self.update(task, conn)

        data = _task_to_row(task)
        cursor = connection.execute(
            """
            UPDATE tasks
            SET
                name = :name,
                duration_minutes = :duration_minutes,
                preferred_start_time = :preferred_start_time,
                updated_at = :updated_at
            WHERE id = :id
            """,
            data,
        )
        if cursor.rowcount == 0:
            raise NotFoundError("Task not found.", code=ErrorCode.TASK_NOT_FOUND)
        return task

    def update_status_and_feedback(
        self,
        task_id: str,
        status: TaskStatus,
        feedback: str | None,
        updated_at: datetime,
        connection: Connection | None = None,
    ) -> Task:
        """Dedicated Phase 5 status/feedback update path (preserves confirmed schedule)."""
        if connection is None:
            with write_connection(self.db_path) as conn:
                return self.update_status_and_feedback(
                    task_id, status, feedback, updated_at, conn
                )

        cursor = connection.execute(
            """
            UPDATE tasks
            SET
                status = ?,
                feedback = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (status.value, feedback, updated_at.isoformat(), task_id),
        )
        if cursor.rowcount == 0:
            raise NotFoundError("Task not found.", code=ErrorCode.TASK_NOT_FOUND)
        updated = self.get_by_id(task_id, connection)
        assert updated is not None
        return updated

    def delete(
        self,
        task_id: str,
        connection: Connection | None = None,
    ) -> bool:
        if connection is None:
            with write_connection(self.db_path) as conn:
                return self.delete(task_id, conn)

        cursor = connection.execute(
            "DELETE FROM tasks WHERE id = ?",
            (task_id,),
        )
        return cursor.rowcount > 0
