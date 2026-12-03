
from langchain_core.tools import tool

from models.schedule import (
    ScheduleRequest,
    PreferredSlot
)

from repositories.schedule_repository import (
    ScheduleRepository
)

from services.scheduling_engine import (
    SchedulingEngine
)

from services.schedule_service import (
    ScheduleService
)


schedule_service = ScheduleService(
    repository=ScheduleRepository(),
    engine=SchedulingEngine()
)


@tool
def create_schedule(
    start_time: str,
    end_time: str,
    preferred_slots: list[PreferredSlot] | None = None
) -> dict:
    """Create or replace today's draft schedule.

    Use HH:MM format for start_time and end_time.

    Each preferred slot contains a task_id and
    start_time in HH:MM format.

    Retrieve tasks first to obtain valid task IDs.

    When rearranging a schedule, retrieve the existing
    schedule and preserve all unchanged preferences.

    Pass the complete list of preferred slots.
    """

    try:

        request = ScheduleRequest(
            start_time=start_time,
            end_time=end_time,
            preferred_slots=preferred_slots or []
        )

        schedule = schedule_service.create_schedule(
            request
        )

        return {
            "success": True,
            "schedule": schedule.model_dump(mode="json")
        }

    except ValueError as exc:

        return {
            "success": False,
            "error": str(exc)
        }


@tool
def get_schedule() -> dict:
    """Retrieve today's schedule, including allocated
    tasks, preferred slots, time window and status."""

    schedule = schedule_service.get_schedule()

    if schedule is None:
        return {
            "success": False,
            "error": "No schedule exists for today."
        }

    return {
        "success": True,
        "schedule": schedule.model_dump(mode="json")
    }
