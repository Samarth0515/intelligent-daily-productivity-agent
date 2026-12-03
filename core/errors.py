"""Typed error codes and domain exceptions."""

from __future__ import annotations

from enum import Enum
from typing import Any


class ErrorCode(str, Enum):
    OK = "OK"
    NO_OP = "NO_OP"

    INVALID_TIME = "INVALID_TIME"
    INVALID_INPUT = "INVALID_INPUT"
    MISSING_INFORMATION = "MISSING_INFORMATION"
    TASK_NOT_FOUND = "TASK_NOT_FOUND"
    AMBIGUOUS_TASK = "AMBIGUOUS_TASK"
    SCHEDULE_NOT_FOUND = "SCHEDULE_NOT_FOUND"
    SCHEDULE_LOCKED = "SCHEDULE_LOCKED"
    STALE_DRAFT = "STALE_DRAFT"
    LEGACY_DRAFT_UNVERIFIED = "LEGACY_DRAFT_UNVERIFIED"
    PREFERRED_SLOT_CONFLICT = "PREFERRED_SLOT_CONFLICT"
    SLOT_OUTSIDE_WINDOW = "SLOT_OUTSIDE_WINDOW"
    INSUFFICIENT_TIME = "INSUFFICIENT_TIME"
    NO_CONTIGUOUS_SLOT = "NO_CONTIGUOUS_SLOT"
    ALLOCATION_LIMIT_REACHED = "ALLOCATION_LIMIT_REACHED"
    TOOL_NOT_ALLOWED = "TOOL_NOT_ALLOWED"
    TOOL_SCHEMA_ERROR = "TOOL_SCHEMA_ERROR"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
    DB_BUSY = "DB_BUSY"
    API_CONNECTION_ERROR = "API_CONNECTION_ERROR"
    RATE_LIMIT = "RATE_LIMIT"
    AUTH_ERROR = "AUTH_ERROR"
    ITERATION_LIMIT = "ITERATION_LIMIT"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class AppError(ValueError):
    """Base typed application error inheriting from ValueError for clean boundary handling."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        retryable: bool = False,
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
        self.retryable = retryable


class ValidationError(AppError):
    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode = ErrorCode.INVALID_INPUT,
        details: dict[str, Any] | None = None,
    ):
        super().__init__(code, message, details=details, retryable=False)


class TimeParseError(ValidationError):
    def __init__(self, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(message, code=ErrorCode.INVALID_TIME, details=details)


class MissingInformationError(AppError):
    def __init__(self, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(ErrorCode.MISSING_INFORMATION, message, details=details, retryable=False)


class NotFoundError(AppError):
    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode = ErrorCode.TASK_NOT_FOUND,
        details: dict[str, Any] | None = None,
    ):
        super().__init__(code, message, details=details, retryable=False)


class AmbiguousEntityError(AppError):
    def __init__(self, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(ErrorCode.AMBIGUOUS_TASK, message, details=details, retryable=False)


class ScheduleLockedError(AppError):
    def __init__(self, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(ErrorCode.SCHEDULE_LOCKED, message, details=details, retryable=False)


class StaleDraftError(AppError):
    def __init__(self, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(ErrorCode.STALE_DRAFT, message, details=details, retryable=False)


class LegacyDraftError(AppError):
    def __init__(self, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(
            ErrorCode.LEGACY_DRAFT_UNVERIFIED,
            message,
            details=details,
            retryable=False,
        )


class SchedulingConflictError(AppError):
    def __init__(self, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(
            ErrorCode.PREFERRED_SLOT_CONFLICT,
            message,
            details=details,
            retryable=False,
        )


class OutOfWindowError(AppError):
    def __init__(self, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(
            ErrorCode.SLOT_OUTSIDE_WINDOW,
            message,
            details=details,
            retryable=False,
        )


class InsufficientTimeError(AppError):
    def __init__(self, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(
            ErrorCode.INSUFFICIENT_TIME,
            message,
            details=details,
            retryable=False,
        )


class NoContiguousSlotError(AppError):
    def __init__(self, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(
            ErrorCode.NO_CONTIGUOUS_SLOT,
            message,
            details=details,
            retryable=False,
        )


class AllocationLimitError(AppError):
    def __init__(self, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(
            ErrorCode.ALLOCATION_LIMIT_REACHED,
            message,
            details=details,
            retryable=False,
        )


class IdempotencyConflictError(AppError):
    def __init__(self, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(
            ErrorCode.IDEMPOTENCY_CONFLICT,
            message,
            details=details,
            retryable=False,
        )


class DatabaseBusyError(AppError):
    def __init__(
        self,
        message: str = "The database is temporarily busy. Please retry.",
        *,
        details: dict[str, Any] | None = None,
    ):
        super().__init__(ErrorCode.DB_BUSY, message, details=details, retryable=True)


class AuthConfigError(AppError):
    def __init__(self, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(ErrorCode.AUTH_ERROR, message, details=details, retryable=False)


class TransientModelError(AppError):
    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ):
        super().__init__(code, message, details=details, retryable=True)
