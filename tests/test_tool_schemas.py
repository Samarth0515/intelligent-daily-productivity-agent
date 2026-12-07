"""Tests verifying LangChain/Groq-compatible tool JSON schemas and strict input validation."""

from __future__ import annotations

import pytest
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import ValidationError as PydanticValidationError

from agent import ProductivityAgent
from models.tool_inputs import AddTaskInput, CreateScheduleInput, UpdateTaskInput


def _walk_schema_nodes(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk_schema_nodes(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_schema_nodes(item)


def test_registered_tools_produce_provider_compatible_schemas(app_services, fixed_clock):
    agent = ProductivityAgent(
        task_service=app_services.task_service,
        schedule_service=app_services.schedule_service,
        clock=fixed_clock,
    )
    tool_names = set(agent.tool_registry.keys())
    assert {
        "add_task",
        "get_task",
        "update_task",
        "delete_task",
        "set_preferred_slot",
        "remove_preferred_slot",
        "create_schedule",
        "get_schedule",
        "get_current_datetime",
        "update_planning_state",
        "get_daily_statistics",
        "get_daily_report",
    } == tool_names

    for tool_obj in agent.tools:
        schema = convert_to_openai_tool(tool_obj)
        params = schema["function"]["parameters"]
        assert params["type"] == "object"
        for sub in _walk_schema_nodes(params):
            assert sub.get("format") != "time", f"Incompatible time format in {tool_obj.name}"
            assert "anyOf" not in sub, f"Unsupported union anyOf in {tool_obj.name}"
            assert sub.get("type") != "array", f"Unexpected array field in {tool_obj.name}"

    create_params = convert_to_openai_tool(agent.tool_registry["create_schedule"])[
        "function"
    ]["parameters"]["properties"]
    assert set(create_params.keys()) == {"start_time", "end_time"}
    assert "preferred_slots" not in create_params


def test_tool_input_models_forbid_extra_fields_and_invalid_types():
    with pytest.raises(PydanticValidationError):
        AddTaskInput(name="DSA", duration_minutes=60, extra_field="bad")  # type: ignore[call-arg]

    with pytest.raises(PydanticValidationError):
        AddTaskInput(name="DSA", duration_minutes=True)  # type: ignore[arg-type]

    with pytest.raises(PydanticValidationError):
        CreateScheduleInput(start_time="09:00", end_time="17:00", preferred_slots=[])  # type: ignore[call-arg]

    with pytest.raises(PydanticValidationError):
        UpdateTaskInput(task_id="abc", status="completed")  # type: ignore[call-arg]
