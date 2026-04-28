from fastapi import APIRouter

from app.api.routes.market_data import market_router

api_router = APIRouter()
api_router.include_router(market_router)
