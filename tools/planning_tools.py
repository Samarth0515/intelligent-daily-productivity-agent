"""Working-memory tool for session-scoped pending task and window management."""

from __future__ import annotations

from langchain_core.tools import tool

from core.execution import get_current_operation_id
from core.tool_result import result_from_exception
from models.tool_inputs import UpdatePlanningStateInput
from services.planning_session import PlanningSession


def build_planning_tools(planning_session: PlanningSession) -> list:
    @tool(args_schema=UpdatePlanningStateInput)
    def update_planning_state(
        action: str,
        pending_ref: str = "",
        name: str = "",
        duration_minutes: int = 0,
        preferred_time_expr: str = "",
        clear_preference: bool = False,
        window_start: str = "",
        window_end: str = "",
    ) -> dict:
        """Update session working memory for incomplete tasks, ambiguous times, partial windows, or atomic batch commit."""
        try:
            op_id = get_current_operation_id()
            return planning_session.apply_action(
                action=action,
                pending_ref=pending_ref,
                name=name,
                duration_minutes=duration_minutes,
                preferred_time_expr=preferred_time_expr,
                clear_preference=clear_preference,
                window_start=window_start,
                window_end=window_end,
                operation_id=op_id,
            )
        except Exception as exc:
            return result_from_exception(exc)

    return [update_planning_state]
