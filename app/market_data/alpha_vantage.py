import json
import logging
from typing import Any, cast

import redis.asyncio as aioredis

from app.config import get_settings
from app.http import get_http

logger = logging.getLogger(__name__)

_AV_BASE = "https://www.alphavantage.co/query"

# Redis TTLs (seconds)
_TTL_SEARCH: int = 3600
_TTL_QUOTE: int = 60
_TTL_HISTORY: int = 300
_TTL_INDICATOR: int = 300
_TTL_NEWS: int = 600


class RateLimitError(Exception):
    """Alpha Vantage returned a rate-limit or API-key error response."""


class AlphaVantageClient:
    """Thin wrapper around the Alpha Vantage REST API with Redis caching.

    Every public method checks Redis before hitting the external API.  A
    successful API response is always written back to Redis with the
    appropriate TTL so that repeated calls within the window are free.
    """

    def __init__(self, redis: aioredis.Redis) -> None:  # type: ignore[type-arg]
        self._settings = get_settings()
        self._redis = redis

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _get_cached(self, key: str) -> dict[str, Any] | None:
        raw = cast(str | None, await self._redis.get(key))
        if raw is None:
            return None
        result: dict[str, Any] = json.loads(raw)
        return result

    async def _set_cached(self, key: str, data: dict[str, Any], ttl: int) -> None:
        await self._redis.set(key, json.dumps(data), ex=ttl)

    async def _fetch(self, params: dict[str, str]) -> dict[str, Any]:
        merged = {**params, "apikey": self._settings.ALPHA_VANTAGE_API_KEY}
        response = await get_http().get(_AV_BASE, params=merged)
        response.raise_for_status()
        body: dict[str, Any] = response.json()
        # Alpha Vantage embeds rate-limit and auth errors in a 200 response.
        if "Note" in body or "Information" in body:
            detail: str = body.get("Note") or body.get("Information") or "rate limit"
            raise RateLimitError(detail)
        if "Error Message" in body:
            raise ValueError(str(body["Error Message"]))
        return body

    # ------------------------------------------------------------------
    # Public API methods (each reads cache → API → writes cache)
    # ------------------------------------------------------------------

    async def search(self, query: str) -> dict[str, Any]:
        key = f"market:search:{query.lower()}"
        if (hit := await self._get_cached(key)) is not None:
            return hit
        data = await self._fetch({"function": "SYMBOL_SEARCH", "keywords": query})
        await self._set_cached(key, data, _TTL_SEARCH)
        return data

    async def get_quote(self, symbol: str) -> dict[str, Any]:
        key = f"market:quote:{symbol.upper()}"
        if (hit := await self._get_cached(key)) is not None:
            return hit
        data = await self._fetch({"function": "GLOBAL_QUOTE", "symbol": symbol})
        await self._set_cached(key, data, _TTL_QUOTE)
        return data

    async def get_intraday(self, symbol: str, interval: str, outputsize: str) -> dict[str, Any]:
        key = f"market:history:{symbol.upper()}:{interval}:{outputsize}"
        if (hit := await self._get_cached(key)) is not None:
            return hit
        data = await self._fetch(
            {
                "function": "TIME_SERIES_INTRADAY",
                "symbol": symbol,
                "interval": interval,
                "outputsize": outputsize,
            }
        )
        await self._set_cached(key, data, _TTL_HISTORY)
        return data

    async def get_daily(self, symbol: str, outputsize: str) -> dict[str, Any]:
        key = f"market:history:{symbol.upper()}:daily:{outputsize}"
        if (hit := await self._get_cached(key)) is not None:
            return hit
        data = await self._fetch(
            {
                "function": "TIME_SERIES_DAILY",
                "symbol": symbol,
                "outputsize": outputsize,
            }
        )
        await self._set_cached(key, data, _TTL_HISTORY)
        return data

    async def get_weekly(self, symbol: str) -> dict[str, Any]:
        key = f"market:history:{symbol.upper()}:weekly"
        if (hit := await self._get_cached(key)) is not None:
            return hit
        data = await self._fetch({"function": "TIME_SERIES_WEEKLY", "symbol": symbol})
        await self._set_cached(key, data, _TTL_HISTORY)
        return data

    async def get_sma(self, symbol: str) -> dict[str, Any]:
        key = f"market:sma:{symbol.upper()}"
        if (hit := await self._get_cached(key)) is not None:
            return hit
        data = await self._fetch(
            {
                "function": "SMA",
                "symbol": symbol,
                "interval": "daily",
                "time_period": "20",
                "series_type": "close",
            }
        )
        await self._set_cached(key, data, _TTL_INDICATOR)
        return data

    async def get_ema(self, symbol: str) -> dict[str, Any]:
        key = f"market:ema:{symbol.upper()}"
        if (hit := await self._get_cached(key)) is not None:
            return hit
        data = await self._fetch(
            {
                "function": "EMA",
                "symbol": symbol,
                "interval": "daily",
                "time_period": "20",
                "series_type": "close",
            }
        )
        await self._set_cached(key, data, _TTL_INDICATOR)
        return data

    async def get_rsi(self, symbol: str) -> dict[str, Any]:
        key = f"market:rsi:{symbol.upper()}"
        if (hit := await self._get_cached(key)) is not None:
            return hit
        data = await self._fetch(
            {
                "function": "RSI",
                "symbol": symbol,
                "interval": "daily",
                "time_period": "14",
                "series_type": "close",
            }
        )
        await self._set_cached(key, data, _TTL_INDICATOR)
        return data

    async def get_macd(self, symbol: str) -> dict[str, Any]:
        key = f"market:macd:{symbol.upper()}"
        if (hit := await self._get_cached(key)) is not None:
            return hit
        data = await self._fetch(
            {
                "function": "MACD",
                "symbol": symbol,
                "interval": "daily",
                "series_type": "close",
            }
        )
        await self._set_cached(key, data, _TTL_INDICATOR)
        return data

    async def get_bbands(self, symbol: str) -> dict[str, Any]:
        key = f"market:bbands:{symbol.upper()}"
        if (hit := await self._get_cached(key)) is not None:
            return hit
        data = await self._fetch(
            {
                "function": "BBANDS",
                "symbol": symbol,
                "interval": "daily",
                "time_period": "20",
                "series_type": "close",
            }
        )
        await self._set_cached(key, data, _TTL_INDICATOR)
        return data

    async def get_news(self, symbol: str) -> dict[str, Any]:
        key = f"market:news:av:{symbol.upper()}"
        if (hit := await self._get_cached(key)) is not None:
            return hit
        data = await self._fetch(
            {"function": "NEWS_SENTIMENT", "tickers": symbol, "limit": "20"}
        )
        await self._set_cached(key, data, _TTL_NEWS)
        return data
