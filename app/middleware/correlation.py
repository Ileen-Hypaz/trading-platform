"""Correlation ID middleware and logging filter.

:class:`CorrelationIdMiddleware`
    Assigns a unique correlation ID to every incoming HTTP request.  The ID is
    read from the ``X-Correlation-ID`` request header when present (callers such
    as Cloud Scheduler can inject a known trace ID), otherwise a new UUID4 is
    generated.  The ID is:

    - Stored in a :class:`contextvars.ContextVar` via
      :func:`app.utils.correlation.set_correlation_id` so it is accessible
      anywhere in the async call chain without thread-local indirection.
    - Reflected in the ``X-Correlation-ID`` response header so clients can
      correlate a request with its Cloud Run log stream.

:class:`CorrelationIdFilter`
    Standard :class:`logging.Filter` that injects the active correlation ID as
    the ``correlation_id`` attribute on every :class:`logging.LogRecord`.  Add
    this filter to the root logger (or to individual handlers) so that
    ``%(correlation_id)s`` is available in format strings for all log lines.
"""
from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from app.utils.correlation import get_correlation_id, set_correlation_id

CORRELATION_ID_HEADER = "X-Correlation-ID"


class CorrelationIdMiddleware(BaseHTTPMiddleware):
    """Extract or generate a correlation ID for each request."""

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        correlation_id = (
            request.headers.get(CORRELATION_ID_HEADER) or str(uuid.uuid4())
        )
        set_correlation_id(correlation_id)
        # Expose on request.state so route handlers can read it directly.
        request.state.correlation_id = correlation_id

        response = await call_next(request)
        response.headers[CORRELATION_ID_HEADER] = correlation_id
        return response


class CorrelationIdFilter(logging.Filter):
    """Logging filter that injects the active correlation ID into every record.

    When the correlation ID is absent (e.g. background threads, startup code)
    the attribute is set to ``"-"`` so format strings never raise ``KeyError``.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        record.correlation_id = get_correlation_id() or "-"  # type: ignore[attr-defined]
        return True
