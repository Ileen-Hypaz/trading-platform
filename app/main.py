from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.router import api_router
from app.api.routes.health import health_router
from app.cache.client import connect_redis, disconnect_redis
from app.config import get_settings
from app.http import close_http, init_http


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    await connect_redis()
    await init_http()
    yield
    await close_http()
    await disconnect_redis()


def create_app() -> FastAPI:
    settings = get_settings()

    app = FastAPI(
        title="Trading Platform API",
        version="1.0.0",
        lifespan=lifespan,
    )

    cors_origins = [origin.strip() for origin in settings.CORS_ORIGINS.split(",")]

    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(health_router)
    app.include_router(api_router, prefix="/api/v1")

    return app


app = create_app()
