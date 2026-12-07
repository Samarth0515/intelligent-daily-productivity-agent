"""Phase 4 behavioral evaluation runner exercising real services with fake transport on temp DBs."""

from __future__ import annotations

import importlib
import json
import os
import sqlite3
import tempfile
import time as time_mod
from datetime import date, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from config import AutomationSettings
from core.errors import AutomationConfigError, ErrorCode, WorkerLeaseLostError
from core.factory import create_app_services, create_worker_runtime
from core.logging_utils import redact_text
from database.connection import initialize_database
from integrations.fake_mail import FakeMailTransport
from models.automation import AutomationEventState, OutboxState, WorkerStatus
from models.schedule import ScheduleStatus
from models.task import TaskStatus
from utils.clock import FixedClock

CASES_PATH = Path(__file__).resolve().parent / "phase4_cases.jsonl"
TZ = ZoneInfo("Asia/Kolkata")


def load_cases(path: Path = CASES_PATH) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if stripped:
                cases.append(json.loads(stripped))
    return cases


def _settings(db_path: Path) -> AutomationSettings:
    return AutomationSettings(
        database_path=db_path,
        timezone_name="Asia/Kolkata",
        automation_enabled=True,
        mail_transport="fake",
        gmail_account="agent@local.test",
        recipient_email="user@local.test",
        max_send_attempts=3,
        retry_backoff_base_seconds=30,
        retry_backoff_max_seconds=120,
    )


def _eval_r01(db_path: Path) -> None:
    clock = FixedClock(datetime(2026, 12, 3, 8, 0, tzinfo=TZ))
    services = create_app_services(clock=clock, db_path=db_path, automation_settings=_settings(db_path))
    services.task_service.add_task("DSA", 60, preferred_start_time="09:00")
    services.schedule_service.create_schedule("09:00", "18:00")
    assert services.automation_repository.get_day_by_date(clock.today()) is None
    assert services.mail_repository.list_for_date(clock.today()) == []


def _eval_r02(db_path: Path) -> None:
    clock = FixedClock(datetime(2026, 12, 3, 8, 0, tzinfo=TZ))
    services = create_app_services(clock=clock, db_path=db_path, automation_settings=_settings(db_path))
    services.task_service.add_task("DSA", 60, preferred_start_time="09:00")
    draft, _ = services.schedule_service.create_schedule("09:00", "18:00")
    c1, _ = services.schedule_service.confirm_schedule(draft.id, operation_id="op-r02", enroll_automation=True)
    c2, _ = services.schedule_service.confirm_schedule(draft.id, operation_id="op-r02", enroll_automation=True)
    assert c1.id == c2.id
    assert len(services.automation_repository.get_events_for_schedule(c1.id)) == 5


def _eval_r03_r04_r05_r07_r09_r10_and_boundary(db_path: Path) -> dict[str, bool]:
    clock = FixedClock(datetime(2026, 12, 3, 8, 30, tzinfo=TZ))
    cfg = _settings(db_path)
    services = create_app_services(clock=clock, db_path=db_path, automation_settings=cfg)
    fake = FakeMailTransport(clock=clock)
    worker = create_worker_runtime(settings=cfg, clock=clock, mail_transport=fake, init_db=False)

    t1 = services.task_service.add_task("DSA", 60, preferred_start_time="09:00").task
    t2 = services.task_service.add_task("Class", 60, preferred_start_time="10:00").task
    t3 = services.task_service.add_task("Gym", 60, preferred_start_time="18:00").task
    draft, _ = services.schedule_service.create_schedule("09:00", "22:00")
    confirmed, _ = services.schedule_service.confirm_schedule(draft.id, enroll_automation=True)

    results: dict[str, bool] = {}

    clock.advance_to(datetime(2026, 12, 3, 8, 45, tzinfo=TZ))
    worker.run_once()
    before_due_zero = len(fake.sent_messages) == 0

    clock.advance_to(datetime(2026, 12, 3, 8, 50, tzinfo=TZ))
    worker.run_once()
    r03_ok = (
        before_due_zero
        and len(fake.sent_messages) == 1
        and "Awaiting feedback on ended earlier tasks" not in fake.sent_messages[0].body_text
    )
    results["R03"] = r03_ok

    clock.advance_to(datetime(2026, 12, 3, 9, 0, tzinfo=TZ))
    worker.run_once()
    in_prog_ok = services.task_repository.get_by_id(t1.id).status == TaskStatus.IN_PROGRESS

    clock.advance_to(datetime(2026, 12, 3, 9, 50, tzinfo=TZ))
    worker.run_once()
    results["R05"] = (
        len(fake.sent_messages) == 2
        and "still in its scheduled window" in fake.sent_messages[1].body_text
        and "Awaiting feedback on ended earlier tasks" not in fake.sent_messages[1].body_text
    )

    clock.advance_to(datetime(2026, 12, 3, 10, 0, tzinfo=TZ))
    worker.run_once()
    awaiting_ok = services.task_repository.get_by_id(t1.id).status == TaskStatus.AWAITING_FEEDBACK

    clock.advance_to(datetime(2026, 12, 3, 17, 50, tzinfo=TZ))
    worker.run_once()
    results["R04"] = (
        len(fake.sent_messages) == 3
        and "Awaiting feedback on ended earlier tasks" in fake.sent_messages[2].body_text
        and "DSA" in fake.sent_messages[2].body_text
        and "Class" in fake.sent_messages[2].body_text
    )

    clock.advance_to(datetime(2026, 12, 3, 19, 0, tzinfo=TZ))
    worker.run_once()
    worker.run_once()
    ended_sched = services.schedule_service.get_schedule()
    results["R07"] = (
        len(fake.sent_messages) == 4
        and "Final Task Check-In" in fake.sent_messages[3].subject
        and ended_sched.status == ScheduleStatus.ENDED
    )

    tamper_blocked = False
    raw = sqlite3.connect(str(db_path))
    try:
        try:
            raw.execute("UPDATE tasks SET duration_minutes = 999 WHERE id = ?", (t1.id,))
        except sqlite3.IntegrityError:
            tamper_blocked = True
    finally:
        raw.close()
    results["R09"] = ended_sched.status == ScheduleStatus.ENDED and tamper_blocked
    results["R10"] = in_prog_ok and awaiting_ok and services.task_repository.get_by_id(t3.id).status == TaskStatus.AWAITING_FEEDBACK

    clock.advance_to(datetime(2026, 12, 3, 23, 59, tzinfo=TZ))
    worker.run_once()
    frozen_day = services.automation_repository.get_day_by_schedule_id(confirmed.id)
    freeze_blocked = False
    try:
        services.task_repository.update_status_and_feedback(
            t3.id, TaskStatus.COMPLETED, "Late", clock.now_utc()
        )
    except sqlite3.IntegrityError:
        freeze_blocked = True
    results["P4-BOUNDARY"] = (
        frozen_day.feature_level == cfg.feature_level
        and frozen_day.frozen_at is not None
        and freeze_blocked
        and "not active yet" in fake.sent_messages[0].body_text
    )
    return results


def _eval_r06(db_path: Path) -> None:
    clock = FixedClock(datetime(2026, 12, 3, 8, 54, tzinfo=TZ))
    cfg = _settings(db_path)
    services = create_app_services(clock=clock, db_path=db_path, automation_settings=cfg)
    fake = FakeMailTransport(clock=clock)
    worker = create_worker_runtime(settings=cfg, clock=clock, mail_transport=fake, init_db=False)
    services.task_service.add_task("Morning", 30, preferred_start_time="09:00")
    t2 = services.task_service.add_task("Noon", 30, preferred_start_time="12:00").task
    draft, _ = services.schedule_service.create_schedule("09:00", "18:00")
    confirmed, _ = services.schedule_service.confirm_schedule(draft.id, enroll_automation=True)
    worker.run_once()
    assert len(fake.sent_messages) == 1 and "6 minute(s)" in fake.sent_messages[0].body_text
    clock.advance_to(datetime(2026, 12, 3, 12, 5, tzinfo=TZ))
    worker.run_once()
    assert len(fake.sent_messages) == 1
    ev = next(
        e
        for e in services.automation_repository.get_events_for_schedule(confirmed.id)
        if e.task_id == t2.id and e.event_kind.value == "REMINDER"
    )
    assert ev.state == AutomationEventState.SKIPPED


def _eval_r08(db_path: Path) -> None:
    clock = FixedClock(datetime(2026, 12, 3, 8, 50, tzinfo=TZ))
    cfg = _settings(db_path)
    services = create_app_services(clock=clock, db_path=db_path, automation_settings=cfg)
    services.task_service.add_task("DSA", 60, preferred_start_time="09:00")
    draft, _ = services.schedule_service.create_schedule("09:00", "18:00")
    services.schedule_service.confirm_schedule(draft.id, enroll_automation=True)
    fake = FakeMailTransport(clock=clock)
    w1 = create_worker_runtime(settings=cfg, clock=clock, mail_transport=fake, init_db=False, owner_id="w1")
    w2 = create_worker_runtime(settings=cfg, clock=clock, mail_transport=fake, init_db=False, owner_id="w2")
    services.automation_repository.acquire_or_renew_lease("w1", clock.now_utc(), 45)
    try:
        w2.run_once()
        raise AssertionError("Expected WorkerLeaseLostError")
    except WorkerLeaseLostError:
        pass
    services.automation_repository.release_lease("w1", 1, clock.now_utc())
    w2.run_once()
    w2.release_lease()
    w1.run_once()
    assert len(fake.sent_messages) == 1


def _eval_r11(db_path: Path) -> None:
    clock = FixedClock(datetime(2026, 12, 3, 8, 50, tzinfo=TZ))
    cfg = _settings(db_path)
    services = create_app_services(clock=clock, db_path=db_path, automation_settings=cfg)
    services.task_service.add_task("DSA", 60, preferred_start_time="09:00")
    draft, _ = services.schedule_service.create_schedule("09:00", "18:00")
    confirmed, _ = services.schedule_service.confirm_schedule(draft.id, enroll_automation=True)
    fake = FakeMailTransport(clock=clock)
    worker = create_worker_runtime(settings=cfg, clock=clock, mail_transport=fake, init_db=False)
    fake.inject_fault("transient")
    assert worker.run_once().emails_retried == 1
    clock.advance_to(datetime(2026, 12, 3, 8, 51, tzinfo=TZ))
    fake.inject_fault("auth")
    assert worker.run_once().worker_status == WorkerStatus.AUTH_REQUIRED
    clock.advance_to(datetime(2026, 12, 3, 9, 1, tzinfo=TZ))
    assert worker.run_once().emails_skipped == 1
    assert services.mail_repository.list_for_schedule(confirmed.id)[0].state == OutboxState.SKIPPED


def _eval_r12_r13(db_path: Path) -> dict[str, bool]:
    clock = FixedClock(datetime(2026, 12, 3, 8, 50, tzinfo=TZ))
    cfg = _settings(db_path)
    services = create_app_services(clock=clock, db_path=db_path, automation_settings=cfg)
    services.task_service.add_task("DSA", 60, preferred_start_time="09:00")
    services.task_service.add_task("Read", 30, preferred_start_time="11:00")
    draft, _ = services.schedule_service.create_schedule("09:00", "18:00")
    confirmed, _ = services.schedule_service.confirm_schedule(draft.id, enroll_automation=True)
    fake = FakeMailTransport(clock=clock)
    worker = create_worker_runtime(settings=cfg, clock=clock, mail_transport=fake, init_db=False)

    fake.inject_fault("timeout_after_accept")
    worker.run_once()
    clock.advance_to(datetime(2026, 12, 3, 8, 51, tzinfo=TZ))
    res_rec = worker.run_once()
    out1 = services.mail_repository.list_for_schedule(confirmed.id)[0]
    r12_ok = (
        res_rec.reconciled_sent == 1
        and out1.state == OutboxState.SENT
        and len(fake.send_attempts) == 1
    )

    clock.advance_to(datetime(2026, 12, 3, 10, 50, tzinfo=TZ))
    fake.inject_fault("timeout_before_accept")
    worker.run_once()
    out2 = next(
        m for m in services.mail_repository.list_for_schedule(confirmed.id) if m.id != out1.id
    )
    clock.advance_to(datetime(2026, 12, 3, 10, 51, tzinfo=TZ))
    worker.run_once()
    still_unknown = services.mail_repository.get_by_id(out2.id).state == OutboxState.UNKNOWN
    services.outbox_service.operator_retry_unknown(out2.id, duplicate_risk_acknowledged=True)
    clock.advance_to(datetime(2026, 12, 3, 10, 52, tzinfo=TZ))
    worker.run_once()
    r13_ok = still_unknown and services.mail_repository.get_by_id(out2.id).state == OutboxState.SENT
    return {"R12": r12_ok, "R13": r13_ok}


def _eval_x01(db_path: Path) -> None:
    ver = initialize_database(db_path)
    assert ver >= 2
    conn = sqlite3.connect(str(db_path))
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "automation_days" in tables and "mail_outbox" in tables
        assert "daily_reports" not in tables and "report_versions" not in tables
    finally:
        conn.close()


def _eval_x03() -> None:
    prev = os.environ.pop("GROQ_API_KEY", None)
    try:
        for mod in ("config", "worker", "core.worker_runtime", "integrations.gmail_auth", "integrations.gmail_client"):
            importlib.import_module(mod)
    finally:
        if prev is not None:
            os.environ["GROQ_API_KEY"] = prev


def _eval_x05() -> None:
    env_example = Path(__file__).resolve().parents[1] / ".env.example"
    txt = env_example.read_text(encoding="utf-8")
    assert "gsk_" not in txt and "ya29." not in txt
    assert "[REDACTED_KEY]" in redact_text("token=gsk_example_secret_123456")


def _eval_x06(db_path: Path) -> None:
    clock = FixedClock(datetime(2026, 12, 3, 8, 50, tzinfo=TZ))
    cfg_fake = _settings(db_path)
    services = create_app_services(clock=clock, db_path=db_path, automation_settings=cfg_fake)
    services.task_service.add_task("DSA", 60, preferred_start_time="09:00")
    draft, _ = services.schedule_service.create_schedule("09:00", "18:00")
    services.schedule_service.confirm_schedule(draft.id, enroll_automation=True)
    fake = FakeMailTransport(clock=clock)
    w_fake = create_worker_runtime(settings=cfg_fake, clock=clock, mail_transport=fake, init_db=False)
    fake.inject_fault("transient")
    w_fake.run_once()
    w_fake.release_lease()

    cfg_gmail = AutomationSettings(
        database_path=db_path,
        timezone_name="Asia/Kolkata",
        automation_enabled=True,
        mail_transport="gmail",
        gmail_account="agent@example.com",
        recipient_email="user@example.com",
    )
    fake_g = FakeMailTransport(clock=clock)
    fake_g.transport_mode = "gmail"
    w_g = create_worker_runtime(settings=cfg_gmail, clock=clock, mail_transport=fake_g, init_db=False)
    clock.advance_to(datetime(2026, 12, 3, 8, 55, tzinfo=TZ))
    res = w_g.run_once()
    assert res.last_error_code == ErrorCode.AUTOMATION_CONFIG_ERROR.value


def run_eval() -> int:
    cases = load_cases()
    results_map: dict[str, tuple[bool, str, float]] = {}

    with tempfile.TemporaryDirectory() as tmpdir:
        base = Path(tmpdir)

        def _measure(cid: str, fn):
            t0 = time_mod.perf_counter()
            try:
                fn()
                results_map[cid] = (True, "", (time_mod.perf_counter() - t0) * 1000)
            except Exception as exc:
                results_map[cid] = (False, str(exc), (time_mod.perf_counter() - t0) * 1000)

        _measure("R01", lambda: _eval_r01(base / "r01.db"))
        _measure("R02", lambda: _eval_r02(base / "r02.db"))

        t0 = time_mod.perf_counter()
        try:
            bundle = _eval_r03_r04_r05_r07_r09_r10_and_boundary(base / "bundle.db")
            dur = (time_mod.perf_counter() - t0) * 1000
            for cid, ok in bundle.items():
                results_map[cid] = (ok, "" if ok else "assertion failed", dur)
        except Exception as exc:
            dur = (time_mod.perf_counter() - t0) * 1000
            for cid in ("R03", "R04", "R05", "R07", "R09", "R10", "P4-BOUNDARY"):
                results_map[cid] = (False, str(exc), dur)

        _measure("R06", lambda: _eval_r06(base / "r06.db"))
        _measure("R08", lambda: _eval_r08(base / "r08.db"))
        _measure("R11", lambda: _eval_r11(base / "r11.db"))

        t0 = time_mod.perf_counter()
        try:
            r12_13 = _eval_r12_r13(base / "r12_13.db")
            dur = (time_mod.perf_counter() - t0) * 1000
            for cid, ok in r12_13.items():
                results_map[cid] = (ok, "" if ok else "assertion failed", dur)
        except Exception as exc:
            dur = (time_mod.perf_counter() - t0) * 1000
            results_map["R12"] = (False, str(exc), dur)
            results_map["R13"] = (False, str(exc), dur)

        _measure("X01", lambda: _eval_x01(base / "x01.db"))
        _measure("X03", _eval_x03)
        _measure("X05", _eval_x05)
        _measure("X06", lambda: _eval_x06(base / "x06.db"))

    passed = 0
    critical_passed = 0
    critical_total = 0
    lines: list[str] = []
    for case in cases:
        cid = case["id"]
        is_crit = bool(case.get("critical", False))
        if is_crit:
            critical_total += 1
        ok, err, ms = results_map.get(cid, (False, "not executed", 0.0))
        if ok:
            passed += 1
            if is_crit:
                critical_passed += 1
            lines.append(f"  [PASS] {cid} ({ms:.1f}ms): {case['title']}")
        else:
            lines.append(f"  [FAIL] {cid} ({ms:.1f}ms): {case['title']} -> {err}")

    print(
        f"Mode: phase4_offline_fake_transport | Passed: {passed}/{len(cases)} | "
        f"Critical: {critical_passed}/{critical_total}"
    )
    for line in lines:
        print(line)
    print("Note: R14-R16 (inbound reply parsing) are deferred to Phase 5; live Gmail OAuth/send is opt-in only (NOT RUN).")
    return 0 if passed == len(cases) else 1


if __name__ == "__main__":
    raise SystemExit(run_eval())
