"""Finnhub REST API client — news/sentiment fallback with retry and stale cache.

Company-news results are cached in Redis for ``_TTL_NEWS`` seconds to avoid
consuming free-tier quota on repeated requests.  A separate 24-hour stale-
backup key is written on every successful fetch so that a Finnhub outage
returns the last known news rather than an error.

Returns ``(data, is_stale)`` from :meth:`FinnhubClient.get_news` so the
service layer can propagate the staleness indicator to API response schemas.
"""

from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from typing import Any, cast

import redis.asyncio as aioredis

from app.config import get_settings
from app.http import get_http
from app.utils.retry import retry_async

logger = logging.getLogger(__name__)

_FINNHUB_BASE = "https://finnhub.io/api/v1"
_TTL_NEWS: int = 600
_NEWS_LOOKBACK_DAYS: int = 7

# Stale-backup TTL — how long to retain the last good response as a resilience
# fallback when Finnhub is unreachable.
_STALE_TTL: int = 86400  # 24 hours


class FinnhubClient:
    """Finnhub REST API client used as a news/sentiment fallback.

    Results are cached in Redis for ``_TTL_NEWS`` seconds.  A 24-hour stale-
    backup key is also maintained so that API outages are handled gracefully.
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

    async def _set_cached(
        self, key: str, data: list[dict[str, Any]], ttl: int
    ) -> None:
        await self._redis.set(key, json.dumps(data), ex=ttl)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def get_news(
        self, symbol: str
    ) -> tuple[list[dict[str, Any]], bool]:
        """Return recent company-news items for *symbol* from Finnhub.

        Returns a ``(items, is_stale)`` tuple where *is_stale* is ``True``
        when the data was served from the stale-backup cache rather than a
        live Finnhub response.

        Results are cached for :data:`_TTL_NEWS` seconds.  Fetches the last
        :data:`_NEWS_LOOKBACK_DAYS` days worth of articles.
        """
        key = f"market:news:fh:{symbol.upper()}"
        stale_key = f"{key}:stale"

        if (hit := await self._get_cached(key)) is not None:
            return hit, False

        logger.info(
            "Cache miss | source=finnhub cache_key=%s symbol=%s",
            key,
            symbol.upper(),
        )

        today = date.today()
        from_date = (today - timedelta(days=_NEWS_LOOKBACK_DAYS)).isoformat()
        to_date = today.isoformat()

        async def _once() -> list[dict[str, Any]]:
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
            result: list[dict[str, Any]] = response.json()
            return result

        try:
            data = await retry_async(
                _once,
                max_attempts=self._settings.RETRY_MAX_ATTEMPTS,
                base_delay=self._settings.RETRY_BASE_DELAY_S,
                max_delay=self._settings.RETRY_MAX_DELAY_S,
                label=f"finnhub.news.{symbol.upper()}",
            )
        except Exception as exc:
            # Attempt stale-backup fallback before propagating the error.
            stale_raw = cast(str | None, await self._redis.get(stale_key))
            if stale_raw is not None:
                logger.warning(
                    "Finnhub unavailable | symbol=%s error=%s — "
                    "serving stale news data",
                    symbol.upper(),
                    type(exc).__name__,
                )
                stale_data: list[dict[str, Any]] = json.loads(stale_raw)
                return stale_data, True
            raise

        await self._set_cached(key, data, _TTL_NEWS)
        await self._redis.set(stale_key, json.dumps(data), ex=_STALE_TTL)
        return data, False
