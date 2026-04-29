import logging
from typing import Annotated

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps.auth import require_api_key
from app.brokerage.base import BrokerBase
from app.brokerage.paper_broker import PaperBroker
from app.brokerage.real_broker_stub import RealBrokerStub
from app.brokerage.schemas import (
    BalanceResponse,
    OrderRequest,
    OrderResponse,
    PortfolioPositionsResponse,
    PositionOut,
    TradeHistoryResponse,
    TradeOut,
)
from app.cache.client import get_redis
from app.config import get_settings
from app.db.base import get_db

logger = logging.getLogger(__name__)

brokerage_router = APIRouter(prefix="/brokerage", tags=["brokerage"])


def _get_broker(
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[aioredis.Redis, Depends(get_redis)],  # type: ignore[type-arg]
) -> BrokerBase:
    settings = get_settings()
    if settings.BROKER_TYPE != "paper":
        if not settings.ENABLE_REAL_BROKER:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    "Real broker is not enabled. "
                    "Set ENABLE_REAL_BROKER=true to activate live order routing."
                ),
            )
        return RealBrokerStub()
    return PaperBroker(db=db, redis=redis)


# ------------------------------------------------------------------
# Place order (mutation — requires API key)
# ------------------------------------------------------------------


@brokerage_router.post(
    "/orders",
    response_model=OrderResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_api_key)],
)
async def place_order(
    body: OrderRequest,
    broker: Annotated[BrokerBase, Depends(_get_broker)],
) -> OrderResponse:
    try:
        result = await broker.place_order(
            symbol=body.symbol,
            qty=body.qty,
            side=body.side.value,
            order_type=body.order_type,
        )
        return OrderResponse(**result)
    except HTTPException:
        raise
    except NotImplementedError as exc:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        logger.error("Order placement failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Order failed: {exc}",
        ) from exc


# ------------------------------------------------------------------
# Portfolio positions with live unrealized P&L
# ------------------------------------------------------------------


@brokerage_router.get("/portfolio", response_model=PortfolioPositionsResponse)
async def get_portfolio(
    broker: Annotated[BrokerBase, Depends(_get_broker)],
) -> PortfolioPositionsResponse:
    try:
        balance = await broker.get_balance()
        positions_raw = await broker.get_positions()

        positions = [PositionOut(**p) for p in positions_raw]
        total_market_value = float(sum(p.market_value for p in positions))
        total_unrealized_pnl = float(sum(p.unrealized_pnl for p in positions))
        cash = float(balance["cash_balance"])

        return PortfolioPositionsResponse(
            portfolio_id=balance["portfolio_id"],
            name=balance["name"],
            cash_balance=cash,
            total_market_value=total_market_value,
            total_portfolio_value=cash + total_market_value,
            total_unrealized_pnl=total_unrealized_pnl,
            positions=positions,
        )
    except HTTPException:
        raise
    except NotImplementedError as exc:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        logger.error("Portfolio fetch failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Portfolio unavailable: {exc}",
        ) from exc


# ------------------------------------------------------------------
# Cash balance
# ------------------------------------------------------------------


@brokerage_router.get("/balance", response_model=BalanceResponse)
async def get_balance(
    broker: Annotated[BrokerBase, Depends(_get_broker)],
) -> BalanceResponse:
    try:
        result = await broker.get_balance()
        return BalanceResponse(**result)
    except HTTPException:
        raise
    except NotImplementedError as exc:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        logger.error("Balance fetch failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Balance unavailable: {exc}",
        ) from exc


# ------------------------------------------------------------------
# Paginated trade history
# ------------------------------------------------------------------


@brokerage_router.get("/trades", response_model=TradeHistoryResponse)
async def get_trade_history(
    broker: Annotated[BrokerBase, Depends(_get_broker)],
    page: Annotated[int, Query(ge=1, description="Page number (1-based)")] = 1,
    page_size: Annotated[int, Query(ge=1, le=100, description="Trades per page")] = 20,
) -> TradeHistoryResponse:
    try:
        result = await broker.get_trade_history(page=page, page_size=page_size)
        return TradeHistoryResponse(
            trades=[TradeOut(**t) for t in result["trades"]],
            total=result["total"],
            page=result["page"],
            page_size=result["page_size"],
        )
    except HTTPException:
        raise
    except NotImplementedError as exc:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        logger.error("Trade history fetch failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Trade history unavailable: {exc}",
        ) from exc
