from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Claude structured-output schema (grammar-constrained response contract)
# ---------------------------------------------------------------------------


class SignalSchema(BaseModel):
    """Pydantic schema passed to client.messages.parse() as response_format.

    Claude is constrained to emit exactly this structure; no post-hoc parsing
    or JSON extraction is required.  Fields map 1-to-1 to the AISignal ORM row.
    """

    signal: Literal["BUY", "SELL", "HOLD"] = Field(
        description="The recommended trading action for the symbol."
    )
    confidence: float = Field(
        ge=0.0,
        le=1.0,
        description=(
            "Analytical conviction from 0.0 (no conviction) to 1.0 (absolute conviction). "
            "Reflects agreement across all technical indicators and sentiment data."
        ),
    )
    rationale: str = Field(
        description=(
            "2–5 sentence explanation citing specific indicator values and sentiment data "
            "that drove the signal decision."
        )
    )


# ---------------------------------------------------------------------------
# REST API schemas (request / response)
# ---------------------------------------------------------------------------


class SignalOut(BaseModel):
    """Persisted AI signal serialised for REST API consumers."""

    id: uuid.UUID
    symbol: str
    action: str  # BUY | SELL | HOLD — returned as plain string for JSON friendliness
    confidence: float
    rationale: str
    price_at_signal: float
    model_id: str
    generated_at: datetime

    model_config = {"from_attributes": True}


class GenerateSignalRequest(BaseModel):
    """Body for POST /api/v1/signals/generate."""

    symbols: list[str] = Field(
        min_length=1,
        description="One or more ticker symbols to generate trading signals for.",
    )


class GenerateSignalResponse(BaseModel):
    """Batch signal-generation response.

    ``errors`` maps symbol → error message for any symbols that failed.
    ``signals`` contains successfully generated entries.
    """

    signals: list[SignalOut]
    errors: dict[str, str] = Field(default_factory=dict)


class LatestSignalsResponse(BaseModel):
    """Aggregated latest-signal view for the frontend Suggestions panel."""

    signals: list[SignalOut]
    total: int
