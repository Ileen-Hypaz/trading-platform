import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import DateTime, Integer, Numeric, String, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class MarketSnapshot(Base):
    """Persisted aggregation of technical indicators and news sentiment for a symbol.

    A new row is written each time an aggregation is requested; older rows are
    retained for audit and replay by the AI signal engine.  The scalar indicator
    columns hold the *latest* data-point values so they can be queried directly
    without deserialising JSON.  The JSONB columns carry the full series and all
    news items for rich AI context.
    """

    __tablename__ = "market_snapshots"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    symbol: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    captured_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )
    price: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)

    # Latest scalar values from each indicator series (nullable: may be missing
    # when the external API is unavailable or the symbol has insufficient history)
    sma_20: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    ema_20: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    rsi_14: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    macd_value: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    macd_signal: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    macd_histogram: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    bb_upper: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    bb_middle: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    bb_lower: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)

    # Aggregate news sentiment (relevance-weighted average of ticker_sentiment_score)
    sentiment_score: Mapped[Decimal | None] = mapped_column(Numeric(5, 4), nullable=True)
    sentiment_label: Mapped[str | None] = mapped_column(String(50), nullable=True)
    news_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )

    # Full series + news payload for AI engine consumption
    raw_indicators: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    raw_news: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
