"""Shared pytest fixtures for the trading platform backend test suite.

Uses aiosqlite (in-memory SQLite via async SQLAlchemy) so tests run without
a real PostgreSQL or Redis instance.  PostgreSQL-specific dialect features
(JSONB, UUID) are replaced by SQLite equivalents at the schema level.
"""

from __future__ import annotations

import os
import uuid
from decimal import Decimal
from typing import AsyncGenerator
from unittest.mock import AsyncMock, MagicMock

# ---------------------------------------------------------------------------
# Stub required environment variables BEFORE any app imports so that
# app/db/base.py (which calls get_settings() at module level) does not fail.
# ---------------------------------------------------------------------------
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-anthropic-key")
# Disable auth so tests don't need to supply Bearer tokens.
os.environ.setdefault("APP_AUTH_ENABLED", "false")
# Bust the lru_cache so Settings() re-reads the patched env vars.
from app.config import get_settings  # noqa: E402
get_settings.cache_clear()

import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app.db.base import Base
from app.db.models import (  # noqa: F401 — import all models so metadata is populated
    GuardrailConfig,
    Portfolio,
    Position,
    Trade,
)
from app.db.models.auto_trade_log import AutoTradeLog  # noqa: F401
from app.db.models.auto_trade_settings import AutoTradeSettings  # noqa: F401
from app.db.models.ai_signal import AISignal  # noqa: F401
from app.db.models.enums import TradeSide, TradeSource, TradeStatus

# ---------------------------------------------------------------------------
# In-memory SQLite async session
# ---------------------------------------------------------------------------

DATABASE_URL = "sqlite+aiosqlite:///:memory:"


@pytest_asyncio.fixture
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    """Yield a fresh in-memory SQLite async session per test.

    All tables are created before the test and dropped afterwards.
    StaticPool ensures all connections share the same in-memory database.
    """
    engine = create_async_engine(
        DATABASE_URL,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    # SQLite does not support all column types (JSONB, UUID) — use String fallback.
    # We patch the column type at the metadata level before creating tables.
    from sqlalchemy import String, Text, TypeDecorator
    from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID

    import json as _json

    class _StrUUID(TypeDecorator):  # type: ignore[type-arg]
        """Stores UUID as a plain VARCHAR(36) in SQLite; returns uuid.UUID on read."""

        impl = String(36)
        cache_ok = True

        def process_bind_param(self, value: object, dialect: object) -> str | None:  # type: ignore[override]
            if value is None:
                return None
            return str(value)

        def process_result_value(self, value: object, dialect: object) -> uuid.UUID | None:  # type: ignore[override]
            if value is None:
                return None
            return uuid.UUID(str(value))

    class _JsonText(TypeDecorator):  # type: ignore[type-arg]
        """Stores JSON as TEXT in SQLite; round-trips via json.dumps/loads."""

        impl = Text()
        cache_ok = True

        def process_bind_param(self, value: object, dialect: object) -> str | None:  # type: ignore[override]
            if value is None:
                return None
            return _json.dumps(value)

        def process_result_value(self, value: object, dialect: object) -> object:  # type: ignore[override]
            if value is None:
                return None
            return _json.loads(str(value))

    # Map PostgreSQL-specific types to SQLite-compatible ones.
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, PG_UUID):
                col.type = _StrUUID()
            elif isinstance(col.type, JSONB):
                col.type = _JsonText()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async with session_factory() as session:
        yield session

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)

    await engine.dispose()


# ---------------------------------------------------------------------------
# Mock Redis client
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_redis() -> AsyncMock:
    """Return a mock aioredis.Redis client."""
    redis = AsyncMock()
    redis.exists = AsyncMock(return_value=0)
    redis.set = AsyncMock(return_value=True)
    redis.get = AsyncMock(return_value=None)
    redis.delete = AsyncMock(return_value=1)
    redis.ttl = AsyncMock(return_value=-1)
    redis.eval = AsyncMock(return_value=1)
    return redis


# ---------------------------------------------------------------------------
# Mock Anthropic client
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_anthropic_client() -> MagicMock:
    """Return a mock Anthropic client that returns a valid BUY signal."""
    client = MagicMock()
    msg = MagicMock()
    msg.id = "msg_test"
    msg.type = "message"
    msg.role = "assistant"
    msg.model = "claude-sonnet-4-5-20250929"
    msg.stop_reason = "tool_use"
    msg.stop_sequence = None

    tool_block = MagicMock()
    tool_block.type = "tool_use"
    tool_block.id = "toolu_test"
    tool_block.name = "generate_signal"
    tool_block.input = {
        "signal": "BUY",
        "confidence": 0.75,
        "rationale": "Strong bullish signals across all indicators.",
    }

    msg.content = [tool_block]

    usage = MagicMock()
    usage.input_tokens = 500
    usage.output_tokens = 50
    usage.cache_creation_input_tokens = 0
    usage.cache_read_input_tokens = 0
    msg.usage = usage

    client.messages.create.return_value = msg
    return client


# ---------------------------------------------------------------------------
# Mock MarketDataService
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_market_service() -> AsyncMock:
    """Return a mock MarketDataService that returns a $150 quote."""
    from app.market_data.schemas import (
        LatestIndicatorSnapshot,
        MarketSnapshotOut,
        SentimentSummary,
    )

    service = AsyncMock()

    snapshot = MarketSnapshotOut(
        id=uuid.uuid4(),
        symbol="AAPL",
        captured_at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
        price=150.0,
        indicators=LatestIndicatorSnapshot(
            sma_20=148.0,
            ema_20=149.0,
            rsi_14=55.0,
            macd_value=1.2,
            macd_signal=0.8,
            macd_histogram=0.4,
            bb_upper=155.0,
            bb_middle=148.0,
            bb_lower=141.0,
        ),
        sentiment=SentimentSummary(score=0.3, label="Somewhat-Bullish", news_count=3),
        is_stale=False,
    )
    service.get_market_snapshot = AsyncMock(return_value=snapshot)

    quote = MagicMock()
    quote.price = 150.0
    service.get_quote = AsyncMock(return_value=quote)
    return service


# ---------------------------------------------------------------------------
# Portfolio helper
# ---------------------------------------------------------------------------


async def create_test_portfolio(
    session: AsyncSession,
    cash_balance: Decimal = Decimal("100000.00"),
    initial_balance: Decimal = Decimal("100000.00"),
    name: str = "Test Portfolio",
) -> Portfolio:
    """Insert a portfolio with Decimal balances and return the ORM row."""
    portfolio = Portfolio(
        id=uuid.uuid4(),
        name=name,
        cash_balance=cash_balance,
        initial_balance=initial_balance,
    )
    session.add(portfolio)
    await session.commit()
    await session.refresh(portfolio)
    return portfolio


async def create_test_guardrail_rules(session: AsyncSession) -> None:
    """Seed the six default guardrail rules for use in tests."""
    rules = [
        GuardrailConfig(
            rule_name="max_risk_per_trade",
            value=Decimal("0.020000"),
            enabled=True,
            description="Max fraction of portfolio per BUY",
        ),
        GuardrailConfig(
            rule_name="stop_loss_pct",
            value=Decimal("0.050000"),
            enabled=True,
            description="Auto-sell threshold (loss)",
        ),
        GuardrailConfig(
            rule_name="take_profit_pct",
            value=Decimal("0.100000"),
            enabled=True,
            description="Auto-sell threshold (gain)",
        ),
        GuardrailConfig(
            rule_name="daily_loss_cap",
            value=Decimal("0.060000"),
            enabled=True,
            description="Pause trading if daily loss exceeds cap",
        ),
        GuardrailConfig(
            rule_name="max_concurrent_positions",
            value=Decimal("5.000000"),
            enabled=True,
            description="Max open positions at one time",
        ),
        GuardrailConfig(
            rule_name="max_daily_trades",
            value=Decimal("10.000000"),
            enabled=True,
            description="Max trades per calendar day",
        ),
    ]
    session.add_all(rules)
    await session.commit()
