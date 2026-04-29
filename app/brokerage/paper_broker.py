import asyncio
import logging
import uuid
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import redis.asyncio as aioredis
from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokerage.base import BrokerBase
from app.config import get_settings
from app.db.models import Portfolio, Position, Trade
from app.db.models.enums import TradeSide, TradeSource, TradeStatus
from app.market_data.service import MarketDataService

logger = logging.getLogger(__name__)

# Quantization specs — match the Numeric precision of each DB column.
_QTY_QUANT = Decimal("0.000001")    # Numeric(18,6) — position/trade quantities
_PRICE_QUANT = Decimal("0.0001")    # Numeric(18,4) — prices and monetary totals


def _q_price(value: Decimal) -> Decimal:
    """Round to 4 decimal places using ROUND_HALF_UP before a DB write."""
    return value.quantize(_PRICE_QUANT, rounding=ROUND_HALF_UP)


def _q_qty(value: Decimal) -> Decimal:
    """Round to 6 decimal places using ROUND_HALF_UP before a DB write."""
    return value.quantize(_QTY_QUANT, rounding=ROUND_HALF_UP)


class PaperBroker(BrokerBase):
    """Simulates market-order fills using live quotes from MarketDataService.

    All operations persist to PostgreSQL via the provided AsyncSession.
    Cash is deducted on BUY and credited on SELL at the current quoted price.
    Average cost basis is maintained using the weighted-average method.
    All financial arithmetic uses Decimal to prevent float precision errors.
    """

    def __init__(self, db: AsyncSession, redis: aioredis.Redis) -> None:  # type: ignore[type-arg]
        self._db = db
        self._market = MarketDataService(redis=redis)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _get_or_create_portfolio(self) -> Portfolio:
        """Return the single default portfolio, creating it on first use."""
        result = await self._db.execute(
            select(Portfolio).order_by(Portfolio.created_at).limit(1)
        )
        portfolio = result.scalar_one_or_none()
        if portfolio is None:
            settings = get_settings()
            portfolio = Portfolio(
                name="Default Portfolio",
                cash_balance=settings.INITIAL_CASH_BALANCE,
                initial_balance=settings.INITIAL_CASH_BALANCE,
            )
            self._db.add(portfolio)
            await self._db.commit()
            await self._db.refresh(portfolio)
        return portfolio

    async def _safe_quote_price(self, symbol: str) -> Decimal:
        try:
            quote = await self._market.get_quote(symbol)
            return Decimal(str(quote.price))
        except Exception as exc:
            logger.warning("Could not fetch quote for %s: %s", symbol, exc)
            return Decimal("0")

    async def _upsert_position_buy(
        self,
        portfolio_id: uuid.UUID,
        symbol: str,
        qty: Decimal,
        fill_price: Decimal,
    ) -> None:
        result = await self._db.execute(
            select(Position).where(
                Position.portfolio_id == portfolio_id,
                Position.symbol == symbol,
            )
        )
        position = result.scalar_one_or_none()
        if position is None:
            position = Position(
                portfolio_id=portfolio_id,
                symbol=symbol,
                qty=_q_qty(qty),
                avg_cost=_q_price(fill_price),
                current_price=_q_price(fill_price),
            )
            self._db.add(position)
        else:
            existing_qty = Decimal(str(position.qty))
            existing_cost = Decimal(str(position.avg_cost))
            new_qty = existing_qty + qty
            # Weighted-average cost basis using Decimal arithmetic throughout.
            new_avg_cost = (existing_qty * existing_cost + qty * fill_price) / new_qty
            position.qty = _q_qty(new_qty)  # type: ignore[assignment]
            position.avg_cost = _q_price(new_avg_cost)  # type: ignore[assignment]
            position.current_price = _q_price(fill_price)  # type: ignore[assignment]

    async def _reduce_position(self, position: Position, qty: Decimal) -> None:
        remaining = Decimal(str(position.qty)) - qty
        if remaining < Decimal("1e-9"):
            await self._db.delete(position)
        else:
            position.qty = _q_qty(remaining)  # type: ignore[assignment]

    # ------------------------------------------------------------------
    # BrokerBase interface
    # ------------------------------------------------------------------

    async def place_order(
        self,
        symbol: str,
        qty: float,
        side: str,
        order_type: str,
    ) -> dict[str, Any]:
        symbol = symbol.upper()
        portfolio = await self._get_or_create_portfolio()
        fill_price = await self._safe_quote_price(symbol)

        if fill_price <= Decimal("0"):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Unable to obtain a valid quote for {symbol}; order rejected.",
            )

        qty_dec = Decimal(str(qty))
        total_amount = _q_price(qty_dec * fill_price)
        trade_side = TradeSide(side.upper())

        if trade_side == TradeSide.BUY:
            cash = Decimal(str(portfolio.cash_balance))
            if cash < total_amount:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"Insufficient funds: need ${total_amount:,.4f}, "
                        f"available ${cash:,.4f}."
                    ),
                )
            portfolio.cash_balance = _q_price(cash - total_amount)  # type: ignore[assignment]
            await self._upsert_position_buy(portfolio.id, symbol, qty_dec, fill_price)

        else:  # SELL
            pos_result = await self._db.execute(
                select(Position).where(
                    Position.portfolio_id == portfolio.id,
                    Position.symbol == symbol,
                )
            )
            position = pos_result.scalar_one_or_none()
            available = Decimal(str(position.qty)) if position else Decimal("0")
            if position is None or qty_dec > available + Decimal("1e-9"):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"Insufficient shares of {symbol}: "
                        f"need {qty_dec}, available {available}."
                    ),
                )
            cash = Decimal(str(portfolio.cash_balance))
            portfolio.cash_balance = _q_price(cash + total_amount)  # type: ignore[assignment]
            await self._reduce_position(position, qty_dec)

        now = datetime.now(UTC)
        trade = Trade(
            portfolio_id=portfolio.id,
            symbol=symbol,
            side=trade_side,
            qty=_q_qty(qty_dec),
            price=_q_price(fill_price),
            total_amount=total_amount,
            status=TradeStatus.FILLED,
            source=TradeSource.MANUAL,
            executed_at=now,
        )
        self._db.add(trade)
        await self._db.commit()
        await self._db.refresh(trade)

        return {
            "id": trade.id,
            "symbol": trade.symbol,
            "side": trade.side.value,
            "qty": trade.qty,
            "price": trade.price,
            "total_amount": trade.total_amount,
            "status": trade.status.value,
            "source": trade.source.value,
            "executed_at": trade.executed_at,
            "created_at": trade.created_at,
        }

    async def get_positions(self) -> list[dict[str, Any]]:
        portfolio = await self._get_or_create_portfolio()
        result = await self._db.execute(
            select(Position).where(Position.portfolio_id == portfolio.id)
        )
        positions = list(result.scalars().all())

        if not positions:
            return []

        prices = await asyncio.gather(
            *[self._safe_quote_price(pos.symbol) for pos in positions]
        )

        out: list[dict[str, Any]] = []
        for pos, current_price in zip(positions, prices):
            avg_cost = Decimal(str(pos.avg_cost))
            qty = Decimal(str(pos.qty))
            effective_price = current_price if current_price > Decimal("0") else avg_cost
            market_value = _q_price(qty * effective_price)
            unrealized_pnl = _q_price((effective_price - avg_cost) * qty)
            unrealized_pnl_pct = (
                _q_price((effective_price - avg_cost) / avg_cost * Decimal("100"))
                if avg_cost > Decimal("0")
                else Decimal("0")
            )
            out.append(
                {
                    "id": pos.id,
                    "symbol": pos.symbol,
                    "qty": qty,
                    "avg_cost": avg_cost,
                    "current_price": effective_price,
                    "market_value": market_value,
                    "unrealized_pnl": unrealized_pnl,
                    "unrealized_pnl_pct": unrealized_pnl_pct,
                }
            )
        return out

    async def get_balance(self) -> dict[str, Any]:
        portfolio = await self._get_or_create_portfolio()
        return {
            "portfolio_id": portfolio.id,
            "name": portfolio.name,
            "cash_balance": Decimal(str(portfolio.cash_balance)),
            "initial_balance": Decimal(str(portfolio.initial_balance)),
        }

    async def get_trade_history(
        self,
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        portfolio = await self._get_or_create_portfolio()

        count_result = await self._db.execute(
            select(func.count(Trade.id)).where(Trade.portfolio_id == portfolio.id)
        )
        total: int = count_result.scalar_one()

        offset = (page - 1) * page_size
        trades_result = await self._db.execute(
            select(Trade)
            .where(Trade.portfolio_id == portfolio.id)
            .order_by(Trade.created_at.desc())
            .limit(page_size)
            .offset(offset)
        )
        trades = list(trades_result.scalars().all())

        return {
            "trades": [
                {
                    "id": t.id,
                    "symbol": t.symbol,
                    "side": t.side.value,
                    "qty": Decimal(str(t.qty)),
                    "price": Decimal(str(t.price)),
                    "total_amount": Decimal(str(t.total_amount)),
                    "status": t.status.value,
                    "source": t.source.value,
                    "executed_at": t.executed_at,
                    "created_at": t.created_at,
                }
                for t in trades
            ],
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    async def get_order_status(self, order_id: str) -> dict[str, Any]:
        result = await self._db.execute(
            select(Trade).where(Trade.id == uuid.UUID(order_id))
        )
        trade = result.scalar_one_or_none()
        if trade is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Order {order_id} not found.",
            )
        return {
            "id": trade.id,
            "symbol": trade.symbol,
            "side": trade.side.value,
            "qty": Decimal(str(trade.qty)),
            "price": Decimal(str(trade.price)),
            "total_amount": Decimal(str(trade.total_amount)),
            "status": trade.status.value,
            "executed_at": trade.executed_at,
            "created_at": trade.created_at,
        }
