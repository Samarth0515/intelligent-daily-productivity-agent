"""Pure deterministic scheduling engine with preferred-first reservation and bounded gap packing."""

from __future__ import annotations

from datetime import time

from core.errors import (
    AllocationLimitError,
    InsufficientTimeError,
    MissingInformationError,
    NoContiguousSlotError,
    OutOfWindowError,
    SchedulingConflictError,
    ValidationError,
)
from models.schedule import PreferredSlot, ScheduleRequest, ScheduledTask
from models.task import Task
from utils.time_parser import format_time_hhmm


def build_preferred_slots_from_tasks(tasks: list[Task]) -> list[PreferredSlot]:
    """Derive canonical preferred slots exclusively from persisted task fields."""
    return [
        PreferredSlot(task_id=task.id, start_time=task.preferred_start_time)
        for task in tasks
        if task.preferred_start_time is not None
    ]


class SchedulingEngine:
    def __init__(self, *, max_search_states: int = 50_000):
        self.max_search_states = max_search_states

    @staticmethod
    def to_minutes(value: time) -> int:
        return value.hour * 60 + value.minute

    @staticmethod
    def to_time(minutes: int) -> time:
        hours, remaining_minutes = divmod(minutes, 60)
        return time(hour=hours, minute=remaining_minutes)

    @staticmethod
    def overlaps(
        start_a: int,
        end_a: int,
        start_b: int,
        end_b: int,
    ) -> bool:
        return start_a < end_b and start_b < end_a

    @staticmethod
    def overlap_minutes(
        start_a: int,
        end_a: int,
        start_b: int,
        end_b: int,
    ) -> int:
        return max(0, min(end_a, end_b) - max(start_a, start_b))

    def find_available_slot(
        self,
        occupied: list[tuple[int, int]],
        window_start: int,
        window_end: int,
        duration: int,
    ) -> int | None:
        cursor = window_start
        for start, end in sorted(occupied):
            if cursor + duration <= start:
                return cursor
            cursor = max(cursor, end)
        if cursor + duration <= window_end:
            return cursor
        return None

    def _build_free_gaps(
        self,
        occupied: list[tuple[int, int]],
        window_start: int,
        window_end: int,
    ) -> list[tuple[int, int]]:
        gaps: list[tuple[int, int]] = []
        cursor = window_start
        for start, end in sorted(occupied):
            if start > cursor:
                gaps.append((cursor, start))
            cursor = max(cursor, end)
        if cursor < window_end:
            gaps.append((cursor, window_end))
        return gaps

    def _first_fit_assign(
        self,
        flexible_tasks: list[Task],
        occupied: list[tuple[int, int]],
        window_start: int,
        window_end: int,
    ) -> list[ScheduledTask] | None:
        local_occupied = list(occupied)
        result: list[ScheduledTask] = []
        for task in flexible_tasks:
            slot_start = self.find_available_slot(
                occupied=local_occupied,
                window_start=window_start,
                window_end=window_end,
                duration=task.duration_minutes,
            )
            if slot_start is None:
                return None
            slot_end = slot_start + task.duration_minutes
            local_occupied.append((slot_start, slot_end))
            result.append(
                ScheduledTask(
                    task_id=task.id,
                    task_name=task.name,
                    start_time=self.to_time(slot_start),
                    end_time=self.to_time(slot_end),
                    duration_minutes=task.duration_minutes,
                    is_preferred=False,
                )
            )
        return result

    def _bounded_pack_assign(
        self,
        flexible_tasks: list[Task],
        gaps: list[tuple[int, int]],
        max_states: int,
    ) -> list[ScheduledTask]:
        if not flexible_tasks:
            return []

        indexed = list(enumerate(flexible_tasks))
        # Deterministic ordering: largest duration first, then original index & task ID
        ordered = sorted(
            indexed,
            key=lambda pair: (-pair[1].duration_minutes, pair[0], pair[1].id),
        )

        gap_caps = [end - start for start, end in gaps]
        assignments: list[list[tuple[int, Task]]] = [[] for _ in gaps]
        failed_states: set[tuple[int, tuple[int, ...]]] = set()
        states_explored = 0
        limit_hit = False

        def backtrack(idx: int) -> bool:
            nonlocal states_explored, limit_hit
            if idx == len(ordered):
                return True

            if states_explored >= max_states:
                limit_hit = True
                return False

            memo_key = (idx, tuple(sorted(gap_caps)))
            if memo_key in failed_states:
                return False

            states_explored += 1
            orig_idx, task = ordered[idx]
            dur = task.duration_minutes

            seen_caps_this_depth: set[int] = set()
            for gap_idx, cap in enumerate(gap_caps):
                if cap < dur or cap in seen_caps_this_depth:
                    continue
                seen_caps_this_depth.add(cap)

                gap_caps[gap_idx] -= dur
                assignments[gap_idx].append((orig_idx, task))

                if backtrack(idx + 1):
                    return True

                assignments[gap_idx].pop()
                gap_caps[gap_idx] += dur

                if limit_hit:
                    return False

            failed_states.add(memo_key)
            return False

        if not backtrack(0):
            if limit_hit:
                raise AllocationLimitError(
                    "Scheduling search reached its complexity limit before finding a valid slot assignment. "
                    "Try adjusting preferred times or widening your available window.",
                    details={"max_search_states": max_states, "states_explored": states_explored},
                )
            raise NoContiguousSlotError(
                "No contiguous time slot arrangement fits all flexible tasks around the current preferred slots. "
                "Try widening the available window or moving a preferred slot.",
                details={
                    "flexible_durations": [t.duration_minutes for t in flexible_tasks],
                    "free_gaps_minutes": [end - start for start, end in gaps],
                },
            )

        scheduled: list[ScheduledTask] = []
        for gap_idx, (gap_start, _gap_end) in enumerate(gaps):
            cursor = gap_start
            # Preserve original relative order within each gap
            for _orig_idx, task in sorted(assignments[gap_idx], key=lambda p: p[0]):
                end = cursor + task.duration_minutes
                scheduled.append(
                    ScheduledTask(
                        task_id=task.id,
                        task_name=task.name,
                        start_time=self.to_time(cursor),
                        end_time=self.to_time(end),
                        duration_minutes=task.duration_minutes,
                        is_preferred=False,
                    )
                )
                cursor = end
        return scheduled

    def _verify_postconditions(
        self,
        *,
        input_tasks: list[Task],
        preferred_slots: list[PreferredSlot],
        scheduled: list[ScheduledTask],
        window_start: int,
        window_end: int,
    ) -> None:
        if len(scheduled) != len(input_tasks):
            raise ValidationError("Internal scheduling invariant failed: task count mismatch.")

        input_by_id = {t.id: t for t in input_tasks}
        pref_by_id = {p.task_id: p.start_time for p in preferred_slots}
        seen: set[str] = set()
        prev_end: int | None = None

        for item in scheduled:
            if item.task_id in seen:
                raise ValidationError("Internal scheduling invariant failed: duplicate task.")
            seen.add(item.task_id)

            src = input_by_id.get(item.task_id)
            if src is None or src.name != item.task_name or src.duration_minutes != item.duration_minutes:
                raise ValidationError("Internal scheduling invariant failed: task metadata mismatch.")

            s = self.to_minutes(item.start_time)
            e = self.to_minutes(item.end_time)
            if s < window_start or e > window_end or (e - s) != item.duration_minutes:
                raise ValidationError("Internal scheduling invariant failed: bounds violated.")

            if prev_end is not None and s < prev_end:
                raise ValidationError("Internal scheduling invariant failed: overlap detected.")
            prev_end = e

            if item.task_id in pref_by_id:
                if not item.is_preferred or item.start_time != pref_by_id[item.task_id]:
                    raise ValidationError("Internal scheduling invariant failed: preference violated.")
            elif item.is_preferred:
                raise ValidationError("Internal scheduling invariant failed: unexpected preferred flag.")

        if seen != set(input_by_id.keys()):
            raise ValidationError("Internal scheduling invariant failed: missing task.")

    def allocate(
        self,
        tasks: list[Task],
        request: ScheduleRequest,
        *,
        max_search_states: int | None = None,
    ) -> list[ScheduledTask]:
        if not tasks:
            raise MissingInformationError(
                "No tasks are saved for today yet. Add at least one task before creating a schedule."
            )

        task_map: dict[str, Task] = {}
        for task in tasks:
            if task.id in task_map:
                raise ValidationError(f"Duplicate task ID encountered: {task.id}")
            task_map[task.id] = task

        window_start = self.to_minutes(request.start_time)
        window_end = self.to_minutes(request.end_time)
        available_minutes = window_end - window_start
        required_minutes = sum(task.duration_minutes for task in tasks)

        if required_minutes > available_minutes:
            raise InsufficientTimeError(
                f"Tasks require {required_minutes} minutes, "
                f"but only {available_minutes} minutes are available "
                f"({format_time_hhmm(request.start_time)}–{format_time_hhmm(request.end_time)}).",
                details={
                    "required_minutes": required_minutes,
                    "available_minutes": available_minutes,
                    "shortfall_minutes": required_minutes - available_minutes,
                },
            )

        # Sort preferred slots deterministically by start time then task ID
        sorted_prefs = sorted(
            request.preferred_slots,
            key=lambda pref: (self.to_minutes(pref.start_time), pref.task_id),
        )

        occupied_records: list[tuple[int, int, Task]] = []
        scheduled: list[ScheduledTask] = []
        allocated_ids: set[str] = set()

        for pref in sorted_prefs:
            task = task_map.get(pref.task_id)
            if task is None:
                raise ValidationError(
                    f"Preferred task '{pref.task_id}' was not found among today's tasks."
                )

            start = self.to_minutes(pref.start_time)
            end = start + task.duration_minutes

            if start < window_start or end > window_end:
                raise OutOfWindowError(
                    f"'{task.name}' ({format_time_hhmm(self.to_time(start))}–"
                    f"{format_time_hhmm(self.to_time(end))}) falls outside the available window "
                    f"({format_time_hhmm(request.start_time)}–{format_time_hhmm(request.end_time)}).",
                    details={
                        "task_id": task.id,
                        "task_name": task.name,
                        "task_start": format_time_hhmm(self.to_time(start)),
                        "task_end": format_time_hhmm(self.to_time(end)),
                        "window_start": format_time_hhmm(request.start_time),
                        "window_end": format_time_hhmm(request.end_time),
                    },
                )

            for occ_start, occ_end, occ_task in occupied_records:
                if self.overlaps(start, end, occ_start, occ_end):
                    ov_mins = self.overlap_minutes(start, end, occ_start, occ_end)
                    raise SchedulingConflictError(
                        f"Preferred slot for '{task.name}' "
                        f"({format_time_hhmm(self.to_time(start))}–{format_time_hhmm(self.to_time(end))}) "
                        f"overlaps '{occ_task.name}' "
                        f"({format_time_hhmm(self.to_time(occ_start))}–{format_time_hhmm(self.to_time(occ_end))}) "
                        f"by {ov_mins} minutes.",
                        details={
                            "task_a": task.name,
                            "task_a_id": task.id,
                            "task_a_range": f"{format_time_hhmm(self.to_time(start))}-{format_time_hhmm(self.to_time(end))}",
                            "task_b": occ_task.name,
                            "task_b_id": occ_task.id,
                            "task_b_range": f"{format_time_hhmm(self.to_time(occ_start))}-{format_time_hhmm(self.to_time(occ_end))}",
                            "overlap_minutes": ov_mins,
                        },
                    )

            scheduled.append(
                ScheduledTask(
                    task_id=task.id,
                    task_name=task.name,
                    start_time=self.to_time(start),
                    end_time=self.to_time(end),
                    duration_minutes=task.duration_minutes,
                    is_preferred=True,
                )
            )
            occupied_records.append((start, end, task))
            allocated_ids.add(task.id)

        flexible_tasks = [t for t in tasks if t.id not in allocated_ids]
        occupied_intervals = [(s, e) for s, e, _t in occupied_records]

        flexible_scheduled = self._first_fit_assign(
            flexible_tasks=flexible_tasks,
            occupied=occupied_intervals,
            window_start=window_start,
            window_end=window_end,
        )

        if flexible_scheduled is None:
            gaps = self._build_free_gaps(
                occupied=occupied_intervals,
                window_start=window_start,
                window_end=window_end,
            )
            budget = (
                self.max_search_states
                if max_search_states is None
                else max_search_states
            )
            flexible_scheduled = self._bounded_pack_assign(
                flexible_tasks=flexible_tasks,
                gaps=gaps,
                max_states=budget,
            )

        scheduled.extend(flexible_scheduled)
        ordered_result = sorted(
            scheduled,
            key=lambda item: (self.to_minutes(item.start_time), item.task_id),
        )

        self._verify_postconditions(
            input_tasks=tasks,
            preferred_slots=sorted_prefs,
            scheduled=ordered_result,
            window_start=window_start,
            window_end=window_end,
        )
        return ordered_result
