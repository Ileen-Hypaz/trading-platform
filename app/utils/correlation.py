"""Correlation ID context variable for request- and scheduler-scoped tracing.

A correlation ID is a short UUID string that ties together all log entries
produced during a single HTTP request or a single auto-trading scheduler run.
It is stored in a :class:`contextvars.ContextVar` so it flows automatically
through ``async``/``await`` call chains without explicit parameter passing.

Usage
-----
Request scope — set once by :class:`app.middleware.correlation.CorrelationIdMiddleware`
at the entry of every HTTP request.

Scheduler scope — set once by :meth:`app.auto_trading.service.AutoTradingService.run`
using the ``run_id`` UUID so every log line within the pipeline carries that
run ID as the correlation identifier.
"""
from __future__ import annotations

import contextvars
import uuid

_correlation_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "correlation_id",
    default="",
)


def get_correlation_id() -> str:
    """Return the correlation ID active in the current context, or ``""``."""
    return _correlation_id_var.get()


def set_correlation_id(value: str) -> None:
    """Set the correlation ID in the current asyncio task context."""
    _correlation_id_var.set(value)


def new_correlation_id() -> str:
    """Generate a new random UUID4 correlation ID string."""
    return str(uuid.uuid4())
