"""Pydantic schemas for the auto-trading API layer.

These are the request/response contracts for the three auto-trading endpoints:
  POST /api/v1/auto-trading/run    – Cloud Scheduler trigger
  GET  /api/v1/auto-trading/status – current state (enabled, paused)
  PATCH /api/v1/auto-trading/toggle – enable / disable toggle
"""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, Field


class AutoTradeActivityEntry(BaseModel):
    """One decision record from a single auto-trading scheduler invocation."""

    symbol: str
    action: str = Field(description="BUY | SELL | HOLD")
    outcome: str = Field(description="executed | skipped | blocked")
    qty: float | None = None
    price: float | None = None
    reason: str | None = None
    signal_id: uuid.UUID | None = None
    created_at: datetime


class AutoTradingRunResult(BaseModel):
    """Structured JSON summary returned by POST /auto-trading/run."""

    run_id: uuid.UUID
    status: str = Field(
        description=(
            "completed | skipped_paused | skipped_disabled | skipped_already_running"
        )
    )
    symbols_processed: int = 0
    trades_executed: int = 0
    trades_blocked: int = 0
    trades_skipped: int = 0
    daily_loss_paused: bool = False
    activity: list[AutoTradeActivityEntry] = Field(default_factory=list)


class AutoTradingStatusResponse(BaseModel):
    """Current operational state of the auto-trading subsystem."""

    enabled: bool
    paused: bool
    pause_expires_in_seconds: int | None = Field(
        default=None,
        description="Seconds until the daily-loss pause flag expires (None when not paused).",
    )


class AutoTradingToggleRequest(BaseModel):
    """Body for PATCH /auto-trading/toggle."""

    enabled: bool


class AutoTradingToggleResponse(BaseModel):
    """Confirmation that the toggle was persisted."""

    enabled: bool
    updated_at: datetime
