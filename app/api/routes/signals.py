"""Signal generation and retrieval endpoints.

Routes
------
POST /api/v1/signals/generate
    Trigger on-demand signal generation for one or more ticker symbols.
    Fetches a fresh market snapshot for each symbol, invokes Claude Sonnet 4.5
    via the AI Signal Engine, persists the result, and returns all generated
    signals.  Symbols that fail (market data unavailable, API error) are
    reported in the ``errors`` map rather than aborting the entire batch.

GET  /api/v1/signals/latest
    Return the most-recent persisted signal for every symbol on the watchlist.
    Symbols with no signal yet are silently excluded.  This endpoint drives the
    Suggestions panel in the frontend.

GET  /api/v1/signals/latest/{symbol}
    Return the most-recent signal for a single symbol.
    Returns 404 if no signal has been generated for that symbol.
"""

from __future__ import annotations

import logging
from typing import Annotated

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai_engine.engine import AISignalEngine, get_engine
from app.ai_engine.schemas import (
    GenerateSignalRequest,
    GenerateSignalResponse,
    LatestSignalsResponse,
    SignalOut,
)
from app.api.deps.auth import require_api_key
from app.cache.client import get_redis
from app.db.base import get_db
from app.db.models.position import Position
from app.db.models.watchlist import Watchlist
from app.market_data.service import MarketDataService

logger = logging.getLogger(__name__)

signals_router = APIRouter(prefix="/signals", tags=["signals"])


# ---------------------------------------------------------------------------
# Shared dependencies
# ---------------------------------------------------------------------------


def _get_market_service(
    redis: Annotated[aioredis.Redis, Depends(get_redis)],  # type: ignore[type-arg]
) -> MarketDataService:
    return MarketDataService(redis=redis)


# ---------------------------------------------------------------------------
# POST /signals/generate — on-demand signal generation (mutation — requires API key)
# ---------------------------------------------------------------------------


@signals_router.post(
    "/generate",
    response_model=GenerateSignalResponse,
    status_code=status.HTTP_200_OK,
    summary="Generate trading signals for one or more symbols",
    dependencies=[Depends(require_api_key)],
)
async def generate_signals(
    body: GenerateSignalRequest,
    engine: Annotated[AISignalEngine, Depends(get_engine)],
    service: Annotated[MarketDataService, Depends(_get_market_service)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> GenerateSignalResponse:
    """Generate Claude Sonnet 4.5 trading signals for the requested symbols.

    For each symbol:
    1. A fresh market snapshot is fetched (quote + indicators + news sentiment).
    2. The snapshot is fed to the AI Signal Engine which calls Claude via
       ``client.messages.create()`` with grammar-constrained tool-use outputs.
    3. The resulting BUY/SELL/HOLD signal, confidence, and rationale are
       persisted to the ``ai_signals`` table.

    Symbols that fail individually are collected in ``errors`` rather than
    aborting the entire batch, so partial results are always returned.
    """
    signals: list[SignalOut] = []
    errors: dict[str, str] = {}

    for raw_symbol in body.symbols:
        sym = raw_symbol.upper().strip()
        if not sym:
            continue

        try:
            snapshot = await service.get_market_snapshot(sym, db)
            orm_signal = await engine.generate_signal(snapshot, db)
            signals.append(SignalOut.model_validate(orm_signal))
        except Exception as exc:
            logger.error("Signal generation failed for %s: %s", sym, exc)
            errors[sym] = str(exc)

    return GenerateSignalResponse(signals=signals, errors=errors)


# ---------------------------------------------------------------------------
# GET /signals/latest — latest signal per watchlist symbol
# ---------------------------------------------------------------------------


@signals_router.get(
    "/latest",
    response_model=LatestSignalsResponse,
    summary="Latest signals for all watchlist and portfolio symbols",
)
async def get_latest_signals(
    engine: Annotated[AISignalEngine, Depends(get_engine)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> LatestSignalsResponse:
    """Return the most-recent persisted signal for each watchlist and portfolio symbol.

    The universe of symbols is the union of:
    - Every symbol on the watchlist.
    - Every symbol with an open position (qty > 0) in any portfolio.

    Symbols with no generated signal yet are omitted from the response.
    The frontend Suggestions panel calls this endpoint to populate signal cards.
    """
    # Fetch all watchlist symbols.
    wl_result = await db.execute(select(Watchlist.symbol))
    watchlist_symbols: set[str] = set(wl_result.scalars().all())

    # Fetch distinct symbols from open portfolio positions.
    pos_result = await db.execute(
        select(Position.symbol).where(Position.qty > 0).distinct()
    )
    position_symbols: set[str] = set(pos_result.scalars().all())

    all_symbols = list(watchlist_symbols | position_symbols)

    orm_signals = await engine.get_latest_all(all_symbols, db)
    out = [SignalOut.model_validate(s) for s in orm_signals]

    return LatestSignalsResponse(signals=out, total=len(out))


# ---------------------------------------------------------------------------
# GET /signals/latest/{symbol} — latest signal for a specific symbol
# ---------------------------------------------------------------------------


@signals_router.get(
    "/latest/{symbol}",
    response_model=SignalOut,
    summary="Latest signal for a single symbol",
)
async def get_latest_signal_for_symbol(
    symbol: str,
    engine: Annotated[AISignalEngine, Depends(get_engine)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> SignalOut:
    """Return the most-recent persisted signal for *symbol*.

    Returns **404 Not Found** if no signal has been generated for that symbol.
    """
    sym = symbol.upper().strip()
    orm_signal = await engine.get_latest_for_symbol(sym, db)
    if orm_signal is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No signal found for symbol '{sym}'.",
        )
    return SignalOut.model_validate(orm_signal)
