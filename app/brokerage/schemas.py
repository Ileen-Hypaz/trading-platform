import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from app.db.models.enums import TradeSide


class OrderRequest(BaseModel):
    symbol: str = Field(..., min_length=1, max_length=10)
    qty: Decimal = Field(..., gt=0, description="Quantity of shares (must be positive)")
    side: TradeSide
    order_type: str = Field(default="market", pattern="^market$")


class OrderResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    symbol: str
    side: str
    qty: Decimal
    price: Decimal
    total_amount: Decimal
    status: str
    source: str
    executed_at: datetime | None
    created_at: datetime


class PositionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    symbol: str
    qty: Decimal
    avg_cost: Decimal
    current_price: Decimal
    market_value: Decimal
    unrealized_pnl: Decimal
    unrealized_pnl_pct: Decimal


class PortfolioPositionsResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    portfolio_id: uuid.UUID
    name: str
    cash_balance: Decimal
    total_market_value: Decimal
    total_portfolio_value: Decimal
    total_unrealized_pnl: Decimal
    positions: list[PositionOut]


class BalanceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    portfolio_id: uuid.UUID
    name: str
    cash_balance: Decimal
    initial_balance: Decimal


class TradeOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    symbol: str
    side: str
    qty: Decimal
    price: Decimal
    total_amount: Decimal
    status: str
    source: str
    executed_at: datetime | None
    created_at: datetime


class TradeHistoryResponse(BaseModel):
    trades: list[TradeOut]
    total: int
    page: int
    page_size: int
