"""Scheduling tools using simple string schemas and canonical persisted preferences."""

from __future__ import annotations

from langchain_core.tools import tool

from core.errors import ErrorCode
from core.execution import get_current_operation_id
from core.tool_result import error_result, noop_result, ok_result, result_from_exception
from models.schedule import PlanningDay, Schedule
from models.tool_inputs import (
    CreateScheduleInput,
    GetCurrentDatetimeInput,
    GetScheduleInput,
)
from services.planning_session import PlanningSession
from services.schedule_service import ScheduleService
from utils.clock import Clock, SystemClock
from utils.time_parser import format_time_hhmm


def serialize_schedule_for_tool(schedule: Schedule) -> dict:
    return {
        "id": schedule.id,
        "schedule_date": schedule.schedule_date.isoformat(),
        "start_time": format_time_hhmm(schedule.start_time),
        "end_time": format_time_hhmm(schedule.end_time),
        "status": schedule.status.value,
        "legacy_unverified": schedule.legacy_unverified,
        "planned_minutes": schedule.planned_minutes,
        "free_minutes": schedule.free_minutes,
        "preferred_slots": [
            {
                "task_id": slot.task_id,
                "start_time": format_time_hhmm(slot.start_time),
            }
            for slot in schedule.preferred_slots
        ],
        "tasks": [
            {
                "task_id": t.task_id,
                "task_name": t.task_name,
                "start_time": format_time_hhmm(t.start_time),
                "end_time": format_time_hhmm(t.end_time),
                "duration_minutes": t.duration_minutes,
                "is_preferred": t.is_preferred,
            }
            for t in schedule.tasks
        ],
    }


def serialize_window(window: PlanningDay | None) -> dict | None:
    if window is None or window.start_time is None or window.end_time is None:
        return None
    return {
        "schedule_date": window.schedule_date.isoformat(),
        "start_time": format_time_hhmm(window.start_time),
        "end_time": format_time_hhmm(window.end_time),
    }


def build_schedule_tools(
    service: ScheduleService,
    *,
    planning_session: PlanningSession | None = None,
    clock: Clock | None = None,
) -> list:
    effective_clock = clock or service.clock

    @tool(args_schema=CreateScheduleInput)
    def create_schedule(start_time: str = "", end_time: str = "") -> dict:
        """Create or replace today's draft schedule using persisted task preferences and available window."""
        try:
            op_id = get_current_operation_id()
            resolved_start = start_time
            resolved_end = end_time
            if planning_session is not None:
                if not resolved_start and planning_session.state.window_start is not None:
                    resolved_start = format_time_hhmm(planning_session.state.window_start)
                if not resolved_end and planning_session.state.window_end is not None:
                    resolved_end = format_time_hhmm(planning_session.state.window_end)

            schedule, changed = service.create_schedule(
                start_time=resolved_start or None,
                end_time=resolved_end or None,
                operation_id=op_id,
            )
            if planning_session is not None:
                planning_session.state.window_start = schedule.start_time
                planning_session.state.window_end = schedule.end_time
                planning_session.state.latest_schedule_id = schedule.id

            payload = {
                "schedule": serialize_schedule_for_tool(schedule),
                "changed": changed,
            }
            if not changed:
                return noop_result(
                    "Your current draft schedule already matches these settings.",
                    data=payload,
                )
            return ok_result(
                f"Draft schedule created for {format_time_hhmm(schedule.start_time)}–{format_time_hhmm(schedule.end_time)} "
                f"with {len(schedule.tasks)} task(s).",
                data=payload,
            )
        except Exception as exc:
            return result_from_exception(exc)

    @tool(args_schema=GetScheduleInput)
    def get_schedule() -> dict:
        """Retrieve today's current schedule (if any) and persisted available window."""
        try:
            schedule = service.get_schedule()
            window = service.get_planning_window()
            if schedule is None:
                return error_result(
                    ErrorCode.SCHEDULE_NOT_FOUND,
                    "No schedule exists for today.",
                    data={
                        "exists": False,
                        "schedule": None,
                        "planning_window": serialize_window(window),
                    },
                )
            return ok_result(
                f"Retrieved today's {schedule.status.value} schedule.",
                data={
                    "exists": True,
                    "schedule": serialize_schedule_for_tool(schedule),
                    "planning_window": serialize_window(window),
                },
            )
        except Exception as exc:
            return result_from_exception(exc)

    @tool(args_schema=GetCurrentDatetimeInput)
    def get_current_datetime() -> dict:
        """Return the current local date, local time (HH:MM), and configured timezone."""
        try:
            local_dt = effective_clock.now_local()
            return ok_result(
                f"Current local time is {local_dt.strftime('%Y-%m-%d %H:%M')} ({effective_clock.timezone_name}).",
                data={
                    "date": local_dt.date().isoformat(),
                    "time": local_dt.strftime("%H:%M"),
                    "weekday": local_dt.strftime("%A"),
                    "timezone": effective_clock.timezone_name,
                },
            )
        except Exception as exc:
            return result_from_exception(exc)

    return [create_schedule, get_schedule, get_current_datetime]


_default_service = ScheduleService()
create_schedule, get_schedule, get_current_datetime = build_schedule_tools(
    _default_service, clock=SystemClock()
)
