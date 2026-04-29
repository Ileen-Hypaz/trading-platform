import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import Boolean, DateTime, Enum, ForeignKey, Integer, Numeric, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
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
    confidence: Mapped[Decimal] = mapped_column(
        Numeric(5, 4), nullable=False
    )  # 0.0000 – 1.0000
    rationale: Mapped[str] = mapped_column(Text, nullable=False)
    price_at_signal: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    model_id: Mapped[str] = mapped_column(String(100), nullable=False)
    generated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # ---------------------------------------------------------------------------
    # Trace / observability columns (added via migration 005_ai_signal_trace)
    # ---------------------------------------------------------------------------

    snapshot_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("market_snapshots.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # SHA-256 prefix of the system prompt — allows correlating signals to
    # the exact prompt version that produced them.
    prompt_version: Mapped[str | None] = mapped_column(String(50), nullable=True)
    # Full Anthropic Message object as returned by the API.
    raw_response: Mapped[dict | None] = mapped_column(JSONB, nullable=True)  # type: ignore[type-arg]
    # Validated SignalSchema dict extracted from the tool_use block.
    parsed_output: Mapped[dict | None] = mapped_column(JSONB, nullable=True)  # type: ignore[type-arg]
    # Token usage from the Anthropic response.
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cache_creation_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cache_read_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Model, max_tokens, and request timestamp recorded at call time.
    request_metadata: Mapped[dict | None] = mapped_column(JSONB, nullable=True)  # type: ignore[type-arg]
    # True when the parsed output passed Pydantic validation without errors.
    validation_passed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True
    )
    # Serialised EvaluationResult from GuardrailEngine (set after evaluation).
    guardrail_result: Mapped[dict | None] = mapped_column(JSONB, nullable=True)  # type: ignore[type-arg]
    # UUID of the Trade row that was created as a result of this signal.
    trade_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("trades.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    # Relationships
    trades: Mapped[list["Trade"]] = relationship(  # type: ignore[name-defined]  # noqa: F821
        "Trade",
        back_populates="ai_signal",
        foreign_keys="[Trade.ai_signal_id]",
    )
