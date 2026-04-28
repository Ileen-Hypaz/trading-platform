"""Structured error response types for consistent API error formatting.

Every API error response emitted by the exception handlers uses
:class:`ErrorResponse` so clients always receive:

  - ``error_code``: machine-readable identifier (from :class:`ErrorCode`)
  - ``message``:    human-readable description
  - ``context``:    optional dict with additional diagnostic fields
  - ``correlation_id``: request or scheduler-run trace identifier
"""
from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel


class ErrorCode(StrEnum):
    # --- Generic HTTP ---
    INTERNAL_ERROR = "INTERNAL_ERROR"
    NOT_FOUND = "NOT_FOUND"
    VALIDATION_ERROR = "VALIDATION_ERROR"
    UNAUTHORIZED = "UNAUTHORIZED"
    FORBIDDEN = "FORBIDDEN"
    CONFLICT = "CONFLICT"
    SERVICE_UNAVAILABLE = "SERVICE_UNAVAILABLE"
    NOT_IMPLEMENTED = "NOT_IMPLEMENTED"
    UNPROCESSABLE_ENTITY = "UNPROCESSABLE_ENTITY"

    # --- Domain-specific ---
    SIGNAL_NOT_FOUND = "SIGNAL_NOT_FOUND"
    MARKET_DATA_UNAVAILABLE = "MARKET_DATA_UNAVAILABLE"
    ORDER_FAILED = "ORDER_FAILED"
    GUARDRAIL_VIOLATION = "GUARDRAIL_VIOLATION"
    RULE_NOT_FOUND = "RULE_NOT_FOUND"


class ErrorResponse(BaseModel):
    """Uniform error body emitted by all API error handlers.

    ``context`` carries optional structured detail (e.g. validation error list).
    ``correlation_id`` links the error to the corresponding Cloud Run log entries.
    """

    error_code: str
    message: str
    context: dict[str, Any] | None = None
    correlation_id: str | None = None
