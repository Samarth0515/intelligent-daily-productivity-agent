"""Uniform JSON-safe tool and service result envelope."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from core.errors import AppError, ErrorCode


class ToolResult(BaseModel):
    """Canonical structured result returned by every tool boundary."""

    model_config = ConfigDict(extra="forbid")

    success: bool
    code: str
    message: str
    data: dict[str, Any] = Field(default_factory=dict)
    details: dict[str, Any] = Field(default_factory=dict)
    retryable: bool = False

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


def ok_result(
    message: str,
    *,
    data: dict[str, Any] | None = None,
    details: dict[str, Any] | None = None,
    code: ErrorCode | str = ErrorCode.OK,
) -> dict[str, Any]:
    code_str = code.value if isinstance(code, ErrorCode) else str(code)
    return ToolResult(
        success=True,
        code=code_str,
        message=message,
        data=data or {},
        details=details or {},
        retryable=False,
    ).to_dict()


def noop_result(
    message: str,
    *,
    data: dict[str, Any] | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload_data = {"changed": False, **(data or {})}
    return ToolResult(
        success=True,
        code=ErrorCode.NO_OP.value,
        message=message,
        data=payload_data,
        details=details or {},
        retryable=False,
    ).to_dict()


def error_result(
    code: ErrorCode | str,
    message: str,
    *,
    details: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    retryable: bool = False,
) -> dict[str, Any]:
    code_str = code.value if isinstance(code, ErrorCode) else str(code)
    return ToolResult(
        success=False,
        code=code_str,
        message=message,
        data=data or {},
        details=details or {},
        retryable=retryable,
    ).to_dict()


def result_from_exception(exc: Exception) -> dict[str, Any]:
    """Map an exception into a safe, non-leaking ToolResult dict."""
    if isinstance(exc, AppError):
        return error_result(
            exc.code,
            exc.message,
            details=exc.details,
            retryable=exc.retryable,
        )
    if isinstance(exc, ValueError):
        return error_result(
            ErrorCode.INVALID_INPUT,
            str(exc) or "Invalid input.",
            retryable=False,
        )
    return error_result(
        ErrorCode.INTERNAL_ERROR,
        "An unexpected internal error occurred.",
        retryable=False,
    )
