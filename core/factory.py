"""Shared application service factory for Streamlit UI, CLI, and integration tests."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from database.connection import initialize_database
from repositories.planning_repository import PlanningRepository
from repositories.receipt_repository import ReceiptRepository
from repositories.schedule_repository import ScheduleRepository
from repositories.task_repository import TaskRepository
from services.schedule_service import ScheduleService
from services.scheduling_engine import SchedulingEngine
from services.task_service import TaskService
from utils.clock import Clock, SystemClock


@dataclass(frozen=True)
class AppServices:
    clock: Clock
    task_repository: TaskRepository
    schedule_repository: ScheduleRepository
    planning_repository: PlanningRepository
    receipt_repository: ReceiptRepository
    task_service: TaskService
    schedule_service: ScheduleService


def create_app_services(
    *,
    clock: Clock | None = None,
    db_path: Path | str | None = None,
    init_db: bool = True,
) -> AppServices:
    effective_clock = clock or SystemClock()
    if init_db:
        initialize_database(db_path=db_path, clock=effective_clock)

    task_repo = TaskRepository(db_path=db_path)
    sched_repo = ScheduleRepository(db_path=db_path)
    plan_repo = PlanningRepository(db_path=db_path)
    receipt_repo = ReceiptRepository(db_path=db_path)
    engine = SchedulingEngine()

    task_service = TaskService(
        repository=task_repo,
        schedule_repository=sched_repo,
        planning_repository=plan_repo,
        receipt_repository=receipt_repo,
        engine=engine,
        clock=effective_clock,
        db_path=db_path,
    )
    schedule_service = ScheduleService(
        repository=sched_repo,
        engine=engine,
        task_repository=task_repo,
        planning_repository=plan_repo,
        receipt_repository=receipt_repo,
        clock=effective_clock,
        db_path=db_path,
    )

    return AppServices(
        clock=effective_clock,
        task_repository=task_repo,
        schedule_repository=sched_repo,
        planning_repository=plan_repo,
        receipt_repository=receipt_repo,
        task_service=task_service,
        schedule_service=schedule_service,
    )
