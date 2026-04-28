"""Global exception handlers — convert all errors to structured JSON responses.

Three handlers are registered in :func:`app.main.create_app`:

:func:`http_exception_handler`
    Intercepts :class:`fastapi.exceptions.HTTPException` (and Starlette's
    equivalent) and wraps the detail string in :class:`~app.utils.errors.ErrorResponse`
    with a machine-readable :class:`~app.utils.errors.ErrorCode` derived from
    the HTTP status code.

:func:`validation_exception_handler`
    Intercepts FastAPI's :class:`fastapi.exceptions.RequestValidationError`
    (422 Pydantic validation failures on request bodies / query params) and
    exposes the structured Pydantic error list under ``context.errors``.

:func:`unhandled_exception_handler`
    Catch-all for every ``Exception`` that reaches the ASGI layer without being
    handled.  Logs the full traceback at ERROR level (so it appears in Cloud Run
    logs) while returning a generic 500 body that contains no stack trace.
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from app.utils.correlation import get_correlation_id
from app.utils.errors import ErrorCode, ErrorResponse

logger = logging.getLogger(__name__)

# Map HTTP status codes to machine-readable error codes.
_STATUS_TO_ERROR_CODE: dict[int, str] = {
    400: ErrorCode.VALIDATION_ERROR,
    401: ErrorCode.UNAUTHORIZED,
    403: ErrorCode.FORBIDDEN,
    404: ErrorCode.NOT_FOUND,
    409: ErrorCode.CONFLICT,
    422: ErrorCode.UNPROCESSABLE_ENTITY,
    501: ErrorCode.NOT_IMPLEMENTED,
    503: ErrorCode.SERVICE_UNAVAILABLE,
}


def _json_error(
    status_code: int,
    error_code: str,
    message: str,
    context: dict[str, Any] | None = None,
) -> JSONResponse:
    """Build a :class:`JSONResponse` carrying a structured :class:`ErrorResponse` body."""
    correlation_id = get_correlation_id() or None
    headers: dict[str, str] = {}
    if correlation_id:
        headers["X-Correlation-ID"] = correlation_id

    return JSONResponse(
        status_code=status_code,
        content=ErrorResponse(
            error_code=error_code,
            message=message,
            context=context,
            correlation_id=correlation_id,
        ).model_dump(exclude_none=True),
        headers=headers,
    )


async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    """Convert :class:`HTTPException` to a structured error response.

    The ``detail`` field (typically a plain string) becomes ``message``.
    The status code is mapped to a canonical :class:`ErrorCode`; codes not in
    the map fall back to ``INTERNAL_ERROR``.
    """
    error_code = _STATUS_TO_ERROR_CODE.get(exc.status_code, ErrorCode.INTERNAL_ERROR)
    detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
    return _json_error(exc.status_code, error_code, detail)


async def validation_exception_handler(
    request: Request,
    exc: RequestValidationError,
) -> JSONResponse:
    """Convert Pydantic request validation errors to a structured response.

    The full Pydantic error list is surfaced under ``context.errors`` so
    API clients can programmatically identify which fields failed and why.
    """
    return _json_error(
        422,
        ErrorCode.VALIDATION_ERROR,
        "Request validation failed.",
        context={"errors": exc.errors()},
    )


async def unhandled_exception_handler(
    request: Request,
    exc: Exception,
) -> JSONResponse:
    """Prevent unhandled exceptions from leaking stack traces in API responses.

    The full traceback is written to the Cloud Run log stream at ERROR level
    (keyed by the active correlation ID for easy lookup), while the client
    receives only a generic, non-diagnostic 500 body.
    """
    correlation_id = get_correlation_id() or "-"
    logger.error(
        "Unhandled exception | correlation_id=%s method=%s path=%s error=%s",
        correlation_id,
        request.method,
        request.url.path,
        exc,
        exc_info=True,
    )
    return _json_error(
        500,
        ErrorCode.INTERNAL_ERROR,
        "An unexpected error occurred. Please try again later.",
    )
