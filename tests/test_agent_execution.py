"""Orchestration loop tests: tool recovery, retries, receipts, grounding, and history bounds."""

from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from agent import ProductivityAgent
from tests.conftest import ScriptedFakeModel


class FakeBadRequest400(Exception):
    def __init__(self):
        super().__init__("Error code: 400 - {'error': {'code': 'tool_use_failed'}}")
        self.status_code = 400
        self.body = {
            "error": {
                "code": "tool_use_failed",
                "failed_generation": "add_task(name='DROP TABLE tasks', duration_minutes='bad')",
            }
        }


class FakeRateLimit429(Exception):
    def __init__(self):
        super().__init__("Rate limit reached")
        self.status_code = 429


class FakeAuth401(Exception):
    def __init__(self):
        super().__init__("Invalid API key gsk_secret_1234567890")
        self.status_code = 401


def test_groq_400_recovery_and_exhaustion(app_services, fixed_clock):
    # Recovery within budget succeeds without executing failed_generation
    fake = ScriptedFakeModel(
        [
            FakeBadRequest400(),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call-1",
                        "name": "add_task",
                        "args": {"name": "Read book", "duration_minutes": 30},
                    }
                ],
            ),
            AIMessage(content="Added Read book (30 min)."),
        ]
    )
    agent = ProductivityAgent(
        model=fake,
        task_service=app_services.task_service,
        schedule_service=app_services.schedule_service,
        clock=fixed_clock,
    )
    reply = agent.run("Add Read book 30m")
    assert "Read book" in reply
    assert len(app_services.task_service.get_tasks()) == 1
    assert agent.last_execution.correction_count == 1

    # Exhausting correction budget returns safe message with no DB writes
    fake_exhaust = ScriptedFakeModel(
        [FakeBadRequest400(), FakeBadRequest400(), FakeBadRequest400()]
    )
    agent2 = ProductivityAgent(
        model=fake_exhaust,
        task_service=app_services.task_service,
        schedule_service=app_services.schedule_service,
        clock=fixed_clock,
        max_corrections=2,
    )
    reply2 = agent2.run("Add something")
    assert "valid tool call" in reply2.lower()
    assert "failed_generation" not in reply2
    assert len(app_services.task_service.get_tasks()) == 1


def test_transient_retry_with_injected_sleep_and_auth_error(app_services, fixed_clock):
    sleeps: list[float] = []
    fake = ScriptedFakeModel(
        [
            FakeRateLimit429(),
            AIMessage(content="Everything looks good."),
        ]
    )
    agent = ProductivityAgent(
        model=fake,
        task_service=app_services.task_service,
        schedule_service=app_services.schedule_service,
        clock=fixed_clock,
        sleep_fn=sleeps.append,
    )
    reply = agent.run("Hello")
    assert reply == "Everything looks good."
    assert len(sleeps) == 1

    # Auth error never retries and never leaks key
    sleeps_auth: list[float] = []
    fake_auth = ScriptedFakeModel([FakeAuth401()])
    agent_auth = ProductivityAgent(
        model=fake_auth,
        task_service=app_services.task_service,
        schedule_service=app_services.schedule_service,
        clock=fixed_clock,
        sleep_fn=sleeps_auth.append,
    )
    reply_auth = agent_auth.run("Hello")
    assert "Authentication" in reply_auth
    assert "gsk_" not in reply_auth
    assert sleeps_auth == []


def test_duplicate_call_in_turn_and_safe_retry_idempotency(app_services, fixed_clock):
    # Same exact add_task call repeated in one turn or retried with same turn_id writes ONCE
    fake = ScriptedFakeModel(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "c1",
                        "name": "add_task",
                        "args": {"name": "Learn LangChain", "duration_minutes": 120},
                    },
                    {
                        "id": "c2",
                        "name": "add_task",
                        "args": {"name": "Learn LangChain", "duration_minutes": 120},
                    },
                ],
            ),
            AIMessage(content="I added Learn LangChain for 120 minutes."),
        ]
    )
    agent = ProductivityAgent(
        model=fake,
        task_service=app_services.task_service,
        schedule_service=app_services.schedule_service,
        clock=fixed_clock,
    )
    reply = agent.run("Add Learn LangChain 2h", turn_id="turn-fixed-1")
    assert "Learn LangChain" in reply
    assert len(app_services.task_service.get_tasks()) == 1

    # Simulated safe retry with SAME turn_id reuses receipt, zero duplicate task!
    fake_retry = ScriptedFakeModel(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "c3",
                        "name": "add_task",
                        "args": {"name": "Learn LangChain", "duration_minutes": 120},
                    }
                ],
            ),
            AIMessage(content="Added Learn LangChain."),
        ]
    )
    agent_retry = ProductivityAgent(
        model=fake_retry,
        task_service=app_services.task_service,
        schedule_service=app_services.schedule_service,
        clock=fixed_clock,
    )
    agent_retry.run("Add Learn LangChain 2h", turn_id="turn-fixed-1")
    assert len(app_services.task_service.get_tasks()) == 1


def test_grounding_unrelated_reply_after_mutation_and_partial_failure(app_services, fixed_clock):
    # Tool succeeds for Learn LangChain, model gives unrelated reply -> grounded from receipt!
    fake = ScriptedFakeModel(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "c1",
                        "name": "add_task",
                        "args": {"name": "Learn LangChain", "duration_minutes": 120},
                    }
                ],
            ),
            AIMessage(content="Sure, let me know how long Gym takes."),
        ]
    )
    agent = ProductivityAgent(
        model=fake,
        task_service=app_services.task_service,
        schedule_service=app_services.schedule_service,
        clock=fixed_clock,
    )
    reply = agent.run("Add Learn LangChain 2h")
    assert "Learn LangChain" in reply

    # Model claims it added a task with NO tool calls -> suppressed!
    fake_hallucinated = ScriptedFakeModel(
        [AIMessage(content="I have added Gym to your tasks.")]
    )
    agent2 = ProductivityAgent(
        model=fake_hallucinated,
        task_service=app_services.task_service,
        schedule_service=app_services.schedule_service,
        clock=fixed_clock,
    )
    reply2 = agent2.run("Add Gym")
    assert "No tasks or schedule changes were saved" in reply2


def test_unknown_tool_malformed_ids_iteration_limit_and_why(app_services, fixed_clock):
    fake = ScriptedFakeModel(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {"id": "c1", "name": "confirm_schedule", "args": {}},
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {"id": "c2", "name": "create_schedule", "args": {}},
                ],
            ),
            AIMessage(content="Please specify your available time window."),
        ]
    )
    agent = ProductivityAgent(
        model=fake,
        task_service=app_services.task_service,
        schedule_service=app_services.schedule_service,
        clock=fixed_clock,
    )
    reply = agent.run("Create schedule")
    assert "window" in reply.lower()

    # Follow-up "why?" reports last failure without repeating mutation
    why_reply = agent.run("why?")
    assert "MISSING_INFORMATION" in why_reply

    # Matching ToolMessages invariant even on error + iteration limit
    tool_msgs = [m for m in agent.messages if isinstance(m, ToolMessage)]
    assert len(tool_msgs) == 2

    # Iteration limit closes turn cleanly
    loop_model = ScriptedFakeModel(
        [
            AIMessage(content="", tool_calls=[{"id": f"c{i}", "name": "get_task", "args": {}}])
            for i in range(5)
        ]
    )
    agent_limit = ProductivityAgent(
        model=loop_model,
        task_service=app_services.task_service,
        schedule_service=app_services.schedule_service,
        clock=fixed_clock,
        max_iterations=2,
    )
    lim_reply = agent_limit.run("Check tasks")
    assert "step limit" in lim_reply.lower()


def test_bounded_history_preserves_system_and_tool_groups(app_services, fixed_clock):
    fake = ScriptedFakeModel(
        [AIMessage(content=f"Reply {i}") for i in range(6)]
    )
    agent = ProductivityAgent(
        model=fake,
        task_service=app_services.task_service,
        schedule_service=app_services.schedule_service,
        clock=fixed_clock,
        max_history_turns=2,
    )
    for i in range(5):
        agent.run(f"Turn {i}")
    agent._trim_history()
    # SystemMessage + at most 2 complete turns (4 messages)
    assert len(agent.messages) <= 5
    assert agent.messages[0].type == "system"
