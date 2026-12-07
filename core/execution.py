"""Execution context, operation receipts, exception mapping, and response grounding."""

from __future__ import annotations

import contextvars
import hashlib
import json
import time as time_mod
from dataclasses import dataclass, field
from typing import Any, Callable
from uuid import uuid4

from core.errors import ErrorCode

_CURRENT_OPERATION_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "current_operation_id",
    default=None,
)


def set_current_operation_id(op_id: str | None) -> contextvars.Token[str | None]:
    return _CURRENT_OPERATION_ID.set(op_id)


def reset_current_operation_id(token: contextvars.Token[str | None]) -> None:
    _CURRENT_OPERATION_ID.reset(token)


def get_current_operation_id() -> str | None:
    return _CURRENT_OPERATION_ID.get()


READ_ONLY_TOOLS = frozenset(
    {
        "get_task",
        "get_schedule",
        "get_current_datetime",
        "get_daily_statistics",
        "get_daily_report",
    }
)
MUTATION_TOOLS = frozenset(
    {
        "add_task",
        "update_task",
        "delete_task",
        "set_preferred_slot",
        "remove_preferred_slot",
        "create_schedule",
    }
)


@dataclass
class ExecutionReceipt:
    tool_name: str
    tool_call_id: str
    operation_id: str
    is_mutation: bool
    success: bool
    changed: bool
    code: str
    message: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class TurnExecution:
    turn_id: str
    user_input: str
    started_monotonic: float = field(default_factory=time_mod.monotonic)
    iterations: int = 0
    tool_calls_count: int = 0
    correction_count: int = 0
    retry_count: int = 0
    receipts: list[ExecutionReceipt] = field(default_factory=list)
    seen_call_keys: dict[str, str] = field(default_factory=dict)

    def make_operation_id(
        self,
        tool_name: str,
        args: dict[str, Any],
        ordinal: int,
    ) -> str:
        """Compute a deterministic operation ID tied to turn_id + canonical call."""
        canonical = json.dumps(
            {"tool": tool_name, "args": args},
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        fingerprint = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
        if fingerprint in self.seen_call_keys:
            return self.seen_call_keys[fingerprint]
        op_id = f"{self.turn_id}:{ordinal}:{fingerprint}"
        self.seen_call_keys[fingerprint] = op_id
        return op_id

    @property
    def successful_mutations(self) -> list[ExecutionReceipt]:
        return [
            r
            for r in self.receipts
            if r.is_mutation and r.success and r.changed
        ]

    @property
    def noop_mutations(self) -> list[ExecutionReceipt]:
        return [
            r
            for r in self.receipts
            if r.is_mutation and r.success and not r.changed
        ]

    @property
    def failed_mutations(self) -> list[ExecutionReceipt]:
        return [r for r in self.receipts if r.is_mutation and not r.success]


def is_tool_use_400(exc: Exception) -> tuple[bool, str]:
    """Detect Groq/OpenAI 400 tool_use_failed without exposing raw failed_generation."""
    status = getattr(exc, "status_code", None)
    body = getattr(exc, "body", None)
    text = str(exc).lower()
    is_400 = status == 400 or "400" in text or "tool_use_failed" in text or "tool call validation failed" in text
    if not is_400:
        return False, ""

    # Extract safe diagnostic hints without returning raw failed_generation executable payload
    hint = "The previous tool call had invalid JSON or mismatched tool schema."
    if isinstance(body, dict):
        err = body.get("error", {}) if isinstance(body.get("error"), dict) else {}
        code = str(err.get("code", "")).lower()
        msg = str(err.get("message", ""))
        if "tool_use_failed" in code or "tool" in msg.lower():
            hint = (
                "The tool call was rejected by schema validation. "
                "Use only allowed tool names with primitive string/integer arguments matching the exact schema."
            )
    return True, hint


def classify_model_exception(exc: Exception) -> tuple[ErrorCode, str, bool]:
    """Classify provider exceptions into (ErrorCode, safe_user_message, retryable)."""
    if isinstance(exc, ValueError) and "GROQ_API_KEY" in str(exc):
        return (
            ErrorCode.AUTH_ERROR,
            "GROQ_API_KEY is missing or invalid. Configure your API key in .env and try again.",
            False,
        )

    status = getattr(exc, "status_code", None)
    name = type(exc).__name__.lower()
    text = str(exc).lower()

    if status in (401, 403) or "authentication" in name or "api_key" in text or "unauthorized" in text:
        return (
            ErrorCode.AUTH_ERROR,
            "Authentication with the model provider failed. Check your GROQ_API_KEY.",
            False,
        )

    if status == 429 or "ratelimit" in name or "rate limit" in text:
        return (
            ErrorCode.RATE_LIMIT,
            "The model provider rate limit was reached. Please wait a moment and retry.",
            True,
        )

    if (
        status in (500, 502, 503, 504)
        or "timeout" in name
        or "connection" in name
        or "timed out" in text
        or "connection" in text
    ):
        return (
            ErrorCode.API_CONNECTION_ERROR,
            "Could not reach the model provider in time. You can safely retry.",
            True,
        )

    is_400, _ = is_tool_use_400(exc)
    if is_400 or status == 400:
        return (
            ErrorCode.TOOL_SCHEMA_ERROR,
            "The model produced an invalid tool request format. Please rephrase or retry.",
            False,
        )

    return (
        ErrorCode.INTERNAL_ERROR,
        "An unexpected model error occurred.",
        False,
    )


def summarize_receipts(execution: TurnExecution) -> str:
    """Build a deterministic canonical user message from turn execution receipts."""
    parts: list[str] = []
    for r in execution.successful_mutations:
        parts.append(r.message)
    for r in execution.noop_mutations:
        parts.append(r.message)
    for r in execution.failed_mutations:
        parts.append(f"Could not complete {r.tool_name}: {r.message}")
    if not parts and execution.receipts:
        for r in execution.receipts:
            if not r.success:
                parts.append(r.message)
    return " ".join(parts).strip()


_UNVERIFIED_CLAIM_PHRASES = (
    "i have added",
    "i've added",
    "added your task",
    "task has been added",
    "i have updated",
    "i've updated",
    "i have deleted",
    "i've deleted",
    "deleted the task",
    "schedule has been created",
    "i have created your schedule",
    "i've created your schedule",
    "your schedule is confirmed",
    "schedule is now confirmed",
)


def compose_grounded_response(
    model_text: str | None,
    execution: TurnExecution,
) -> str:
    """Verify and ground the final response against actual execution receipts."""
    cleaned = (model_text or "").strip()
    succ_muts = execution.successful_mutations
    fail_muts = execution.failed_mutations

    # Partial failure or failed mutation after success: always disclose exact outcomes
    if succ_muts and fail_muts:
        return summarize_receipts(execution)

    # If mutations succeeded, verify the model reply doesn't contradict or omit them
    if succ_muts:
        if not cleaned:
            return summarize_receipts(execution)
        lowered = cleaned.lower()
        # Check if model hallucinated an error when all mutations succeeded
        if any(err_word in lowered for err_word in ("could not", "failed to", "unable to")) and not fail_muts:
            return summarize_receipts(execution)
        # Verify mutated task names appear in the response (prevents unrelated reply after mutation)
        for receipt in succ_muts:
            task_obj = receipt.data.get("task") if isinstance(receipt.data, dict) else None
            t_name = None
            if isinstance(task_obj, dict):
                t_name = task_obj.get("name")
            elif isinstance(receipt.data, dict):
                t_name = receipt.data.get("deleted_task_name")
            if isinstance(t_name, str) and t_name.strip():
                if t_name.strip().lower() not in lowered:
                    return summarize_receipts(execution)
        return cleaned

    if fail_muts and not cleaned:
        return summarize_receipts(execution)

    # No successful mutations happened in this turn: prevent false mutation claims!
    lowered = cleaned.lower()
    if any(phrase in lowered for phrase in _UNVERIFIED_CLAIM_PHRASES):
        if execution.receipts:
            summary = summarize_receipts(execution)
            if summary:
                return summary
        return (
            "No tasks or schedule changes were saved yet. "
            "Please provide any missing details (such as task duration or exact time) so I can save them."
        )

    return cleaned or "Done."


def default_sleep(seconds: float) -> None:
    time_mod.sleep(seconds)


SleepFn = Callable[[float], None]
