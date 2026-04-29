"""Auto-trading scheduler endpoints.

Routes
------
POST /api/v1/auto-trading/run
    Cloud Scheduler-compatible trigger.  Executes the full
    signal-fetch → guardrail-check → broker-execute pipeline, persists
    every decision to auto_trade_logs, enforces the daily-loss pause flag,
    and returns a structured JSON summary.  Idempotent: duplicate invocations
    within the run-lock TTL window are detected and short-circuited.

GET  /api/v1/auto-trading/status
    Returns the current operational state: DB enable flag, Redis pause flag,
    and the remaining TTL of the pause flag when active.

PATCH /api/v1/auto-trading/toggle
    Persists the enable/disable toggle to the database.  Accepts
    ``{"enabled": true|false}`` and returns the updated settings row.

GET  /api/v1/auto-trading/logs
    Paginated activity log for the frontend dashboard.
"""

from __future__ import annotations

import hmac
import logging
from typing import Annotated

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai_engine.engine import AISignalEngine, get_engine
from app.api.deps.auth import require_api_key
from app.auto_trading.schemas import (
    AutoTradingRunResult,
    AutoTradingStatusResponse,
    AutoTradingToggleRequest,
    AutoTradingToggleResponse,
)
from app.auto_trading.service import REDIS_DAILY_LOSS_PAUSE_KEY, AutoTradingService
from app.brokerage.paper_broker import PaperBroker
from app.cache.client import get_redis
from app.config import get_settings
from app.db.base import get_db
from app.db.models.auto_trade_log import AutoTradeLog
from app.db.models.auto_trade_settings import AUTO_TRADE_SETTINGS_ID, AutoTradeSettings
from app.market_data.service import MarketDataService

logger = logging.getLogger(__name__)

auto_trading_router = APIRouter(prefix="/auto-trading", tags=["auto-trading"])


def _verify_scheduler_token(
    x_scheduler_secret: Annotated[str | None, Header()] = None,
) -> None:
    """Validate the Cloud Scheduler shared secret from the X-Scheduler-Secret header.

    Cloud Run enforces IAM-level auth via the Google-signed OIDC token that
    Cloud Scheduler places in the ``Authorization`` header.  This dependency
    provides a second, application-level check using a distinct custom header
    (``X-Scheduler-Secret``) so the two tokens never collide.

    ``SCHEDULER_SECRET`` MUST be non-empty in production — an empty value now
    hard-rejects all requests rather than bypassing auth.  This prevents
    accidental exposure of the endpoint when the secret is not configured.
    Comparison is constant-time (``hmac.compare_digest``) to prevent
    timing-oracle attacks.
    """
    settings = get_settings()

    # Reject if SCHEDULER_SECRET is not configured — this is a misconfiguration,
    # not a legitimate development mode.  Callers must supply a real secret.
    if not settings.SCHEDULER_SECRET:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Server misconfiguration: SCHEDULER_SECRET is not set. "
                "Configure a non-empty secret before enabling scheduled runs."
            ),
        )

    if x_scheduler_secret is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing X-Scheduler-Secret header.",
        )

    provided = x_scheduler_secret.encode()
    expected = settings.SCHEDULER_SECRET.encode()
    if not hmac.compare_digest(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid scheduler secret.",
        )


# ---------------------------------------------------------------------------
# Shared dependency factories
# ---------------------------------------------------------------------------


def _get_market_service(
    redis: Annotated[aioredis.Redis, Depends(get_redis)],  # type: ignore[type-arg]
) -> MarketDataService:
    return MarketDataService(redis=redis)


def _get_broker(
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[aioredis.Redis, Depends(get_redis)],  # type: ignore[type-arg]
) -> PaperBroker:
    return PaperBroker(db=db, redis=redis)


# ---------------------------------------------------------------------------
# POST /auto-trading/run — Cloud Scheduler trigger
# ---------------------------------------------------------------------------


@auto_trading_router.post(
    "/run",
    response_model=AutoTradingRunResult,
    summary="Trigger auto-trading execution pipeline (Cloud Scheduler endpoint)",
    dependencies=[Depends(_verify_scheduler_token)],
)
async def run_auto_trading(
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[aioredis.Redis, Depends(get_redis)],  # type: ignore[type-arg]
    engine: Annotated[AISignalEngine, Depends(get_engine)],
    market_service: Annotated[MarketDataService, Depends(_get_market_service)],
    broker: Annotated[PaperBroker, Depends(_get_broker)],
) -> AutoTradingRunResult:
    """Execute the full auto-trading pipeline for one scheduler tick.

    The endpoint is designed to be called by Cloud Scheduler (or any HTTP
    client).  It is idempotent: if a previous invocation is still running
    (Redis run-lock is held) or if the daily-loss pause flag is active, the
    pipeline is short-circuited and a descriptive status is returned without
    executing any trades.

    Response ``status`` values:
    - ``completed``             – pipeline ran to completion
    - ``skipped_paused``        – daily-loss pause flag is active
    - ``skipped_disabled``      – auto-trading is disabled in DB settings
    - ``skipped_already_running`` – concurrent invocation detected via run-lock
    """
    service = AutoTradingService(
        db=db,
        redis=redis,
        engine=engine,
        broker=broker,
        market_service=market_service,
    )
    return await service.run()


# ---------------------------------------------------------------------------
# GET /auto-trading/status
# ---------------------------------------------------------------------------


@auto_trading_router.get(
    "/status",
    response_model=AutoTradingStatusResponse,
    summary="Current auto-trading operational state",
)
async def get_auto_trading_status(
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[aioredis.Redis, Depends(get_redis)],  # type: ignore[type-arg]
) -> AutoTradingStatusResponse:
    """Return whether auto-trading is enabled and whether the pause flag is set.

    ``pause_expires_in_seconds`` is populated only when the daily-loss pause
    flag is active; it reflects the Redis TTL remaining on the key.
    """
    result = await db.execute(
        select(AutoTradeSettings).where(AutoTradeSettings.id == AUTO_TRADE_SETTINGS_ID)
    )
    settings_row = result.scalar_one_or_none()
    enabled = bool(settings_row.enabled) if settings_row else False

    ttl: int | None = None
    paused = False
    raw_ttl = await redis.ttl(REDIS_DAILY_LOSS_PAUSE_KEY)
    if raw_ttl > 0:
        paused = True
        ttl = raw_ttl

    return AutoTradingStatusResponse(
        enabled=enabled,
        paused=paused,
        pause_expires_in_seconds=ttl,
    )


# ---------------------------------------------------------------------------
# PATCH /auto-trading/toggle (mutation — requires API key)
# ---------------------------------------------------------------------------


@auto_trading_router.patch(
    "/toggle",
    response_model=AutoTradingToggleResponse,
    summary="Enable or disable auto-trading",
    dependencies=[Depends(require_api_key)],
)
async def toggle_auto_trading(
    body: AutoTradingToggleRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> AutoTradingToggleResponse:
    """Persist the auto-trading enable/disable flag to the database.

    The singleton ``AutoTradeSettings`` row is upserted; if the seed migration
    has not run yet the row is created on-demand.
    """
    result = await db.execute(
        select(AutoTradeSettings).where(AutoTradeSettings.id == AUTO_TRADE_SETTINGS_ID)
    )
    settings_row = result.scalar_one_or_none()

    if settings_row is None:
        settings_row = AutoTradeSettings(
            id=AUTO_TRADE_SETTINGS_ID,
            enabled=body.enabled,
        )
        db.add(settings_row)
    else:
        settings_row.enabled = body.enabled  # type: ignore[assignment]

    await db.commit()
    await db.refresh(settings_row)

    logger.info("Auto-trading toggle updated: enabled=%s", body.enabled)

    return AutoTradingToggleResponse(
        enabled=bool(settings_row.enabled),
        updated_at=settings_row.updated_at,
    )


# ---------------------------------------------------------------------------
# GET /auto-trading/logs — paginated activity log
# ---------------------------------------------------------------------------


@auto_trading_router.get(
    "/logs",
    summary="Paginated auto-trade activity log",
)
async def get_auto_trading_logs(
    db: Annotated[AsyncSession, Depends(get_db)],
    page: int = Query(default=1, ge=1, description="Page number (1-based)"),
    page_size: int = Query(default=50, ge=1, le=200, description="Rows per page"),
) -> dict[str, object]:
    """Return paginated rows from the auto_trade_logs table, newest first.

    Each row carries: symbol, action, outcome, qty, price, reason, run_id,
    signal_id, created_at.
    """
    from sqlalchemy import func

    count_result = await db.execute(select(func.count(AutoTradeLog.id)))
    total: int = count_result.scalar_one()

    offset = (page - 1) * page_size
    rows_result = await db.execute(
        select(AutoTradeLog)
        .order_by(desc(AutoTradeLog.created_at))
        .limit(page_size)
        .offset(offset)
    )
    rows = list(rows_result.scalars().all())

    return {
        "logs": [
            {
                "id": str(r.id),
                "run_id": str(r.run_id),
                "portfolio_id": str(r.portfolio_id) if r.portfolio_id else None,
                "signal_id": str(r.signal_id) if r.signal_id else None,
                "symbol": r.symbol,
                "action": r.action,
                "qty": float(r.qty) if r.qty is not None else None,
                "price": float(r.price) if r.price is not None else None,
                "outcome": r.outcome,
                "reason": r.reason,
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
    }
