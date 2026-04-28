import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


class GuardrailLog(Base):
    __tablename__ = "guardrail_logs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    rule_name: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    triggered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    trade_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("trades.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    portfolio_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("portfolios.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    extra: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)

    # Relationships
    trade: Mapped["Trade | None"] = relationship(  # type: ignore[name-defined]  # noqa: F821
        "Trade", back_populates="guardrail_logs"
    )
    portfolio: Mapped["Portfolio | None"] = relationship(  # type: ignore[name-defined]  # noqa: F821
        "Portfolio", back_populates="guardrail_logs"
    )
