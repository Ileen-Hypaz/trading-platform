import uuid
from datetime import datetime

from sqlalchemy import DateTime, Enum, Numeric, String, Text, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.db.models.enums import SignalAction


class AISignal(Base):
    __tablename__ = "ai_signals"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    symbol: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    action: Mapped[SignalAction] = mapped_column(
        Enum(SignalAction, name="signal_action", create_type=False), nullable=False
    )
    confidence: Mapped[float] = mapped_column(
        Numeric(5, 4), nullable=False
    )  # 0.0000 – 1.0000
    rationale: Mapped[str] = mapped_column(Text, nullable=False)
    price_at_signal: Mapped[float] = mapped_column(Numeric(18, 4), nullable=False)
    model_id: Mapped[str] = mapped_column(String(100), nullable=False)
    generated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Relationships
    trades: Mapped[list["Trade"]] = relationship(  # type: ignore[name-defined]  # noqa: F821
        "Trade", back_populates="ai_signal"
    )
