"""Task planning tools built with strict schemas and uniform ToolResult envelopes."""

from __future__ import annotations

from langchain_core.tools import tool

from core.execution import get_current_operation_id
from core.tool_result import noop_result, ok_result, result_from_exception
from models.task import Task
from models.tool_inputs import (
    AddTaskInput,
    DeleteTaskInput,
    GetTaskInput,
    RemovePreferredSlotInput,
    SetPreferredSlotInput,
    UpdateTaskInput,
)
from repositories.task_repository import TaskRepository
from services.task_service import TaskService
from utils.time_parser import format_time_hhmm


def serialize_task_for_tool(task: Task) -> dict:
    return {
        "id": task.id,
        "name": task.name,
        "duration_minutes": task.duration_minutes,
        "task_date": task.task_date.isoformat(),
        "preferred_start_time": (
            format_time_hhmm(task.preferred_start_time)
            if task.preferred_start_time is not None
            else None
        ),
        "status": task.status.value,
    }


def build_task_tools(service: TaskService) -> list:
    @tool(args_schema=AddTaskInput)
    def add_task(
        name: str,
        duration_minutes: int,
        preferred_start_time: str = "",
    ) -> dict:
        """Add one complete task for today with duration in minutes and optional exact preferred_start_time."""
        try:
            op_id = get_current_operation_id()
            res = service.add_task(
                name=name,
                duration_minutes=duration_minutes,
                preferred_start_time=preferred_start_time or None,
                operation_id=op_id,
            )
            assert res.task is not None
            return ok_result(
                res.message,
                data={
                    "task": serialize_task_for_tool(res.task),
                    "draft_impact": res.draft_impact.value,
                    "changed": res.changed,
                },
            )
        except Exception as exc:
            return result_from_exception(exc)

    @tool(args_schema=GetTaskInput)
    def get_task() -> dict:
        """Retrieve all canonical tasks for today, including IDs, names, durations, preferred times, and statuses."""
        try:
            tasks = service.get_tasks()
            return ok_result(
                f"Retrieved {len(tasks)} task(s) for today.",
                data={
                    "total_tasks": len(tasks),
                    "tasks": [serialize_task_for_tool(t) for t in tasks],
                },
            )
        except Exception as exc:
            return result_from_exception(exc)

    @tool(args_schema=UpdateTaskInput)
    def update_task(
        task_id: str,
        name: str = "",
        duration_minutes: int = 0,
    ) -> dict:
        """Update name or duration of an existing pending task. Preserves preferred_start_time."""
        try:
            op_id = get_current_operation_id()
            res = service.update_task(
                task_id=task_id,
                name=name or None,
                duration_minutes=duration_minutes or None,
                operation_id=op_id,
            )
            assert res.task is not None
            payload = {
                "task": serialize_task_for_tool(res.task),
                "draft_impact": res.draft_impact.value,
                "changed": res.changed,
            }
            if not res.changed:
                return noop_result(res.message, data=payload)
            return ok_result(res.message, data=payload)
        except Exception as exc:
            return result_from_exception(exc)

    @tool(args_schema=DeleteTaskInput)
    def delete_task(task_id: str) -> dict:
        """Delete an existing pending task for today. Only call when explicitly requested by the user."""
        try:
            op_id = get_current_operation_id()
            res = service.delete_task(task_id, operation_id=op_id)
            return ok_result(
                res.message,
                data={
                    "deleted_task_id": res.deleted_task_id,
                    "deleted_task_name": res.deleted_task_name,
                    "draft_impact": res.draft_impact.value,
                    "changed": res.changed,
                },
            )
        except Exception as exc:
            return result_from_exception(exc)

    @tool(args_schema=SetPreferredSlotInput)
    def set_preferred_slot(task_id: str, start_time: str) -> dict:
        """Set or update an exact preferred start time on an existing task. Atomically updates any active draft."""
        try:
            op_id = get_current_operation_id()
            res = service.set_preferred_slot(
                task_id=task_id,
                start_time=start_time,
                operation_id=op_id,
            )
            assert res.task is not None
            payload = {
                "task": serialize_task_for_tool(res.task),
                "draft_impact": res.draft_impact.value,
                "new_schedule_id": res.new_schedule_id,
                "changed": res.changed,
            }
            if not res.changed:
                return noop_result(res.message, data=payload)
            return ok_result(res.message, data=payload)
        except Exception as exc:
            return result_from_exception(exc)

    @tool(args_schema=RemovePreferredSlotInput)
    def remove_preferred_slot(task_id: str) -> dict:
        """Clear a task's preferred start time so it becomes flexible."""
        try:
            op_id = get_current_operation_id()
            res = service.remove_preferred_slot(task_id=task_id, operation_id=op_id)
            assert res.task is not None
            payload = {
                "task": serialize_task_for_tool(res.task),
                "draft_impact": res.draft_impact.value,
                "new_schedule_id": res.new_schedule_id,
                "changed": res.changed,
            }
            if not res.changed:
                return noop_result(res.message, data=payload)
            return ok_result(res.message, data=payload)
        except Exception as exc:
            return result_from_exception(exc)

    return [
        add_task,
        get_task,
        update_task,
        delete_task,
        set_preferred_slot,
        remove_preferred_slot,
    ]


# Default module-level instances for backwards compatibility
_default_service = TaskService(TaskRepository())
(
    add_task,
    get_task,
    update_task,
    delete_task,
    set_preferred_slot,
    remove_preferred_slot,
) = build_task_tools(_default_service)
