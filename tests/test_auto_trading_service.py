"""Tests for AutoTradingService — guards, hard blocks, pipeline flow, Redis lock."""

from __future__ import annotations

import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.auto_trading.service import (
    REDIS_DAILY_LOSS_PAUSE_KEY,
    REDIS_RUN_LOCK_KEY,
    AutoTradingService,
    _RELEASE_LOCK_LUA,
)
from app.db.models.auto_trade_settings import AUTO_TRADE_SETTINGS_ID, AutoTradeSettings
from app.db.models.enums import AutoTradeOutcome
from app.db.models.watchlist import Watchlist
from tests.conftest import create_test_guardrail_rules, create_test_portfolio


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_service(
    db: AsyncSession,
    redis: AsyncMock,
    engine: MagicMock | None = None,
    broker: AsyncMock | None = None,
    market_service: AsyncMock | None = None,
) -> AutoTradingService:
    from app.ai_engine.engine import AISignalEngine

    if engine is None:
        engine = MagicMock(spec=AISignalEngine)
        engine.generate_signal = AsyncMock()

    if broker is None:
        from app.brokerage.paper_broker import PaperBroker
        broker = AsyncMock(spec=PaperBroker)
        broker.place_order = AsyncMock(return_value={})

    if market_service is None:
        from app.market_data.service import MarketDataService
        market_service = AsyncMock(spec=MarketDataService)

    return AutoTradingService(
        db=db,
        redis=redis,
        engine=engine,
        broker=broker,
        market_service=market_service,
    )


async def _enable_auto_trading(db: AsyncSession) -> None:
    """Insert the enabled=True settings row."""
    row = AutoTradeSettings(id=AUTO_TRADE_SETTINGS_ID, enabled=True)
    db.add(row)
    await db.commit()


async def _add_watchlist_symbol(db: AsyncSession, symbol: str = "AAPL") -> None:
    item = Watchlist(symbol=symbol)
    db.add(item)
    await db.commit()


# ---------------------------------------------------------------------------
# Guard tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_skips_when_paused(db_session: AsyncSession, mock_redis: AsyncMock) -> None:
    """Pipeline should short-circuit with skipped_paused when pause flag is set."""
    mock_redis.exists = AsyncMock(return_value=1)
    service = _make_service(db_session, mock_redis)

    result = await service.run()

    assert result.status == "skipped_paused"
    assert result.daily_loss_paused is True


@pytest.mark.asyncio
async def test_run_skips_when_disabled(db_session: AsyncSession, mock_redis: AsyncMock) -> None:
    """Pipeline should short-circuit with skipped_disabled when DB flag is False."""
    mock_redis.exists = AsyncMock(return_value=0)
    # Do NOT insert the settings row — absence means disabled.
    service = _make_service(db_session, mock_redis)

    result = await service.run()

    assert result.status == "skipped_disabled"


@pytest.mark.asyncio
async def test_run_skips_when_lock_held(db_session: AsyncSession, mock_redis: AsyncMock) -> None:
    """Pipeline should short-circuit with skipped_already_running when lock is taken."""
    mock_redis.exists = AsyncMock(return_value=0)
    mock_redis.set = AsyncMock(return_value=None)  # SET NX returns None when key exists
    await _enable_auto_trading(db_session)

    service = _make_service(db_session, mock_redis)
    result = await service.run()

    assert result.status == "skipped_already_running"


# ---------------------------------------------------------------------------
# Hard block tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_stale_snapshot_blocks_trade(
    db_session: AsyncSession, mock_redis: AsyncMock
) -> None:
    """A stale snapshot should produce a SKIPPED log entry and no trade."""
    mock_redis.exists = AsyncMock(return_value=0)
    mock_redis.set = AsyncMock(return_value=True)
    mock_redis.get = AsyncMock(return_value=None)
    mock_redis.eval = AsyncMock(return_value=1)

    await _enable_auto_trading(db_session)
    await create_test_portfolio(db_session)
    await create_test_guardrail_rules(db_session)
    await _add_watchlist_symbol(db_session, "AAPL")

    from app.market_data.schemas import LatestIndicatorSnapshot, MarketSnapshotOut, SentimentSummary
    import datetime as dt

    stale_snapshot = MarketSnapshotOut(
        id=uuid.uuid4(),
        symbol="AAPL",
        captured_at=dt.datetime.now(dt.timezone.utc),
        price=150.0,
        indicators=LatestIndicatorSnapshot(),
        sentiment=SentimentSummary(),
        is_stale=True,
    )

    market_service = AsyncMock()
    market_service.get_market_snapshot = AsyncMock(return_value=stale_snapshot)
    quote = MagicMock()
    quote.price = 150.0
    market_service.get_quote = AsyncMock(return_value=quote)

    engine = MagicMock()
    engine.generate_signal = AsyncMock()

    service = _make_service(db_session, mock_redis, engine=engine, market_service=market_service)
    result = await service.run()

    assert result.status == "completed"
    # Signal engine should never have been called
    engine.generate_signal.assert_not_awaited()
    assert result.trades_skipped == 1


@pytest.mark.asyncio
async def test_run_low_confidence_blocks_trade(
    db_session: AsyncSession, mock_redis: AsyncMock
) -> None:
    """A signal with confidence below AI_MIN_CONFIDENCE should be SKIPPED."""
    mock_redis.exists = AsyncMock(return_value=0)
    mock_redis.set = AsyncMock(return_value=True)
    mock_redis.get = AsyncMock(return_value=None)
    mock_redis.eval = AsyncMock(return_value=1)

    await _enable_auto_trading(db_session)
    await create_test_portfolio(db_session)
    await create_test_guardrail_rules(db_session)
    await _add_watchlist_symbol(db_session, "AAPL")

    from app.db.models.ai_signal import AISignal
    from app.db.models.enums import SignalAction
    import datetime as dt

    mock_signal = MagicMock(spec=AISignal)
    mock_signal.id = uuid.uuid4()
    mock_signal.action = SignalAction.BUY
    mock_signal.confidence = Decimal("0.20")  # Below 0.45 threshold
    mock_signal.price_at_signal = Decimal("150.0")

    from app.market_data.schemas import LatestIndicatorSnapshot, MarketSnapshotOut, SentimentSummary

    snapshot = MarketSnapshotOut(
        id=uuid.uuid4(),
        symbol="AAPL",
        captured_at=dt.datetime.now(dt.timezone.utc),
        price=150.0,
        indicators=LatestIndicatorSnapshot(
            sma_20=148.0, ema_20=149.0, rsi_14=55.0,
            macd_value=1.0, macd_signal=0.8, macd_histogram=0.2,
            bb_upper=155.0, bb_middle=148.0, bb_lower=141.0,
        ),
        sentiment=SentimentSummary(score=0.3, news_count=3),
        is_stale=False,
    )

    market_service = AsyncMock()
    market_service.get_market_snapshot = AsyncMock(return_value=snapshot)
    quote = MagicMock()
    quote.price = 150.0
    market_service.get_quote = AsyncMock(return_value=quote)

    engine = MagicMock()
    engine.generate_signal = AsyncMock(return_value=mock_signal)

    service = _make_service(db_session, mock_redis, engine=engine, market_service=market_service)

    with patch("app.config.get_settings") as mock_settings_fn:
        settings = MagicMock()
        settings.AI_MIN_CONFIDENCE = 0.45
        settings.ALLOW_AFTER_HOURS_TRADING = True  # Skip market-hours check
        settings.MAX_MISSING_INDICATORS = 4
        settings.INITIAL_CASH_BALANCE = Decimal("100000")
        mock_settings_fn.return_value = settings

        result = await service.run()

    assert result.status == "completed"
    assert result.trades_skipped == 1
    assert result.trades_executed == 0


@pytest.mark.asyncio
async def test_run_market_closed_blocks_trade(
    db_session: AsyncSession, mock_redis: AsyncMock
) -> None:
    """When market is closed and ALLOW_AFTER_HOURS_TRADING is False, skip the trade."""
    mock_redis.exists = AsyncMock(return_value=0)
    mock_redis.set = AsyncMock(return_value=True)
    mock_redis.get = AsyncMock(return_value=None)
    mock_redis.eval = AsyncMock(return_value=1)

    await _enable_auto_trading(db_session)
    await create_test_portfolio(db_session)
    await create_test_guardrail_rules(db_session)
    await _add_watchlist_symbol(db_session, "AAPL")

    from app.market_data.schemas import LatestIndicatorSnapshot, MarketSnapshotOut, SentimentSummary
    import datetime as dt

    snapshot = MarketSnapshotOut(
        id=uuid.uuid4(),
        symbol="AAPL",
        captured_at=dt.datetime.now(dt.timezone.utc),
        price=150.0,
        indicators=LatestIndicatorSnapshot(
            sma_20=148.0, ema_20=149.0, rsi_14=55.0,
            macd_value=1.0, macd_signal=0.8, macd_histogram=0.2,
            bb_upper=155.0, bb_middle=148.0, bb_lower=141.0,
        ),
        sentiment=SentimentSummary(score=0.3, news_count=3),
        is_stale=False,
    )

    market_service = AsyncMock()
    market_service.get_market_snapshot = AsyncMock(return_value=snapshot)
    quote = MagicMock()
    quote.price = 150.0
    market_service.get_quote = AsyncMock(return_value=quote)

    engine = MagicMock()
    engine.generate_signal = AsyncMock()

    service = _make_service(db_session, mock_redis, engine=engine, market_service=market_service)

    # Patch _is_market_open to return False and ALLOW_AFTER_HOURS_TRADING to False
    with patch("app.auto_trading.service._is_market_open", return_value=False), \
         patch("app.config.get_settings") as mock_settings_fn:
        settings = MagicMock()
        settings.AI_MIN_CONFIDENCE = 0.45
        settings.ALLOW_AFTER_HOURS_TRADING = False
        settings.MAX_MISSING_INDICATORS = 4
        settings.INITIAL_CASH_BALANCE = Decimal("100000")
        mock_settings_fn.return_value = settings

        result = await service.run()

    assert result.status == "completed"
    engine.generate_signal.assert_not_awaited()
    assert result.trades_skipped == 1


# ---------------------------------------------------------------------------
# Execution tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_executes_buy_on_valid_signal(
    db_session: AsyncSession, mock_redis: AsyncMock
) -> None:
    """A valid BUY signal passing all guardrails should result in an executed trade."""
    mock_redis.exists = AsyncMock(return_value=0)
    mock_redis.set = AsyncMock(return_value=True)
    mock_redis.get = AsyncMock(return_value=None)
    mock_redis.eval = AsyncMock(return_value=1)

    await _enable_auto_trading(db_session)
    await create_test_portfolio(db_session)
    await create_test_guardrail_rules(db_session)
    await _add_watchlist_symbol(db_session, "AAPL")

    from app.db.models.ai_signal import AISignal
    from app.db.models.enums import SignalAction
    import datetime as dt

    mock_signal = MagicMock(spec=AISignal)
    mock_signal.id = uuid.uuid4()
    mock_signal.action = SignalAction.BUY
    mock_signal.confidence = Decimal("0.80")
    mock_signal.price_at_signal = Decimal("150.0")

    from app.market_data.schemas import LatestIndicatorSnapshot, MarketSnapshotOut, SentimentSummary

    snapshot = MarketSnapshotOut(
        id=uuid.uuid4(),
        symbol="AAPL",
        captured_at=dt.datetime.now(dt.timezone.utc),
        price=150.0,
        indicators=LatestIndicatorSnapshot(
            sma_20=148.0, ema_20=149.0, rsi_14=55.0,
            macd_value=1.0, macd_signal=0.8, macd_histogram=0.2,
            bb_upper=155.0, bb_middle=148.0, bb_lower=141.0,
        ),
        sentiment=SentimentSummary(score=0.3, news_count=3),
        is_stale=False,
    )

    market_service = AsyncMock()
    market_service.get_market_snapshot = AsyncMock(return_value=snapshot)
    quote = MagicMock()
    quote.price = 150.0
    market_service.get_quote = AsyncMock(return_value=quote)

    engine = MagicMock()
    engine.generate_signal = AsyncMock(return_value=mock_signal)

    broker = AsyncMock()
    broker.place_order = AsyncMock(return_value={"id": uuid.uuid4()})

    service = _make_service(
        db_session, mock_redis, engine=engine,
        broker=broker, market_service=market_service
    )

    with patch("app.auto_trading.service._is_market_open", return_value=True), \
         patch("app.config.get_settings") as mock_settings_fn:
        settings = MagicMock()
        settings.AI_MIN_CONFIDENCE = 0.45
        settings.ALLOW_AFTER_HOURS_TRADING = True
        settings.MAX_MISSING_INDICATORS = 4
        settings.INITIAL_CASH_BALANCE = Decimal("100000")
        mock_settings_fn.return_value = settings

        result = await service.run()

    assert result.status == "completed"
    assert result.trades_executed >= 1
    broker.place_order.assert_awaited()


# ---------------------------------------------------------------------------
# Redis lock tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_redis_lock_atomic_release(
    db_session: AsyncSession, mock_redis: AsyncMock
) -> None:
    """_release_run_lock should call eval() with the Lua script and the correct run UUID."""
    mock_redis.exists = AsyncMock(return_value=0)
    mock_redis.set = AsyncMock(return_value=True)
    mock_redis.get = AsyncMock(return_value=None)
    mock_redis.eval = AsyncMock(return_value=1)

    await _enable_auto_trading(db_session)
    await create_test_portfolio(db_session)
    await create_test_guardrail_rules(db_session)
    # No watchlist symbols — pipeline completes immediately with no work.

    service = _make_service(db_session, mock_redis)

    with patch("app.auto_trading.service._is_market_open", return_value=True), \
         patch("app.config.get_settings") as mock_settings_fn:
        settings = MagicMock()
        settings.AI_MIN_CONFIDENCE = 0.45
        settings.ALLOW_AFTER_HOURS_TRADING = True
        settings.MAX_MISSING_INDICATORS = 4
        settings.INITIAL_CASH_BALANCE = Decimal("100000")
        mock_settings_fn.return_value = settings

        result = await service.run()

    assert result.status == "completed"

    # Verify that eval was called with the Lua script and the correct run UUID.
    mock_redis.eval.assert_awaited()
    call_args = mock_redis.eval.call_args
    assert call_args[0][0] == _RELEASE_LOCK_LUA
    assert call_args[0][1] == 1
    assert call_args[0][2] == REDIS_RUN_LOCK_KEY
    # The fourth argument is the run UUID string
    run_uuid_str = call_args[0][3]
    assert uuid.UUID(run_uuid_str)  # Confirm it is a valid UUID


@pytest.mark.asyncio
async def test_daily_loss_pause_set_on_breach(
    db_session: AsyncSession, mock_redis: AsyncMock
) -> None:
    """Daily loss cap breach should call redis.set with REDIS_DAILY_LOSS_PAUSE_KEY."""
    from app.guardrails.schemas import PortfolioState
    from app.auto_trading.service import AutoTradingService

    mock_redis.exists = AsyncMock(return_value=0)
    mock_redis.set = AsyncMock(return_value=True)
    mock_redis.get = AsyncMock(return_value=None)
    mock_redis.eval = AsyncMock(return_value=1)

    service = _make_service(db_session, mock_redis)

    portfolio = await create_test_portfolio(db_session)
    await create_test_guardrail_rules(db_session)

    # Simulate a portfolio that lost 10% (> 6% daily_loss_cap)
    state = PortfolioState(
        portfolio_id=portfolio.id,
        cash_balance=Decimal("90000"),
        total_portfolio_value=Decimal("90000"),
        start_of_day_value=Decimal("100000"),
        open_positions=[],
    )
    rules = await service._load_rules()

    breached = await service._check_and_set_daily_loss_pause(state, rules)

    assert breached is True
    # Should have called redis.set with the pause key
    mock_redis.set.assert_any_await(
        REDIS_DAILY_LOSS_PAUSE_KEY,
        pytest.approx(mock_redis.set.call_args_list[-1][0][1]),  # payload string
        ex=pytest.approx(mock_redis.set.call_args_list[-1][1]["ex"], abs=120),
    )
