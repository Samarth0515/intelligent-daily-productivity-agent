"""Repository CRUD, ordering, relational consistency, and receipt replay tests."""

from __future__ import annotations

import sqlite3
from datetime import date, time

import pytest

from core.errors import IdempotencyConflictError
from database.connection import write_connection
from models.task import Task, TaskStatus
from repositories.receipt_repository import canonical_request_hash


def test_task_repository_crud_and_stable_order(app_services, fixed_clock):
    repo = app_services.task_repository
    t1 = Task(
        id="0001",
        name="DSA",
        duration_minutes=120,
        task_date=fixed_clock.today(),
        preferred_start_time=time(9, 0),
        created_at=fixed_clock.now_utc(),
        updated_at=fixed_clock.now_utc(),
    )
    t2 = Task(
        id="0002",
        name="Read book",
        duration_minutes=30,
        task_date=fixed_clock.today(),
        created_at=fixed_clock.now_utc(),
        updated_at=fixed_clock.now_utc(),
    )
    repo.create(t2)
    repo.create(t1)

    loaded = repo.get_by_date(fixed_clock.today())
    assert [t.id for t in loaded] == ["0001", "0002"]
    assert loaded[0].preferred_start_time == time(9, 0)
    assert loaded[1].preferred_start_time is None

    # TaskRepository.update must not mutate status/feedback
    t1_mod = Task.model_validate(
        {
            **t1.model_dump(),
            "name": "DSA Practice",
            "status": TaskStatus.COMPLETED,
        }
    )
    repo.update(t1_mod)
    reloaded = repo.get_by_id("0001")
    assert reloaded is not None
    assert reloaded.name == "DSA Practice"
    assert reloaded.status == TaskStatus.PENDING


def test_receipt_replay_and_hash_collision(app_services, fixed_clock):
    receipts = app_services.receipt_repository
    h1 = canonical_request_hash({"op": "add_task", "name": "DSA"})
    h2 = canonical_request_hash({"op": "add_task", "name": "Gym"})

    with write_connection(app_services.task_repository.db_path) as conn:
        receipts.save_receipt(
            operation_id="op-1",
            operation_type="add_task",
            request_hash=h1,
            schedule_date=fixed_clock.today(),
            status="ok",
            result_dict={"task": {"name": "DSA"}},
            created_at=fixed_clock.now_utc(),
            connection=conn,
        )
        replayed = receipts.check_replay("op-1", h1, conn)
        assert replayed == {"task": {"name": "DSA"}}

        with pytest.raises(IdempotencyConflictError):
            receipts.check_replay("op-1", h2, conn)


def test_schedule_repository_fails_closed_on_relational_json_mismatch(
    app_services, fixed_clock
):
    app_services.task_service.add_task("DSA", 60)
    sched, _ = app_services.schedule_service.create_schedule("09:00", "12:00")
    db_path = app_services.schedule_repository.db_path

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("DROP TRIGGER IF EXISTS lock_schedules_update")
        conn.execute(
            "UPDATE schedules SET id = 'tampered-id' WHERE id = ?",
            (sched.id,),
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(ValueError, match="consistency mismatch"):
        app_services.schedule_repository.get_by_date(fixed_clock.today())
