import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.db.models.enums import TradeSide


class PositionSnapshot(BaseModel):
    """Snapshot of a single open position used during guardrail evaluation."""

    symbol: str
    qty: float
    avg_cost: float
    current_price: float
    market_value: float  # qty * current_price


class TradeProposal(BaseModel):
    """Proposed trade submitted to the guardrail engine for pre-trade validation."""

    symbol: str = Field(..., min_length=1, max_length=10)
    qty: float = Field(..., gt=0)
    side: TradeSide
    price: float = Field(..., gt=0, description="Expected fill price")


class PortfolioState(BaseModel):
    """Current portfolio state snapshot required for guardrail evaluation.

    start_of_day_value should reflect total portfolio value at the beginning
    of the current trading day (cash + market value of all positions).  When
    this is not yet tracked by the caller, pass the same value as
    total_portfolio_value — the daily_loss_cap rule will then not block trades
    since there is no measured loss yet.
    """

    portfolio_id: uuid.UUID
    cash_balance: float
    total_portfolio_value: float = Field(
        ..., gt=0, description="Cash + market value of all positions"
    )
    start_of_day_value: float = Field(
        ..., gt=0, description="Portfolio value at start of today's trading session"
    )
    open_positions: list[PositionSnapshot] = Field(default_factory=list)


class RuleViolation(BaseModel):
    """A single violated guardrail rule with a human-readable reason."""

    rule_name: str
    reason: str
    threshold: float
    actual_value: float


class EvaluationResult(BaseModel):
    """Structured result returned by GuardrailEngine.evaluate().

    approved is True only when no enabled rule is violated.  violations
    is empty when approved is True and contains one entry per triggered rule
    when approved is False.
    """

    approved: bool
    violations: list[RuleViolation] = Field(default_factory=list)


class StopLossTakeProfitTrigger(BaseModel):
    """A position that has breached a stop-loss or take-profit threshold."""

    symbol: str
    qty: float
    avg_cost: float
    current_price: float
    trigger_type: Literal["stop_loss", "take_profit"]
    pnl_pct: float = Field(description="Signed P&L percentage (negative = loss, positive = gain)")


class RuleConfigOut(BaseModel):
    """Response schema for a single guardrail rule configuration row."""

    rule_name: str
    value: float
    enabled: bool
    description: str | None
    updated_at: datetime

    model_config = {"from_attributes": True}


class RuleConfigUpdate(BaseModel):
    """Request body for updating a guardrail rule.  At least one field must be provided."""

    value: float | None = Field(
        default=None, gt=0, description="New threshold value (must be positive)"
    )
    enabled: bool | None = Field(default=None, description="Enable or disable this rule")
