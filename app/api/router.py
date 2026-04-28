from fastapi import APIRouter

from app.api.routes.auto_trading import auto_trading_router
from app.api.routes.brokerage import brokerage_router
from app.api.routes.guardrails import guardrails_router
from app.api.routes.market_data import market_router
from app.api.routes.signals import signals_router
from app.api.routes.watchlist import watchlist_router

api_router = APIRouter()
api_router.include_router(market_router)
api_router.include_router(brokerage_router)
api_router.include_router(watchlist_router)
api_router.include_router(signals_router)
api_router.include_router(guardrails_router)
api_router.include_router(auto_trading_router)
