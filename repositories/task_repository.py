
from datetime import date

from database.connection import get_connection
from models.task import Task


class TaskRepository:

    def create(self, task: Task) -> Task:

        data = task.model_dump(mode="json")

        with get_connection() as connection:

            connection.execute("""
                INSERT INTO tasks (
                    id,
                    name,
                    duration_minutes,
                    task_date,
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
                    :status,
                    :feedback,
                    :created_at,
                    :updated_at
                )
            """, data)

        return task


    def get_by_id(self, task_id: str) -> Task | None:

        with get_connection() as connection:

            row = connection.execute("""
                SELECT * FROM tasks
                WHERE id = ?
            """, (task_id,)).fetchone()

        if row is None:
            return None

        return Task.model_validate(dict(row))


    def get_by_date(self, task_date: date) -> list[Task]:

        with get_connection() as connection:

            rows = connection.execute("""
                SELECT * FROM tasks
                WHERE task_date = ?
                ORDER BY created_at ASC
            """, (task_date.isoformat(),)).fetchall()

        return [
            Task.model_validate(dict(row))
            for row in rows
        ]


    def update(self, task: Task) -> Task:

        data = task.model_dump(mode="json")

        with get_connection() as connection:

            cursor = connection.execute("""
                UPDATE tasks
                SET
                    name = :name,
                    duration_minutes = :duration_minutes,
                    status = :status,
                    feedback = :feedback,
                    updated_at = :updated_at
                WHERE id = :id
            """, data)

            if cursor.rowcount == 0:
                raise ValueError("Task not found.")

        return task


    def delete(self, task_id: str) -> bool:

        with get_connection() as connection:

            cursor = connection.execute("""
                DELETE FROM tasks
                WHERE id = ?
            """, (task_id,))

            return cursor.rowcount > 0
