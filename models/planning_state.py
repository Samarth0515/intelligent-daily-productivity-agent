"""Session-scoped structured working memory for multi-turn task and window collection."""

from __future__ import annotations

from datetime import date, time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from utils.time_parser import (
    format_time_hhmm,
    is_ambiguous_bare_hour,
    is_vague_time_expression,
    parse_time,
    validate_duration_minutes,
)


class PendingTaskItem(BaseModel):
    """Uncommitted or recently committed working-memory task reference."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    pending_ref: str
    name: str = Field(min_length=1, max_length=200)
    duration_minutes: int | None = None
    preferred_start_time: time | None = None
    preference_raw: str | None = None
    preference_ambiguous: bool = False
    ambiguity_reason: str | None = None
    committed_task_id: str | None = None

    @field_validator("duration_minutes", mode="before")
    @classmethod
    def _validate_duration(cls, value: Any) -> int | None:
        if value is None:
            return None
        return validate_duration_minutes(value)

    @property
    def missing_fields(self) -> list[str]:
        missing: list[str] = []
        if self.duration_minutes is None:
            missing.append("duration_minutes")
        if self.preference_ambiguous:
            missing.append("preferred_start_time")
        return missing

    @property
    def is_ready(self) -> bool:
        return (
            self.committed_task_id is None
            and self.duration_minutes is not None
            and not self.preference_ambiguous
        )


class PlanningState(BaseModel):
    """Bounded session working memory, distinct from canonical SQLite persistence."""

    model_config = ConfigDict(extra="forbid")

    local_date: date
    pending_tasks: list[PendingTaskItem] = Field(default_factory=list)
    window_start: time | None = None
    window_end: time | None = None
    latest_schedule_id: str | None = None
    last_outcome: dict[str, Any] | None = None
    next_pending_seq: int = 1
    max_pending_items: int = 25

    def reset_for_new_conversation(self, current_date: date) -> None:
        self.local_date = current_date
        self.pending_tasks = []
        self.window_start = None
        self.window_end = None
        self.latest_schedule_id = None
        self.last_outcome = None
        self.next_pending_seq = 1

    def check_day_rollover(self, current_date: date) -> bool:
        """Reset transient session context when local date advances."""
        if current_date != self.local_date:
            self.reset_for_new_conversation(current_date)
            return True
        return False

    def _find_pending(self, ref_or_name: str) -> tuple[PendingTaskItem | None, list[PendingTaskItem]]:
        needle = ref_or_name.strip().lower()
        for item in self.pending_tasks:
            if item.committed_task_id is None and item.pending_ref.lower() == needle:
                return item, [item]
        exact = [
            item
            for item in self.pending_tasks
            if item.committed_task_id is None and item.name.strip().lower() == needle
        ]
        if len(exact) == 1:
            return exact[0], exact
        if len(exact) > 1:
            return None, exact
        partial = [
            item
            for item in self.pending_tasks
            if item.committed_task_id is None and needle in item.name.strip().lower()
        ]
        if len(partial) == 1:
            return partial[0], partial
        return None, partial

    def _parse_preference_expression(
        self, raw_pref: str | None
    ) -> tuple[time | None, str | None, bool, str | None]:
        if raw_pref is None:
            return None, None, False, None
        cleaned = raw_pref.strip()
        if not cleaned or cleaned.lower() in {"none", "flexible", "any", "clear"}:
            return None, None, False, None
        if is_vague_time_expression(cleaned):
            return (
                None,
                cleaned,
                True,
                f"'{cleaned}' is vague; ask for an exact time (e.g., 21:00 or 9:00 PM).",
            )
        if is_ambiguous_bare_hour(cleaned):
            return (
                None,
                cleaned,
                True,
                f"'{cleaned}' could be AM or PM; ask whether they mean {cleaned}:00 AM or {cleaned}:00 PM.",
            )
        parsed = parse_time(cleaned)
        return parsed, cleaned, False, None

    def upsert_pending(
        self,
        *,
        pending_ref: str | None = None,
        name: str | None = None,
        duration_minutes: int | None = None,
        preferred_time_expr: str | None = None,
        clear_preference: bool = False,
    ) -> PendingTaskItem:
        target: PendingTaskItem | None = None
        if pending_ref:
            found, matches = self._find_pending(pending_ref)
            if found is None:
                if len(matches) > 1:
                    raise ValueError(
                        f"Multiple pending items match '{pending_ref}'. Clarify which one."
                    )
                raise ValueError(f"Unknown pending reference '{pending_ref}'.")
            target = found
        elif name:
            found, matches = self._find_pending(name)
            if len(matches) > 1:
                raise ValueError(
                    f"Multiple pending items match '{name}'. Specify pending_ref."
                )
            target = found

        if target is None:
            if not name or not name.strip():
                raise ValueError("Task name is required when creating a pending item.")
            uncommitted_count = sum(1 for t in self.pending_tasks if t.committed_task_id is None)
            if uncommitted_count >= self.max_pending_items:
                raise ValueError("Too many uncommitted pending tasks in session.")

            parsed_pref, raw_pref, is_ambig, ambig_reason = self._parse_preference_expression(
                preferred_time_expr
            )
            item = PendingTaskItem(
                pending_ref=f"pending-{self.next_pending_seq}",
                name=name.strip(),
                duration_minutes=duration_minutes,
                preferred_start_time=parsed_pref,
                preference_raw=raw_pref,
                preference_ambiguous=is_ambig,
                ambiguity_reason=ambig_reason,
            )
            self.next_pending_seq += 1
            self.pending_tasks.append(item)
            return item

        # Patch existing pending item; omitted fields remain unchanged.
        if name is not None and name.strip():
            target.name = name.strip()
        if duration_minutes is not None:
            target.duration_minutes = validate_duration_minutes(duration_minutes)
        if clear_preference:
            target.preferred_start_time = None
            target.preference_raw = None
            target.preference_ambiguous = False
            target.ambiguity_reason = None
        elif preferred_time_expr is not None:
            parsed_pref, raw_pref, is_ambig, ambig_reason = self._parse_preference_expression(
                preferred_time_expr
            )
            target.preferred_start_time = parsed_pref
            target.preference_raw = raw_pref
            target.preference_ambiguous = is_ambig
            target.ambiguity_reason = ambig_reason
        return target

    def cancel_pending(self, ref_or_name: str) -> PendingTaskItem:
        found, matches = self._find_pending(ref_or_name)
        if found is None:
            if len(matches) > 1:
                raise ValueError(
                    f"Multiple pending items match '{ref_or_name}'. Specify pending_ref."
                )
            raise ValueError(f"No uncommitted pending task matches '{ref_or_name}'.")
        self.pending_tasks = [
            item for item in self.pending_tasks if item.pending_ref != found.pending_ref
        ]
        return found

    def set_window(
        self,
        *,
        start_time_expr: str | None = None,
        end_time_expr: str | None = None,
    ) -> tuple[time | None, time | None]:
        new_start = self.window_start
        new_end = self.window_end
        if start_time_expr is not None and start_time_expr.strip():
            if is_vague_time_expression(start_time_expr) or is_ambiguous_bare_hour(start_time_expr):
                raise ValueError(
                    f"Window start '{start_time_expr}' needs an exact time with AM/PM or 24-hour HH:MM."
                )
            new_start = parse_time(start_time_expr)
        if end_time_expr is not None and end_time_expr.strip():
            if is_vague_time_expression(end_time_expr) or is_ambiguous_bare_hour(end_time_expr):
                raise ValueError(
                    f"Window end '{end_time_expr}' needs an exact time with AM/PM or 24-hour HH:MM."
                )
            new_end = parse_time(end_time_expr)
        if new_start is not None and new_end is not None and new_start >= new_end:
            raise ValueError("Available window end_time must be after start_time.")
        self.window_start = new_start
        self.window_end = new_end
        return self.window_start, self.window_end

    def uncommitted_items(self) -> list[PendingTaskItem]:
        return [item for item in self.pending_tasks if item.committed_task_id is None]

    def ready_items(self) -> list[PendingTaskItem]:
        return [item for item in self.pending_tasks if item.is_ready]

    def mark_committed(self, pending_ref: str, task_id: str) -> None:
        for item in self.pending_tasks:
            if item.pending_ref == pending_ref:
                item.committed_task_id = task_id
                return

    def prune_committed(self, keep_last: int = 10) -> None:
        uncommitted = [t for t in self.pending_tasks if t.committed_task_id is None]
        committed = [t for t in self.pending_tasks if t.committed_task_id is not None]
        self.pending_tasks = committed[-keep_last:] + uncommitted

    def to_prompt_context(self) -> str:
        """Render a compact, trusted application-generated state block."""
        lines = [
            f"Local Date: {self.local_date.isoformat()}",
            "Available Window (session): "
            f"start={format_time_hhmm(self.window_start) if self.window_start else 'unset'}, "
            f"end={format_time_hhmm(self.window_end) if self.window_end else 'unset'}",
        ]
        if self.latest_schedule_id:
            lines.append(f"Latest Reviewed/Draft Schedule ID: {self.latest_schedule_id}")
        uncommitted = self.uncommitted_items()
        if uncommitted:
            lines.append("Uncommitted Pending Tasks:")
            for item in uncommitted:
                dur = f"{item.duration_minutes}m" if item.duration_minutes else "MISSING"
                if item.preference_ambiguous:
                    pref = f"AMBIGUOUS({item.preference_raw})"
                elif item.preferred_start_time:
                    pref = format_time_hhmm(item.preferred_start_time)
                else:
                    pref = "flexible"
                lines.append(
                    f"- [{item.pending_ref}] name={item.name!r} duration={dur} pref={pref}"
                )
        else:
            lines.append("Uncommitted Pending Tasks: none")

        if self.last_outcome:
            lines.append(
                "Last Turn Outcome: "
                f"success={self.last_outcome.get('success')} "
                f"code={self.last_outcome.get('code')} "
                f"summary={self.last_outcome.get('message', '')!r}"
            )
        return "\n".join(lines)
