"""Deterministic productivity metrics and canonical meaningful digest calculation."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Iterable

from models.automation import AutomationDay, AutomationTaskSnapshot
from models.report import DailyReportMetrics, ReportTaskEntry
from models.schedule import Schedule
from models.task import Task, TaskStatus
from utils.time_parser import format_time_hms

_CONFIRMED_OUTCOME_STATUSES = frozenset(
    {
        TaskStatus.COMPLETED.value,
        TaskStatus.PARTIALLY_COMPLETED.value,
        TaskStatus.INCOMPLETE.value,
    }
)


def normalize_whitespace(text: str | None) -> str:
    if not text:
        return ""
    return " ".join(text.strip().split())


def normalize_digest_outcome(status: TaskStatus | str) -> str:
    """Collapse non-feedback lifecycle statuses into 'unconfirmed' so reminder transitions don't bump versions."""
    val = status.value if isinstance(status, TaskStatus) else str(status)
    if val in _CONFIRMED_OUTCOME_STATUSES:
        return val
    return "unconfirmed"


def compute_daily_metrics(
    *,
    day: AutomationDay,
    schedule: Schedule | None,
    task_snapshots: Iterable[AutomationTaskSnapshot],
    tasks_by_id: dict[str, Task],
) -> DailyReportMetrics:
    """Compute strictly deterministic daily metrics without LLM involvement or divide-by-zero."""
    ordered = sorted(task_snapshots, key=lambda s: (s.task_order, s.start_time_local, s.task_id))

    if schedule is not None:
        window_start_local = format_time_hms(schedule.start_time)[:5]
        window_end_local = format_time_hms(schedule.end_time)[:5]
        window_minutes = int(
            (
                datetime.combine(day.local_date, schedule.end_time)
                - datetime.combine(day.local_date, schedule.start_time)
            ).total_seconds()
            // 60
        )
        window_minutes = max(0, window_minutes)
    elif ordered:
        start_min = min(s.start_time_local for s in ordered)
        end_max = max(s.end_time_local for s in ordered)
        window_start_local = format_time_hms(start_min)[:5]
        window_end_local = format_time_hms(end_max)[:5]
        window_minutes = max(
            0,
            int(
                (
                    datetime.combine(day.local_date, end_max)
                    - datetime.combine(day.local_date, start_min)
                ).total_seconds()
                // 60
            ),
        )
    else:
        window_start_local = "00:00"
        window_end_local = "23:59"
        window_minutes = 0

    planned_count = len(ordered)
    planned_minutes = 0
    completed_count = 0
    partially_completed_count = 0
    incomplete_count = 0
    pending_count = 0
    in_window_count = 0
    awaiting_feedback_count = 0

    completed_planned_minutes = 0
    partially_completed_planned_minutes = 0
    incomplete_planned_minutes = 0
    unconfirmed_planned_minutes = 0

    entries: list[ReportTaskEntry] = []

    for snap in ordered:
        live_task = tasks_by_id.get(snap.task_id)
        status_val = (
            live_task.status.value
            if live_task is not None
            else TaskStatus.PENDING.value
        )
        feedback_note = (
            normalize_whitespace(live_task.feedback)
            if live_task is not None and live_task.feedback
            else None
        )
        dur = int(snap.duration_minutes)
        planned_minutes += dur

        if status_val == TaskStatus.COMPLETED.value:
            completed_count += 1
            completed_planned_minutes += dur
        elif status_val == TaskStatus.PARTIALLY_COMPLETED.value:
            partially_completed_count += 1
            partially_completed_planned_minutes += dur
        elif status_val == TaskStatus.INCOMPLETE.value:
            incomplete_count += 1
            incomplete_planned_minutes += dur
        elif status_val == TaskStatus.IN_PROGRESS.value:
            in_window_count += 1
            unconfirmed_planned_minutes += dur
        elif status_val == TaskStatus.AWAITING_FEEDBACK.value:
            awaiting_feedback_count += 1
            unconfirmed_planned_minutes += dur
        else:
            pending_count += 1
            unconfirmed_planned_minutes += dur

        entries.append(
            ReportTaskEntry(
                task_id=snap.task_id,
                task_order=snap.task_order,
                task_name=snap.task_name,
                start_time_local=format_time_hms(snap.start_time_local)[:5],
                end_time_local=format_time_hms(snap.end_time_local)[:5],
                duration_minutes=dur,
                is_preferred=bool(snap.is_preferred),
                status=status_val,
                feedback_note=feedback_note,
            )
        )

    confirmed_feedback_count = (
        completed_count + partially_completed_count + incomplete_count
    )
    unconfirmed_count = pending_count + in_window_count + awaiting_feedback_count
    remaining_not_fully_completed_count = planned_count - completed_count
    free_minutes = max(0, window_minutes - planned_minutes)

    if planned_count > 0:
        completion_rate_pct = f"{(completed_count / planned_count) * 100.0:.1f}%"
        confirmed_feedback_coverage_pct = (
            f"{(confirmed_feedback_count / planned_count) * 100.0:.1f}%"
        )
    else:
        completion_rate_pct = "0.0%"
        confirmed_feedback_coverage_pct = "0.0%"

    return DailyReportMetrics(
        schedule_id=day.schedule_id,
        local_date=day.local_date,
        timezone=day.timezone,
        window_start_local=window_start_local,
        window_end_local=window_end_local,
        window_minutes=window_minutes,
        free_minutes=free_minutes,
        planned_count=planned_count,
        planned_minutes=planned_minutes,
        completed_count=completed_count,
        partially_completed_count=partially_completed_count,
        incomplete_count=incomplete_count,
        unconfirmed_count=unconfirmed_count,
        pending_count=pending_count,
        in_window_count=in_window_count,
        awaiting_feedback_count=awaiting_feedback_count,
        confirmed_feedback_count=confirmed_feedback_count,
        confirmed_feedback_coverage_pct=confirmed_feedback_coverage_pct,
        completion_rate_pct=completion_rate_pct,
        remaining_not_fully_completed_count=remaining_not_fully_completed_count,
        completed_planned_minutes=completed_planned_minutes,
        partially_completed_planned_minutes=partially_completed_planned_minutes,
        incomplete_planned_minutes=incomplete_planned_minutes,
        unconfirmed_planned_minutes=unconfirmed_planned_minutes,
        task_entries=entries,
    )


def compute_meaningful_digest(metrics: DailyReportMetrics) -> str:
    """Compute canonical SHA-256 over substantive schedule & task-outcome facts only.

    Excludes timestamps, transport IDs, narrative wording, whitespace differences,
    and non-feedback scheduler lifecycle transitions (pending/in_progress/awaiting_feedback).
    """
    canonical_tasks = [
        {
            "task_order": entry.task_order,
            "task_id": entry.task_id,
            "task_name": normalize_whitespace(entry.task_name),
            "start_time_local": entry.start_time_local,
            "end_time_local": entry.end_time_local,
            "duration_minutes": entry.duration_minutes,
            "outcome": normalize_digest_outcome(entry.status),
            "feedback_note": normalize_whitespace(entry.feedback_note),
        }
        for entry in sorted(metrics.task_entries, key=lambda e: (e.task_order, e.task_id))
    ]
    payload = {
        "schedule_id": metrics.schedule_id,
        "local_date": metrics.local_date.isoformat(),
        "planned_count": metrics.planned_count,
        "planned_minutes": metrics.planned_minutes,
        "completed_count": metrics.completed_count,
        "partially_completed_count": metrics.partially_completed_count,
        "incomplete_count": metrics.incomplete_count,
        "unconfirmed_count": metrics.unconfirmed_count,
        "completed_planned_minutes": metrics.completed_planned_minutes,
        "completion_rate_pct": metrics.completion_rate_pct,
        "tasks": canonical_tasks,
    }
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()
