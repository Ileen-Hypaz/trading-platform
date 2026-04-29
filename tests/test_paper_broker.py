"""Tests for PaperBroker — Decimal arithmetic, order placement, P&L."""

from __future__ import annotations

import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokerage.paper_broker import PaperBroker, _q_price, _q_qty
from app.db.models import Portfolio, Position
from app.db.models.enums import TradeSide
from tests.conftest import create_test_portfolio


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_broker(session: AsyncSession, price: float = 150.0) -> PaperBroker:
    """Construct a PaperBroker backed by the test session with a mocked market service."""
    mock_redis = AsyncMock()
    broker = PaperBroker(db=session, redis=mock_redis)
    quote = MagicMock()
    quote.price = price
    broker._market = AsyncMock()
    broker._market.get_quote = AsyncMock(return_value=quote)
    return broker


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_place_order_buy_deducts_cash(db_session: AsyncSession) -> None:
    """Buying shares should deduct the correct total_amount from cash_balance."""
    portfolio = await create_test_portfolio(db_session, cash_balance=Decimal("10000.00"))
    broker = _make_broker(db_session, price=100.0)

    result = await broker.place_order(symbol="AAPL", qty=10.0, side="BUY", order_type="market")

    await db_session.refresh(portfolio)
    expected_cash = Decimal("10000.00") - _q_price(Decimal("100.0") * Decimal("10.0"))
    assert Decimal(str(portfolio.cash_balance)) == expected_cash
    assert result["qty"] == _q_qty(Decimal("10"))
    assert result["price"] == _q_price(Decimal("100.0"))
    assert result["side"] == TradeSide.BUY.value


@pytest.mark.asyncio
async def test_place_order_buy_insufficient_funds(db_session: AsyncSession) -> None:
    """Buying more than cash allows should raise HTTP 400."""
    from fastapi import HTTPException

    await create_test_portfolio(db_session, cash_balance=Decimal("500.00"))
    broker = _make_broker(db_session, price=100.0)

    with pytest.raises(HTTPException) as exc_info:
        await broker.place_order(symbol="AAPL", qty=10.0, side="BUY", order_type="market")

    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_place_order_sell_reduces_position(db_session: AsyncSession) -> None:
    """Selling shares should reduce the position qty and credit cash."""
    portfolio = await create_test_portfolio(db_session, cash_balance=Decimal("0.00"))
    pos = Position(
        portfolio_id=portfolio.id,
        symbol="AAPL",
        qty=Decimal("10.000000"),
        avg_cost=Decimal("100.0000"),
        current_price=Decimal("150.0000"),
    )
    db_session.add(pos)
    await db_session.commit()

    broker = _make_broker(db_session, price=150.0)
    result = await broker.place_order(symbol="AAPL", qty=5.0, side="SELL", order_type="market")

    await db_session.refresh(portfolio)
    await db_session.refresh(pos)

    assert Decimal(str(pos.qty)) == Decimal("5.000000")
    assert Decimal(str(portfolio.cash_balance)) == _q_price(Decimal("150.0") * Decimal("5.0"))
    assert result["side"] == TradeSide.SELL.value


@pytest.mark.asyncio
async def test_place_order_sell_no_position_raises(db_session: AsyncSession) -> None:
    """Selling a symbol with no open position should raise HTTP 400."""
    from fastapi import HTTPException

    await create_test_portfolio(db_session)
    broker = _make_broker(db_session, price=150.0)

    with pytest.raises(HTTPException) as exc_info:
        await broker.place_order(symbol="AAPL", qty=1.0, side="SELL", order_type="market")

    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_weighted_avg_cost_on_multiple_buys(db_session: AsyncSession) -> None:
    """Buying the same symbol twice should produce a correct weighted-average cost."""
    await create_test_portfolio(db_session, cash_balance=Decimal("100000.00"))
    broker = _make_broker(db_session, price=100.0)

    # First BUY: 10 @ $100
    await broker.place_order(symbol="AAPL", qty=10.0, side="BUY", order_type="market")

    # Change price and buy again: 10 @ $120
    broker._market.get_quote.return_value = MagicMock(price=120.0)
    await broker.place_order(symbol="AAPL", qty=10.0, side="BUY", order_type="market")

    from sqlalchemy import select
    result = await db_session.execute(
        select(Position).where(Position.symbol == "AAPL")
    )
    pos = result.scalar_one()

    # Expected: (10×100 + 10×120) / 20 = 110.0
    expected_avg = _q_price(Decimal("110.0"))
    assert Decimal(str(pos.avg_cost)) == expected_avg
    assert Decimal(str(pos.qty)) == _q_qty(Decimal("20.0"))


@pytest.mark.asyncio
async def test_get_positions_returns_live_pnl(db_session: AsyncSession) -> None:
    """get_positions should compute unrealized_pnl using current price."""
    portfolio = await create_test_portfolio(db_session, cash_balance=Decimal("0.00"))
    avg_cost = Decimal("100.0000")
    pos = Position(
        portfolio_id=portfolio.id,
        symbol="TSLA",
        qty=Decimal("5.000000"),
        avg_cost=avg_cost,
        current_price=avg_cost,
    )
    db_session.add(pos)
    await db_session.commit()

    broker = _make_broker(db_session, price=120.0)
    positions = await broker.get_positions()

    assert len(positions) == 1
    p = positions[0]
    assert p["symbol"] == "TSLA"
    # unrealized_pnl = (120 - 100) * 5 = 100
    assert p["unrealized_pnl"] == _q_price(Decimal("100.0"))
    assert p["market_value"] == _q_price(Decimal("600.0"))
