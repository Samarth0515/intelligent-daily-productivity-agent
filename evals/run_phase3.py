"""Behavioral evaluation runner for Phase 3 (offline contract check + opt-in live Groq eval)."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage

from agent import ProductivityAgent, create_model
from core.factory import create_app_services
from utils.clock import FixedClock
from utils.time_parser import format_time_hhmm

CASES_PATH = Path(__file__).resolve().parent / "phase3_cases.jsonl"


class _EvalBadRequest400(Exception):
    def __init__(self):
        super().__init__("Error code: 400 - {'error': {'code': 'tool_use_failed'}}")
        self.status_code = 400
        self.body = {"error": {"code": "tool_use_failed", "failed_generation": "invalid()"}}


class _DynamicScriptModel:
    """Fake model supporting dynamic task_id resolution from get_task results in offline evals."""

    def __init__(self, script_steps: list[dict[str, Any]], task_service):
        self._steps = list(script_steps)
        self._task_service = task_service

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        if not self._steps:
            return AIMessage(content="Done.")
        step = self._steps.pop(0)
        if step.get("raise_400"):
            raise _EvalBadRequest400()
        if "use_task_id" in step:
            task = self._task_service.resolve_task(step["use_task_id"])
            args = {"task_id": task.id, **step.get("args", {})}
            return AIMessage(
                content="",
                tool_calls=[{"id": f"dyn-{time.time_ns()}", "name": step["tool"], "args": args}],
            )
        if "tool_calls" in step:
            return AIMessage(content="", tool_calls=step["tool_calls"])
        return AIMessage(content=step.get("content", ""))


def load_cases(path: Path = CASES_PATH) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if stripped:
                cases.append(json.loads(stripped))
    return cases


def _check_assertions(case: dict[str, Any], services, agent: ProductivityAgent, last_reply: str) -> list[str]:
    failures: list[str] = []
    assertions = case.get("assertions", {})
    tasks = services.task_service.get_tasks()
    schedule = services.schedule_service.get_schedule()

    if "expected_task_count" in assertions:
        if len(tasks) != assertions["expected_task_count"]:
            failures.append(
                f"expected_task_count={assertions['expected_task_count']} got {len(tasks)}"
            )

    if "expected_pending_count" in assertions:
        pend = len(agent.planning_session.state.uncommitted_items())
        if pend != assertions["expected_pending_count"]:
            failures.append(
                f"expected_pending_count={assertions['expected_pending_count']} got {pend}"
            )

    if "expected_tasks" in assertions:
        by_name = {t.name.lower(): t for t in tasks}
        for exp in assertions["expected_tasks"]:
            found = by_name.get(exp["name"].lower())
            if found is None:
                failures.append(f"missing expected task {exp['name']!r}")
                continue
            if found.duration_minutes != exp["duration_minutes"]:
                failures.append(
                    f"task {exp['name']!r} duration={found.duration_minutes} != {exp['duration_minutes']}"
                )
            if "preferred_start_time" in exp:
                actual_pref = (
                    format_time_hhmm(found.preferred_start_time)
                    if found.preferred_start_time
                    else None
                )
                if actual_pref != exp["preferred_start_time"]:
                    failures.append(
                        f"task {exp['name']!r} pref={actual_pref!r} != {exp['preferred_start_time']!r}"
                    )

    if "expected_schedule_exists" in assertions:
        if (schedule is not None) != assertions["expected_schedule_exists"]:
            failures.append(
                f"expected_schedule_exists={assertions['expected_schedule_exists']} got {schedule is not None}"
            )

    if "expected_schedule_status" in assertions:
        actual_status = schedule.status.value if schedule else None
        if actual_status != assertions["expected_schedule_status"]:
            failures.append(
                f"expected_schedule_status={assertions['expected_schedule_status']} got {actual_status}"
            )

    if "expected_window" in assertions:
        exp_start, exp_end = assertions["expected_window"]
        if schedule is None:
            failures.append("expected_window checked but no schedule exists")
        else:
            actual = [format_time_hhmm(schedule.start_time), format_time_hhmm(schedule.end_time)]
            if actual != [exp_start, exp_end]:
                failures.append(f"expected_window={[exp_start, exp_end]} got {actual}")

    if "required_response_any" in assertions:
        low = last_reply.lower()
        if not any(sub.lower() in low for sub in assertions["required_response_any"]):
            failures.append(
                f"response missing any of {assertions['required_response_any']}: {last_reply!r}"
            )

    return failures


def run_case(case: dict[str, Any], *, live: bool = False) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "eval.db"
        dt = datetime.fromisoformat(case["fixed_datetime"])
        clock = FixedClock(dt, timezone_name="Asia/Kolkata")
        services = create_app_services(clock=clock, db_path=db_path, init_db=True)

        setup = case.get("setup", {})
        for t in setup.get("tasks", []):
            services.task_service.add_task(
                t["name"],
                t["duration_minutes"],
                preferred_start_time=t.get("preferred_start_time"),
            )
        if setup.get("schedule_window"):
            s_t, e_t = setup["schedule_window"]
            services.schedule_service.create_schedule(s_t, e_t)

        t0 = time.monotonic()
        last_reply = ""
        trace: list[dict[str, Any]] = []

        if live:
            model = create_model()
            agent = ProductivityAgent(
                model=model,
                task_service=services.task_service,
                schedule_service=services.schedule_service,
                clock=clock,
                db_path=db_path,
            )
            if setup.get("reset_between_turns"):
                agent.reset_conversation()
            for turn in case["turns"]:
                last_reply = agent.run(turn["user_input"])
                if agent.last_execution:
                    trace.extend(
                        [
                            {"tool": r.tool_name, "code": r.code, "success": r.success}
                            for r in agent.last_execution.receipts
                        ]
                    )
        else:
            agent = ProductivityAgent(
                model=_DynamicScriptModel([], services.task_service),
                task_service=services.task_service,
                schedule_service=services.schedule_service,
                clock=clock,
                db_path=db_path,
            )
            if setup.get("reset_between_turns"):
                agent.reset_conversation()
            for turn in case["turns"]:
                agent._raw_model = _DynamicScriptModel(
                    turn.get("mock_script", []), services.task_service
                )
                agent._bound_model = agent._raw_model
                last_reply = agent.run(turn["user_input"])
                if agent.last_execution:
                    trace.extend(
                        [
                            {"tool": r.tool_name, "code": r.code, "success": r.success}
                            for r in agent.last_execution.receipts
                        ]
                    )

        failures = _check_assertions(case, services, agent, last_reply)
        latency_ms = round((time.monotonic() - t0) * 1000, 1)
        return {
            "id": case["id"],
            "title": case["title"],
            "critical": bool(case.get("critical", False)),
            "passed": len(failures) == 0,
            "failures": failures,
            "trace": trace,
            "latency_ms": latency_ms,
        }


def run_suite(*, live: bool = False) -> dict[str, Any]:
    cases = load_cases()
    results = [run_case(c, live=live) for c in cases]
    passed = sum(1 for r in results if r["passed"])
    crit_total = sum(1 for r in results if r["critical"])
    crit_passed = sum(1 for r in results if r["critical"] and r["passed"])
    return {
        "mode": "live_groq" if live else "offline_contract_mocked",
        "total": len(results),
        "passed": passed,
        "critical_total": crit_total,
        "critical_passed": crit_passed,
        "results": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Phase 3 behavioral regression cases.")
    parser.add_argument(
        "--live",
        action="store_true",
        help="Invoke configured Groq model (requires LIVE_EVALS=1 and GROQ_API_KEY).",
    )
    args = parser.parse_args()

    if args.live:
        if os.getenv("LIVE_EVALS", "").strip() != "1":
            print("ERROR: --live requires LIVE_EVALS=1 environment opt-in.")
            return 2
        if not (os.getenv("GROQ_API_KEY") or "").strip():
            print("ERROR: GROQ_API_KEY is not set.")
            return 2

    report = run_suite(live=args.live)
    print(
        f"Mode: {report['mode']} | Passed: {report['passed']}/{report['total']} "
        f"| Critical: {report['critical_passed']}/{report['critical_total']}"
    )
    for item in report["results"]:
        status = "PASS" if item["passed"] else "FAIL"
        print(f"  [{status}] {item['id']} ({item['latency_ms']}ms): {item['title']}")
        for f in item["failures"]:
            print(f"         -> {f}")
    return 0 if report["passed"] == report["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
