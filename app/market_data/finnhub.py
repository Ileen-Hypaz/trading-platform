import json
import logging
from datetime import date, timedelta
from typing import Any, cast

import redis.asyncio as aioredis

from app.config import get_settings
from app.http import get_http

logger = logging.getLogger(__name__)

_FINNHUB_BASE = "https://finnhub.io/api/v1"
_TTL_NEWS: int = 600
_NEWS_LOOKBACK_DAYS: int = 7


class FinnhubClient:
    """Finnhub REST API client used as a news/sentiment fallback.

    Company-news results are cached in Redis for ``_TTL_NEWS`` seconds to
    avoid burning free-tier quota on repeated requests.
    """

    def __init__(self, redis: aioredis.Redis) -> None:  # type: ignore[type-arg]
        self._settings = get_settings()
        self._redis = redis

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _get_cached(self, key: str) -> list[dict[str, Any]] | None:
        raw = cast(str | None, await self._redis.get(key))
        if raw is None:
            return None
        result: list[dict[str, Any]] = json.loads(raw)
        return result

    async def _set_cached(self, key: str, data: list[dict[str, Any]], ttl: int) -> None:
        await self._redis.set(key, json.dumps(data), ex=ttl)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def get_news(self, symbol: str) -> list[dict[str, Any]]:
        """Return recent company-news items for *symbol* from Finnhub.

        Results are cached for :data:`_TTL_NEWS` seconds.  Fetches the last
        :data:`_NEWS_LOOKBACK_DAYS` days worth of articles.
        """
        key = f"market:news:fh:{symbol.upper()}"
        if (hit := await self._get_cached(key)) is not None:
            return hit

        today = date.today()
        from_date = (today - timedelta(days=_NEWS_LOOKBACK_DAYS)).isoformat()
        to_date = today.isoformat()

        response = await get_http().get(
            f"{_FINNHUB_BASE}/company-news",
            params={
                "symbol": symbol.upper(),
                "from": from_date,
                "to": to_date,
                "token": self._settings.FINNHUB_API_KEY,
            },
        )
        response.raise_for_status()
        data: list[dict[str, Any]] = response.json()
        await self._set_cached(key, data, _TTL_NEWS)
        return data
