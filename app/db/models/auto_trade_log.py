import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import DateTime, ForeignKey, Numeric, String, Text, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


class AutoTradeLog(Base):
    """Persistent record of every auto-trading decision (executed, skipped, or blocked).

    One row is written per signal evaluated per scheduler invocation.  All rows
    from a single invocation share the same ``run_id`` so callers can group and
    aggregate them easily.
    """

    __tablename__ = "auto_trade_logs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    portfolio_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("portfolios.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    signal_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("ai_signals.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    symbol: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    # BUY | SELL | HOLD stored as plain string — mirrors SignalAction values
    action: Mapped[str] = mapped_column(String(10), nullable=False)
    qty: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    price: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    # executed | skipped | blocked — mirrors AutoTradeOutcome values
    outcome: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )

    # Relationships (read-only convenience; no cascade)
    portfolio: Mapped["Portfolio | None"] = relationship(  # type: ignore[name-defined]  # noqa: F821
        "Portfolio", foreign_keys=[portfolio_id], lazy="noload"
    )
    signal: Mapped["AISignal | None"] = relationship(  # type: ignore[name-defined]  # noqa: F821
        "AISignal", foreign_keys=[signal_id], lazy="noload"
    )
