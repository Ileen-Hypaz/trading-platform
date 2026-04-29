"""Health check endpoint — live dependency status for Cloud Run probes and operators.

``GET /health`` probes every downstream dependency and returns a structured
JSON body so Cloud Run liveness probes and human operators can immediately
understand which subsystem is degraded.

Response body schema
--------------------
::

    {
      "status":      "healthy" | "degraded" | "unhealthy",
      "service":     "<SERVICE_NAME>",
      "version":     "1.0.0",
      "environment": "<ENV>",
      "timestamp":   "<ISO-8601 UTC>",
      "checks": {
        "database":     { "status": "healthy"|"unhealthy",   "latency_ms": float, "error": str },
        "redis":        { "status": "healthy"|"unhealthy",   "latency_ms": float, "error": str },
        "alpha_vantage":{ "status": "reachable"|"unreachable"|"unconfigured", "latency_ms": float },
        "finnhub":      { "status": "reachable"|"unreachable"|"unconfigured", "latency_ms": float },
        "anthropic":    { "status": "reachable"|"unreachable"|"unconfigured", "latency_ms": float }
      }
    }

Overall ``status`` semantics
-----------------------------
- ``healthy``   — all checks pass.
- ``degraded``  — core services (DB + Redis) healthy but ≥1 external API is unreachable.
- ``unhealthy`` — DB or Redis is down; HTTP 503 is returned so Cloud Run marks the
                  instance as unhealthy and stops routing traffic to it.

External API checks
-------------------
For each external service the endpoint issues a lightweight ``HEAD`` request to
the service root URL to verify TCP+TLS connectivity *without consuming any
authenticated API quota*.  ``unconfigured`` is returned when the corresponding
API key environment variable is empty — the check is skipped entirely.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.cache import client as _cache_module
from app.config import get_settings
from app.db.base import engine
from app.http import get_http

health_router = APIRouter()
logger = logging.getLogger(__name__)

_VERSION = "1.0.0"

# Lightweight connectivity targets — only verifying that our Cloud Run instance
# can reach the service endpoint; no API keys or quotas are consumed.
_AV_HEALTH_URL = "https://www.alphavantage.co/"
_FH_HEALTH_URL = "https://finnhub.io/"
_ANTHROPIC_HEALTH_URL = "https://api.anthropic.com/"

# Per-check timeout (seconds).  Short so the probe itself cannot stall.
_EXTERNAL_TIMEOUT_S = 5.0


# ---------------------------------------------------------------------------
# Individual dependency checks
# ---------------------------------------------------------------------------


async def _check_database() -> dict[str, Any]:
    """Execute ``SELECT 1`` against the Cloud SQL instance and measure latency."""
    start = time.monotonic()
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return {
            "status": "healthy",
            "latency_ms": round((time.monotonic() - start) * 1000, 1),
        }
    except Exception as exc:
        logger.error("Health check | database=unhealthy error=%s", type(exc).__name__)
        return {"status": "unhealthy", "error": type(exc).__name__}


async def _check_redis() -> dict[str, Any]:
    """Issue ``PING`` to the Cloud Memorystore Redis instance and measure latency."""
    if _cache_module.redis_client is None:
        return {"status": "unhealthy", "error": "client_not_initialised"}
    start = time.monotonic()
    try:
        await _cache_module.redis_client.ping()
        return {
            "status": "healthy",
            "latency_ms": round((time.monotonic() - start) * 1000, 1),
        }
    except Exception as exc:
        logger.error("Health check | redis=unhealthy error=%s", type(exc).__name__)
        return {"status": "unhealthy", "error": type(exc).__name__}


async def _check_external(name: str, url: str, api_key: str) -> dict[str, Any]:
    """Issue a HEAD request to *url* to verify TCP/TLS connectivity.

    Returns ``unconfigured`` immediately when *api_key* is absent — the check
    is intentionally skipped to avoid false-positive ``unreachable`` results in
    environments that don't use a particular provider.

    Any HTTP response (even 4xx) counts as ``reachable``; only network-level
    failures (connection refused, DNS failure, timeout) produce ``unreachable``.
    """
    if not api_key:
        return {"status": "unconfigured"}

    try:
        http = get_http()
    except RuntimeError:
        # HTTP client not yet initialised (very early in startup).
        return {"status": "unconfigured", "error": "http_client_not_ready"}

    start = time.monotonic()
    try:
        await http.head(url, timeout=_EXTERNAL_TIMEOUT_S)
        return {
            "status": "reachable",
            "latency_ms": round((time.monotonic() - start) * 1000, 1),
        }
    except Exception as exc:
        logger.warning(
            "Health check | service=%s status=unreachable error=%s",
            name,
            type(exc).__name__,
        )
        return {"status": "unreachable", "error": type(exc).__name__}


# ---------------------------------------------------------------------------
# Route
# ---------------------------------------------------------------------------


@health_router.get("/health", status_code=200)
async def health_check() -> JSONResponse:
    """Return live status for all downstream dependencies.

    Used as the Cloud Run liveness probe target.  Returns HTTP 503 when core
    services (database or Redis) are unavailable so Cloud Run traffic routing
    can exclude the degraded instance.
    """
    settings = get_settings()

    db_result, redis_result, av_result, fh_result, anthropic_result = (
        await asyncio.gather(
            _check_database(),
            _check_redis(),
            _check_external("alpha_vantage", _AV_HEALTH_URL, settings.ALPHA_VANTAGE_API_KEY),
            _check_external("finnhub", _FH_HEALTH_URL, settings.FINNHUB_API_KEY),
            _check_external("anthropic", _ANTHROPIC_HEALTH_URL, settings.ANTHROPIC_API_KEY),
        )
    )

    core_healthy = (
        db_result["status"] == "healthy" and redis_result["status"] == "healthy"
    )
    external_ok = all(
        r["status"] in ("reachable", "unconfigured")
        for r in (av_result, fh_result, anthropic_result)
    )

    if not core_healthy:
        overall = "unhealthy"
        http_status = 503
    elif not external_ok:
        overall = "degraded"
        http_status = 200
    else:
        overall = "healthy"
        http_status = 200

    logger.info(
        "Health check | status=%s db=%s redis=%s alpha_vantage=%s finnhub=%s anthropic=%s",
        overall,
        db_result["status"],
        redis_result["status"],
        av_result["status"],
        fh_result["status"],
        anthropic_result["status"],
    )

    return JSONResponse(
        status_code=http_status,
        content={
            "status": overall,
            "service": settings.SERVICE_NAME,
            "version": _VERSION,
            "environment": settings.ENV,
            "timestamp": datetime.now(UTC).isoformat(),
            "checks": {
                "database": db_result,
                "redis": redis_result,
                "alpha_vantage": av_result,
                "finnhub": fh_result,
                "anthropic": anthropic_result,
            },
        },
    )
