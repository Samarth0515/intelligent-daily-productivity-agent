
from langchain_core.tools import tool

from repositories.task_repository import TaskRepository
from services.task_service import TaskService


repository = TaskRepository()

task_service = TaskService(repository)


@tool
def add_task(name: str, duration_minutes: int) -> dict:
    """Add a new task for today with its estimated
    duration in minutes."""

    try:
        task = task_service.add_task(
            name=name,
            duration_minutes=duration_minutes
        )

        return {
            "success": True,
            "task": task.model_dump(mode="json")
        }

    except ValueError as exc:
        return {
            "success": False,
            "error": str(exc)
        }


@tool
def get_task() -> dict:
    """Retrieve all tasks for today, including their
    unique IDs, names, durations and statuses."""

    tasks = task_service.get_tasks()

    return {
        "success": True,
        "total_tasks": len(tasks),
        "tasks": [
            task.model_dump(mode="json")
            for task in tasks
        ]
    }


@tool
def update_task(
    task_id: str,
    name: str | None = None,
    duration_minutes: int | None = None
) -> dict:
    """Update the name or duration of an existing
    pending task for today. Retrieve tasks first to
    obtain the correct task ID."""

    try:
        task = task_service.update_task(
            task_id=task_id,
            name=name,
            duration_minutes=duration_minutes
        )

        return {
            "success": True,
            "task": task.model_dump(mode="json")
        }

    except ValueError as exc:
        return {
            "success": False,
            "error": str(exc)
        }


@tool
def delete_task(task_id: str) -> dict:
    """Delete an existing pending task for today.
    Retrieve tasks first to identify the correct
    task ID. Only delete when explicitly requested."""

    try:
        deleted = task_service.delete_task(task_id)

        return {
            "success": deleted,
            "task_id": task_id
        }

    except ValueError as exc:
        return {
            "success": False,
            "error": str(exc)
        }
