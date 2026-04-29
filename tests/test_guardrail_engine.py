"""Tests for GuardrailEngine — all six rules and approval path."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import GuardrailConfig, Portfolio, Position, Trade
from app.db.models.enums import TradeSide, TradeSource, TradeStatus
from app.guardrails.engine import GuardrailEngine
from app.guardrails.schemas import PortfolioState, PositionSnapshot, TradeProposal
from tests.conftest import create_test_guardrail_rules, create_test_portfolio


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _build_portfolio_state(
    portfolio: Portfolio,
    cash: Decimal = Decimal("50000"),
    total: Decimal = Decimal("100000"),
    start: Decimal = Decimal("100000"),
    positions: list[PositionSnapshot] | None = None,
) -> PortfolioState:
    return PortfolioState(
        portfolio_id=portfolio.id,
        cash_balance=cash,
        total_portfolio_value=total,
        start_of_day_value=start,
        open_positions=positions or [],
    )


def _buy_proposal(
    symbol: str = "AAPL",
    qty: Decimal = Decimal("1"),
    price: Decimal = Decimal("100"),
) -> TradeProposal:
    return TradeProposal(symbol=symbol, qty=qty, side=TradeSide.BUY, price=price)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_max_risk_per_trade_violation(db_session: AsyncSession) -> None:
    """A BUY that exceeds max_risk_per_trade (2%) of portfolio should be blocked."""
    portfolio = await create_test_portfolio(db_session)
    await create_test_guardrail_rules(db_session)

    engine = GuardrailEngine(db_session)
    # 5% of $100k = $5000 > 2% limit
    proposal = _buy_proposal(qty=Decimal("50"), price=Decimal("100"))
    state = _build_portfolio_state(portfolio)

    result = await engine.evaluate(proposal, state)

    assert not result.approved
    assert any(v.rule_name == "max_risk_per_trade" for v in result.violations)


@pytest.mark.asyncio
async def test_max_concurrent_positions_violation(db_session: AsyncSession) -> None:
    """Opening a 6th position when max is 5 should be blocked."""
    portfolio = await create_test_portfolio(db_session)
    await create_test_guardrail_rules(db_session)

    # Simulate 5 existing positions.
    existing_positions = [
        PositionSnapshot(
            symbol=sym,
            qty=Decimal("1"),
            avg_cost=Decimal("100"),
            current_price=Decimal("100"),
            market_value=Decimal("100"),
        )
        for sym in ["A", "B", "C", "D", "E"]
    ]
    state = _build_portfolio_state(portfolio, positions=existing_positions)
    proposal = _buy_proposal(symbol="NEW")  # 6th position

    engine = GuardrailEngine(db_session)
    result = await engine.evaluate(proposal, state)

    assert not result.approved
    assert any(v.rule_name == "max_concurrent_positions" for v in result.violations)


@pytest.mark.asyncio
async def test_max_daily_trades_violation(db_session: AsyncSession) -> None:
    """Having 10 trades already today should block the next trade."""
    portfolio = await create_test_portfolio(db_session)
    await create_test_guardrail_rules(db_session)

    now = datetime.now(UTC)
    for _ in range(10):
        trade = Trade(
            portfolio_id=portfolio.id,
            symbol="AAPL",
            side=TradeSide.BUY,
            qty=Decimal("1"),
            price=Decimal("100"),
            total_amount=Decimal("100"),
            status=TradeStatus.FILLED,
            source=TradeSource.AUTO,
            executed_at=now,
        )
        db_session.add(trade)
    await db_session.commit()

    engine = GuardrailEngine(db_session)
    state = _build_portfolio_state(portfolio)
    proposal = _buy_proposal()

    result = await engine.evaluate(proposal, state)

    assert not result.approved
    assert any(v.rule_name == "max_daily_trades" for v in result.violations)


@pytest.mark.asyncio
async def test_daily_loss_cap_violation(db_session: AsyncSession) -> None:
    """A portfolio that lost >6% of start-of-day value should be blocked."""
    portfolio = await create_test_portfolio(db_session)
    await create_test_guardrail_rules(db_session)

    engine = GuardrailEngine(db_session)
    # start=$100k, current=$93k → 7% loss > 6% cap
    state = _build_portfolio_state(
        portfolio,
        total=Decimal("93000"),
        start=Decimal("100000"),
    )
    proposal = _buy_proposal()

    result = await engine.evaluate(proposal, state)

    assert not result.approved
    assert any(v.rule_name == "daily_loss_cap" for v in result.violations)


@pytest.mark.asyncio
async def test_stop_loss_trigger(db_session: AsyncSession) -> None:
    """A position that dropped 6% below avg_cost (>5% threshold) should trigger stop-loss."""
    from unittest.mock import AsyncMock

    portfolio = await create_test_portfolio(db_session)
    await create_test_guardrail_rules(db_session)

    avg_cost = Decimal("100")
    current_price = Decimal("93")  # -7% → exceeds 5% stop-loss

    positions = [
        PositionSnapshot(
            symbol="AAPL",
            qty=Decimal("10"),
            avg_cost=avg_cost,
            current_price=current_price,
            market_value=current_price * Decimal("10"),
        )
    ]

    mock_broker = AsyncMock()
    mock_broker.place_order = AsyncMock(return_value={})

    engine = GuardrailEngine(db_session)
    triggers = await engine.check_stop_loss_take_profit(
        positions=positions,
        portfolio_id=portfolio.id,
        broker=mock_broker,
    )

    assert len(triggers) == 1
    assert triggers[0].trigger_type == "stop_loss"
    assert triggers[0].symbol == "AAPL"
    mock_broker.place_order.assert_awaited_once()


@pytest.mark.asyncio
async def test_take_profit_trigger(db_session: AsyncSession) -> None:
    """A position that gained 12% (>10% threshold) should trigger take-profit."""
    from unittest.mock import AsyncMock

    portfolio = await create_test_portfolio(db_session)
    await create_test_guardrail_rules(db_session)

    avg_cost = Decimal("100")
    current_price = Decimal("113")  # +13%

    positions = [
        PositionSnapshot(
            symbol="TSLA",
            qty=Decimal("5"),
            avg_cost=avg_cost,
            current_price=current_price,
            market_value=current_price * Decimal("5"),
        )
    ]

    mock_broker = AsyncMock()
    mock_broker.place_order = AsyncMock(return_value={})

    engine = GuardrailEngine(db_session)
    triggers = await engine.check_stop_loss_take_profit(
        positions=positions,
        portfolio_id=portfolio.id,
        broker=mock_broker,
    )

    assert len(triggers) == 1
    assert triggers[0].trigger_type == "take_profit"
    mock_broker.place_order.assert_awaited_once()


@pytest.mark.asyncio
async def test_no_violations_approved(db_session: AsyncSession) -> None:
    """A small BUY on a healthy portfolio within all limits should be approved."""
    portfolio = await create_test_portfolio(db_session)
    await create_test_guardrail_rules(db_session)

    engine = GuardrailEngine(db_session)
    # 1% of $100k = $1000 < 2% limit; no existing positions
    proposal = _buy_proposal(qty=Decimal("10"), price=Decimal("100"))
    state = _build_portfolio_state(portfolio)

    result = await engine.evaluate(proposal, state)

    assert result.approved
    assert result.violations == []
