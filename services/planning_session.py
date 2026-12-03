"""Session-scoped planning state service bridging working memory and canonical persistence."""

from __future__ import annotations

from typing import Any

from core.errors import ErrorCode, ValidationError
from core.tool_result import error_result, noop_result, ok_result
from models.planning_state import PlanningState
from services.schedule_service import ScheduleService
from services.task_service import TaskService
from utils.clock import Clock, SystemClock
from utils.time_parser import format_time_hhmm


class PlanningSession:
    """Owns the single PlanningState instance for one agent conversation."""

    def __init__(
        self,
        *,
        task_service: TaskService,
        schedule_service: ScheduleService,
        clock: Clock | None = None,
    ):
        self.task_service = task_service
        self.schedule_service = schedule_service
        self.clock = clock or SystemClock()
        self.state = PlanningState(local_date=self.clock.today())

    def reset(self) -> None:
        self.state.reset_for_new_conversation(self.clock.today())

    def check_day_rollover(self) -> bool:
        return self.state.check_day_rollover(self.clock.today())

    def sync_from_persistence(self) -> None:
        """Load durable window & latest schedule ID if not currently overridden in session."""
        self.check_day_rollover()
        if self.state.window_start is None and self.state.window_end is None:
            persisted_day = self.schedule_service.get_planning_window()
            if persisted_day is not None:
                self.state.window_start = persisted_day.start_time
                self.state.window_end = persisted_day.end_time
        schedule = self.schedule_service.get_schedule()
        self.state.latest_schedule_id = schedule.id if schedule is not None else None

    def record_last_outcome(self, outcome: dict[str, Any]) -> None:
        self.state.last_outcome = {
            "success": bool(outcome.get("success", False)),
            "code": str(outcome.get("code", "")),
            "message": str(outcome.get("message", "")),
        }

    def apply_action(
        self,
        *,
        action: str,
        pending_ref: str = "",
        name: str = "",
        duration_minutes: int = 0,
        preferred_time_expr: str = "",
        clear_preference: bool = False,
        window_start: str = "",
        window_end: str = "",
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        self.check_day_rollover()

        if action == "upsert_pending":
            item = self.state.upsert_pending(
                pending_ref=pending_ref or None,
                name=name or None,
                duration_minutes=duration_minutes if duration_minutes > 0 else None,
                preferred_time_expr=preferred_time_expr if preferred_time_expr else None,
                clear_preference=clear_preference,
            )
            return ok_result(
                f"Recorded pending task '{item.name}' ({item.pending_ref}).",
                data={
                    "pending_item": {
                        "pending_ref": item.pending_ref,
                        "name": item.name,
                        "duration_minutes": item.duration_minutes,
                        "preferred_start_time": (
                            format_time_hhmm(item.preferred_start_time)
                            if item.preferred_start_time
                            else None
                        ),
                        "preference_ambiguous": item.preference_ambiguous,
                        "ambiguity_reason": item.ambiguity_reason,
                        "missing_fields": item.missing_fields,
                        "ready": item.is_ready,
                    }
                },
            )

        if action == "cancel_pending":
            target = pending_ref or name
            if not target:
                raise ValidationError("Provide pending_ref or name to cancel a pending task.")
            removed = self.state.cancel_pending(target)
            return ok_result(
                f"Removed pending task '{removed.name}' ({removed.pending_ref}).",
                data={"cancelled_ref": removed.pending_ref, "name": removed.name},
            )

        if action == "set_window":
            if not window_start and not window_end:
                raise ValidationError("Provide window_start or window_end to update.")
            start_t, end_t = self.state.set_window(
                start_time_expr=window_start or None,
                end_time_expr=window_end or None,
            )
            missing: list[str] = []
            if start_t is None:
                missing.append("start_time")
            if end_t is None:
                missing.append("end_time")
            return ok_result(
                "Updated session available window.",
                data={
                    "window_start": format_time_hhmm(start_t) if start_t else None,
                    "window_end": format_time_hhmm(end_t) if end_t else None,
                    "missing_endpoints": missing,
                },
            )

        if action == "clear_pending":
            count = len(self.state.uncommitted_items())
            self.state.pending_tasks = [
                item
                for item in self.state.pending_tasks
                if item.committed_task_id is not None
            ]
            if count == 0:
                return noop_result("No uncommitted pending tasks to clear.")
            return ok_result(f"Cleared {count} uncommitted pending task(s).")

        if action == "commit_ready":
            ready = self.state.ready_items()
            if not ready:
                still_incomplete = self.state.uncommitted_items()
                if still_incomplete:
                    missing_summary = [
                        {
                            "pending_ref": item.pending_ref,
                            "name": item.name,
                            "missing_fields": item.missing_fields,
                            "ambiguity_reason": item.ambiguity_reason,
                        }
                        for item in still_incomplete
                    ]
                    return error_result(
                        ErrorCode.MISSING_INFORMATION,
                        "Pending tasks still require missing duration or exact time clarification before saving.",
                        data={"incomplete_items": missing_summary},
                    )
                return noop_result("No uncommitted ready pending tasks to save.")

            payload = [
                {
                    "name": item.name,
                    "duration_minutes": item.duration_minutes,
                    "preferred_start_time": (
                        format_time_hhmm(item.preferred_start_time)
                        if item.preferred_start_time is not None
                        else None
                    ),
                }
                for item in ready
            ]
            batch_res = self.task_service.add_tasks(payload, operation_id=operation_id)
            for item, saved_task in zip(ready, batch_res.tasks):
                self.state.mark_committed(item.pending_ref, saved_task.id)
            self.state.prune_committed()

            remaining_incomplete = [
                {
                    "pending_ref": item.pending_ref,
                    "name": item.name,
                    "missing_fields": item.missing_fields,
                }
                for item in self.state.uncommitted_items()
            ]
            return ok_result(
                batch_res.message,
                data={
                    "committed_count": len(batch_res.tasks),
                    "tasks": [
                        {
                            "id": t.id,
                            "name": t.name,
                            "duration_minutes": t.duration_minutes,
                            "preferred_start_time": (
                                format_time_hhmm(t.preferred_start_time)
                                if t.preferred_start_time
                                else None
                            ),
                        }
                        for t in batch_res.tasks
                    ],
                    "draft_impact": batch_res.draft_impact.value,
                    "remaining_incomplete": remaining_incomplete,
                },
            )

        raise ValidationError(f"Unsupported planning state action: {action!r}")
