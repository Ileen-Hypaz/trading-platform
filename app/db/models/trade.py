import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import DateTime, Enum, ForeignKey, Numeric, String, Text, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.db.models.enums import TradeSide, TradeSource, TradeStatus


class Trade(Base):
    __tablename__ = "trades"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    portfolio_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("portfolios.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    symbol: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    side: Mapped[TradeSide] = mapped_column(
        Enum(TradeSide, name="trade_side", create_type=False), nullable=False
    )
    qty: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    price: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    status: Mapped[TradeStatus] = mapped_column(
        Enum(TradeStatus, name="trade_status", create_type=False),
        nullable=False,
        default=TradeStatus.PENDING,
    )
    source: Mapped[TradeSource] = mapped_column(
        Enum(TradeSource, name="trade_source", create_type=False),
        nullable=False,
        default=TradeSource.MANUAL,
    )
    ai_signal_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("ai_signals.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    executed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )

    # Relationships
    portfolio: Mapped["Portfolio"] = relationship(  # type: ignore[name-defined]  # noqa: F821
        "Portfolio", back_populates="trades"
    )
    ai_signal: Mapped["AISignal | None"] = relationship(  # type: ignore[name-defined]  # noqa: F821
        "AISignal",
        back_populates="trades",
        foreign_keys="[Trade.ai_signal_id]",
    )
    guardrail_logs: Mapped[list["GuardrailLog"]] = relationship(  # type: ignore[name-defined]  # noqa: F821
        "GuardrailLog", back_populates="trade"
    )
