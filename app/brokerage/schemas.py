import uuid
from datetime import datetime

from pydantic import BaseModel, Field

from app.db.models.enums import TradeSide


class OrderRequest(BaseModel):
    symbol: str = Field(..., min_length=1, max_length=10)
    qty: float = Field(..., gt=0, description="Quantity of shares (must be positive)")
    side: TradeSide
    order_type: str = Field(default="market", pattern="^market$")


class OrderResponse(BaseModel):
    id: uuid.UUID
    symbol: str
    side: str
    qty: float
    price: float
    total_amount: float
    status: str
    source: str
    executed_at: datetime | None
    created_at: datetime


class PositionOut(BaseModel):
    id: uuid.UUID
    symbol: str
    qty: float
    avg_cost: float
    current_price: float
    market_value: float
    unrealized_pnl: float
    unrealized_pnl_pct: float


class PortfolioPositionsResponse(BaseModel):
    portfolio_id: uuid.UUID
    name: str
    cash_balance: float
    total_market_value: float
    total_portfolio_value: float
    total_unrealized_pnl: float
    positions: list[PositionOut]


class BalanceResponse(BaseModel):
    portfolio_id: uuid.UUID
    name: str
    cash_balance: float
    initial_balance: float


class TradeOut(BaseModel):
    id: uuid.UUID
    symbol: str
    side: str
    qty: float
    price: float
    total_amount: float
    status: str
    source: str
    executed_at: datetime | None
    created_at: datetime


class TradeHistoryResponse(BaseModel):
    trades: list[TradeOut]
    total: int
    page: int
    page_size: int
