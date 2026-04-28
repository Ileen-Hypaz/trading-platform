import redis.asyncio as aioredis
from fastapi import HTTPException, status

from app.config import get_settings

redis_client: aioredis.Redis | None = None


async def connect_redis() -> None:
    global redis_client
    settings = get_settings()
    redis_client = aioredis.from_url(
        settings.REDIS_URL,
        encoding="utf-8",
        decode_responses=True,
    )


async def disconnect_redis() -> None:
    global redis_client
    if redis_client is not None:
        await redis_client.aclose()
        redis_client = None


def get_redis() -> aioredis.Redis:
    if redis_client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Redis connection is not available.",
        )
    return redis_client
