from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from starlette.exceptions import HTTPException

from app.api.router import api_router
from app.api.routes.health import health_router
from app.cache.client import connect_redis, disconnect_redis
from app.config import get_settings
from app.http import close_http, init_http
from app.middleware.correlation import CorrelationIdFilter, CorrelationIdMiddleware
from app.middleware.error_handler import (
    http_exception_handler,
    unhandled_exception_handler,
    validation_exception_handler,
)


def configure_logging(log_level: str) -> None:
    """Configure the root logger for Cloud Run structured output.

    Installs a :class:`~app.middleware.correlation.CorrelationIdFilter` on the
    root :class:`logging.Logger` so that ``correlation_id`` is available in
    every log record regardless of where in the codebase the log call is made.

    A :class:`logging.StreamHandler` writing to stdout is added only when no
    handlers are present (e.g. on first startup); uvicorn's own handler is left
    intact when it has already been configured to avoid duplicate output.
    """
    root = logging.getLogger()
    root.setLevel(log_level.upper())

    # Add the correlation filter to the root logger (not just handlers) so that
    # record.correlation_id is set before any handler processes the record.
    if not any(isinstance(f, CorrelationIdFilter) for f in root.filters):
        root.addFilter(CorrelationIdFilter())

    fmt = (
        "%(asctime)s %(levelname)s %(name)s "
        "correlation_id=%(correlation_id)s %(message)s"
    )

    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(fmt))
        root.addHandler(handler)
    else:
        # Handlers already present (e.g. uvicorn configured them); update their
        # formatters to include the correlation ID field and attach the filter.
        for handler in root.handlers:
            handler.setFormatter(logging.Formatter(fmt))
            if not any(isinstance(f, CorrelationIdFilter) for f in handler.filters):
                handler.addFilter(CorrelationIdFilter())


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    await connect_redis()
    await init_http()
    yield
    await close_http()
    await disconnect_redis()


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.LOG_LEVEL)

    app = FastAPI(
        title="Trading Platform API",
        version="1.0.0",
        lifespan=lifespan,
    )

    # --- Exception handlers ---
    # Override FastAPI's default handlers so all errors use ErrorResponse.
    app.add_exception_handler(HTTPException, http_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, validation_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(Exception, unhandled_exception_handler)

    # --- Middleware stack (last added = outermost = first to handle requests) ---
    cors_origins = [o.strip() for o in settings.CORS_ORIGINS.split(",")]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # CorrelationIdMiddleware must be outermost so the correlation ID is set
    # before CORS headers or route handlers run, ensuring every log entry and
    # error response within the request lifecycle carries the trace ID.
    app.add_middleware(CorrelationIdMiddleware)

    app.include_router(health_router)
    app.include_router(api_router, prefix="/api/v1")

    return app


app = create_app()
