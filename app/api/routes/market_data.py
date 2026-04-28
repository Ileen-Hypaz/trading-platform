import logging
from typing import Annotated

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.cache.client import get_redis
from app.db.base import get_db
from app.market_data.schemas import (
    MarketSnapshotOut,
    NewsResponse,
    OHLCVResponse,
    Quote,
    SearchResponse,
    TechnicalIndicators,
)
from app.market_data.service import MarketDataService

logger = logging.getLogger(__name__)

market_router = APIRouter(prefix="/market", tags=["market"])

_VALID_INTERVALS = frozenset({"1min", "5min", "15min", "30min", "60min", "daily", "weekly"})
_VALID_OUTPUTSIZES = frozenset({"compact", "full"})


def _get_service(
    redis: Annotated[aioredis.Redis, Depends(get_redis)],  # type: ignore[type-arg]
) -> MarketDataService:
    return MarketDataService(redis=redis)


# ------------------------------------------------------------------
# Symbol search (typeahead)
# ------------------------------------------------------------------


@market_router.get("/search", response_model=SearchResponse)
async def search_symbols(
    q: Annotated[str, Query(min_length=1, max_length=50, description="Symbol keyword")],
    service: Annotated[MarketDataService, Depends(_get_service)],
) -> SearchResponse:
    try:
        return await service.search(q)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Symbol search failed for %r: %s", q, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Market data unavailable: {exc}",
        ) from exc


# ------------------------------------------------------------------
# Real-time quote
# ------------------------------------------------------------------


@market_router.get("/quote/{symbol}", response_model=Quote)
async def get_quote(
    symbol: str,
    service: Annotated[MarketDataService, Depends(_get_service)],
) -> Quote:
    try:
        return await service.get_quote(symbol.upper())
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Quote fetch failed for %s: %s", symbol, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Market data unavailable: {exc}",
        ) from exc


# ------------------------------------------------------------------
# OHLCV history
# ------------------------------------------------------------------


@market_router.get("/history/{symbol}", response_model=OHLCVResponse)
async def get_history(
    symbol: str,
    service: Annotated[MarketDataService, Depends(_get_service)],
    interval: Annotated[
        str,
        Query(description="Bar interval: 1min | 5min | 15min | 30min | 60min | daily | weekly"),
    ] = "daily",
    outputsize: Annotated[
        str,
        Query(description="compact (≈100 bars) or full (full history)"),
    ] = "compact",
) -> OHLCVResponse:
    if interval not in _VALID_INTERVALS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid interval '{interval}'. Choose from: {sorted(_VALID_INTERVALS)}",
        )
    if outputsize not in _VALID_OUTPUTSIZES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid outputsize '{outputsize}'. Use 'compact' or 'full'.",
        )
    try:
        return await service.get_history(symbol.upper(), interval, outputsize)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("History fetch failed for %s: %s", symbol, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Market data unavailable: {exc}",
        ) from exc


# ------------------------------------------------------------------
# Technical indicators
# ------------------------------------------------------------------


@market_router.get("/indicators/{symbol}", response_model=TechnicalIndicators)
async def get_indicators(
    symbol: str,
    service: Annotated[MarketDataService, Depends(_get_service)],
) -> TechnicalIndicators:
    try:
        return await service.get_indicators(symbol.upper())
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Indicators fetch failed for %s: %s", symbol, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Market data unavailable: {exc}",
        ) from exc


# ------------------------------------------------------------------
# News (Alpha Vantage → Finnhub fallback)
# ------------------------------------------------------------------


@market_router.get("/news/{symbol}", response_model=NewsResponse)
async def get_news(
    symbol: str,
    service: Annotated[MarketDataService, Depends(_get_service)],
) -> NewsResponse:
    try:
        return await service.get_news(symbol.upper())
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("News fetch failed for %s: %s", symbol, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"News unavailable: {exc}",
        ) from exc


# ------------------------------------------------------------------
# Aggregated market snapshot (indicators + sentiment → persisted)
# ------------------------------------------------------------------


@market_router.get("/snapshot/{symbol}", response_model=MarketSnapshotOut)
async def get_market_snapshot(
    symbol: str,
    service: Annotated[MarketDataService, Depends(_get_service)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> MarketSnapshotOut:
    """Build and persist a fresh market snapshot for *symbol*.

    Concurrently fetches the live quote, all five technical indicators, and
    news with ticker-level sentiment.  The aggregated result is written to
    ``market_snapshots`` for AI engine consumption and audit replay, then
    returned immediately.
    """
    try:
        return await service.get_market_snapshot(symbol.upper(), db)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Snapshot build failed for %s: %s", symbol, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Market snapshot unavailable: {exc}",
        ) from exc
