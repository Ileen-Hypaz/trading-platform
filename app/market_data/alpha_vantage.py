"""Alpha Vantage REST API client with Redis caching, retry, and stale fallback.

Every public method follows a cache-first pattern:
  1. Check Redis for a fresh entry (normal TTL).
  2. On a miss, call the Alpha Vantage API with exponential-backoff retry for
     transient HTTP/network errors.
  3. On success, write the response to Redis under two keys:
       - Normal key    (short TTL — e.g., 60 s for quotes)
       - Stale-backup key (24 h TTL — used as a fallback during outages)
  4. On total API failure, check the stale-backup key and return the cached
     data with ``_stale: True`` injected so the service layer can propagate
     the staleness indicator to API responses.

Alpha Vantage-specific error responses (``Note``, ``Information``, or
``Error Message`` fields in a 200-OK body) raise custom exceptions and are
NOT retried — the retry budget is reserved for transient HTTP/network errors
where waiting helps.
"""

from __future__ import annotations

import json
import logging
from typing import Any, cast

import redis.asyncio as aioredis

from app.config import get_settings
from app.http import get_http
from app.utils.retry import retry_async

logger = logging.getLogger(__name__)

_AV_BASE = "https://www.alphavantage.co/query"

# ---------------------------------------------------------------------------
# Redis TTLs (seconds) — fresh data window
# ---------------------------------------------------------------------------

_TTL_SEARCH: int = 3600
_TTL_QUOTE: int = 60
_TTL_HISTORY: int = 300
_TTL_INDICATOR: int = 300
_TTL_NEWS: int = 600

# Stale-backup TTL (seconds) — how long to retain the last good response as a
# resilience fallback when the upstream API is unreachable.
_STALE_TTL: int = 86400  # 24 hours


class RateLimitError(Exception):
    """Alpha Vantage returned a rate-limit or API-key error response.

    These errors are embedded in a 200-OK body and are therefore not transient
    HTTP errors; the retry budget is not consumed.
    """


class AlphaVantageClient:
    """Thin wrapper around the Alpha Vantage REST API with Redis caching.

    Every public method checks Redis before hitting the external API.  A
    successful API response is written to both a normal-TTL key and a 24-hour
    stale-backup key so that an outage does not cause a complete data blackout.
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
        """Call Alpha Vantage with transient-error retry.

        ``RateLimitError`` and ``ValueError`` (bad symbol) are NOT retried —
        they surface immediately so the caller can fall back to stale cache or
        return an appropriate error to the client.
        """
        merged = {**params, "apikey": self._settings.ALPHA_VANTAGE_API_KEY}

        async def _once() -> dict[str, Any]:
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

        return await retry_async(
            _once,
            max_attempts=self._settings.RETRY_MAX_ATTEMPTS,
            base_delay=self._settings.RETRY_BASE_DELAY_S,
            max_delay=self._settings.RETRY_MAX_DELAY_S,
            label=f"alpha_vantage.{params.get('function', 'unknown')}",
        )

    async def _fetch_cached(
        self,
        key: str,
        params: dict[str, str],
        ttl: int,
    ) -> dict[str, Any]:
        """Cache-first fetch with automatic stale-data fallback.

        Flow:
          1. Return fresh Redis entry immediately if present.
          2. Call the Alpha Vantage API (with retry on transient errors).
          3. On success: write fresh key (normal TTL) + stale key (24 h).
          4. On total failure: return stale-backup data with ``_stale: True``
             injected, or re-raise if no stale data exists.

        The ``_stale`` sentinel is a private dict key that the service layer
        must check and propagate to API response schemas via their
        ``is_stale`` field.
        """
        if (hit := await self._get_cached(key)) is not None:
            return hit

        # Cache miss — record before the external API call so that operators can
        # correlate cache miss rate with API quota consumption in Cloud Run logs.
        logger.info(
            "Cache miss | source=alpha_vantage cache_key=%s function=%s symbol=%s",
            key,
            params.get("function", "unknown"),
            params.get("symbol") or params.get("keywords") or "?",
        )

        stale_key = f"{key}:stale"

        try:
            data = await self._fetch(params)
        except Exception as exc:
            # Check the stale-backup key before propagating the error.
            stale_raw = cast(str | None, await self._redis.get(stale_key))
            if stale_raw is not None:
                logger.warning(
                    "Alpha Vantage unavailable | cache_key=%s error=%s — "
                    "serving stale data",
                    key,
                    type(exc).__name__,
                )
                stale_data: dict[str, Any] = json.loads(stale_raw)
                return {**stale_data, "_stale": True}
            raise

        await self._set_cached(key, data, ttl)
        await self._redis.set(stale_key, json.dumps(data), ex=_STALE_TTL)
        return data

    # ------------------------------------------------------------------
    # Public API methods
    # ------------------------------------------------------------------

    async def search(self, query: str) -> dict[str, Any]:
        return await self._fetch_cached(
            f"market:search:{query.lower()}",
            {"function": "SYMBOL_SEARCH", "keywords": query},
            _TTL_SEARCH,
        )

    async def get_quote(self, symbol: str) -> dict[str, Any]:
        return await self._fetch_cached(
            f"market:quote:{symbol.upper()}",
            {"function": "GLOBAL_QUOTE", "symbol": symbol},
            _TTL_QUOTE,
        )

    async def get_intraday(self, symbol: str, interval: str, outputsize: str) -> dict[str, Any]:
        return await self._fetch_cached(
            f"market:history:{symbol.upper()}:{interval}:{outputsize}",
            {
                "function": "TIME_SERIES_INTRADAY",
                "symbol": symbol,
                "interval": interval,
                "outputsize": outputsize,
            },
            _TTL_HISTORY,
        )

    async def get_daily(self, symbol: str, outputsize: str) -> dict[str, Any]:
        return await self._fetch_cached(
            f"market:history:{symbol.upper()}:daily:{outputsize}",
            {
                "function": "TIME_SERIES_DAILY",
                "symbol": symbol,
                "outputsize": outputsize,
            },
            _TTL_HISTORY,
        )

    async def get_weekly(self, symbol: str) -> dict[str, Any]:
        return await self._fetch_cached(
            f"market:history:{symbol.upper()}:weekly",
            {"function": "TIME_SERIES_WEEKLY", "symbol": symbol},
            _TTL_HISTORY,
        )

    async def get_sma(self, symbol: str) -> dict[str, Any]:
        return await self._fetch_cached(
            f"market:sma:{symbol.upper()}",
            {
                "function": "SMA",
                "symbol": symbol,
                "interval": "daily",
                "time_period": "20",
                "series_type": "close",
            },
            _TTL_INDICATOR,
        )

    async def get_ema(self, symbol: str) -> dict[str, Any]:
        return await self._fetch_cached(
            f"market:ema:{symbol.upper()}",
            {
                "function": "EMA",
                "symbol": symbol,
                "interval": "daily",
                "time_period": "20",
                "series_type": "close",
            },
            _TTL_INDICATOR,
        )

    async def get_rsi(self, symbol: str) -> dict[str, Any]:
        return await self._fetch_cached(
            f"market:rsi:{symbol.upper()}",
            {
                "function": "RSI",
                "symbol": symbol,
                "interval": "daily",
                "time_period": "14",
                "series_type": "close",
            },
            _TTL_INDICATOR,
        )

    async def get_macd(self, symbol: str) -> dict[str, Any]:
        return await self._fetch_cached(
            f"market:macd:{symbol.upper()}",
            {
                "function": "MACD",
                "symbol": symbol,
                "interval": "daily",
                "series_type": "close",
            },
            _TTL_INDICATOR,
        )

    async def get_bbands(self, symbol: str) -> dict[str, Any]:
        return await self._fetch_cached(
            f"market:bbands:{symbol.upper()}",
            {
                "function": "BBANDS",
                "symbol": symbol,
                "interval": "daily",
                "time_period": "20",
                "series_type": "close",
            },
            _TTL_INDICATOR,
        )

    async def get_news(self, symbol: str) -> dict[str, Any]:
        return await self._fetch_cached(
            f"market:news:av:{symbol.upper()}",
            {"function": "NEWS_SENTIMENT", "tickers": symbol, "limit": "20"},
            _TTL_NEWS,
        )
