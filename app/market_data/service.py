import asyncio
import logging
from collections.abc import Awaitable
from datetime import datetime
from typing import Any

import redis.asyncio as aioredis

from app.market_data.alpha_vantage import AlphaVantageClient
from app.market_data.finnhub import FinnhubClient
from app.market_data.schemas import (
    BollingerBandValue,
    IndicatorValue,
    MACDValue,
    NewsItem,
    NewsResponse,
    OHLCVBar,
    OHLCVResponse,
    Quote,
    SearchResponse,
    SearchResult,
    TechnicalIndicators,
)

logger = logging.getLogger(__name__)

_INTRADAY_INTERVALS = frozenset({"1min", "5min", "15min", "30min", "60min"})
_MAX_INDICATOR_POINTS = 30


async def _safe_fetch(label: str, coro: Awaitable[dict[str, Any]]) -> dict[str, Any]:
    """Await *coro*, returning an empty dict and logging a warning on any failure."""
    try:
        return await coro
    except Exception as exc:
        logger.warning("Market data fetch failed [%s]: %s", label, exc)
        return {}


def _parse_av_timestamp(ts: str) -> int:
    """Convert an Alpha Vantage news timestamp (YYYYMMDDTHHmmss) to a Unix int."""
    if len(ts) < 15:
        return 0
    try:
        return int(datetime.strptime(ts[:15], "%Y%m%dT%H%M%S").timestamp())
    except ValueError:
        return 0


class MarketDataService:
    """Orchestrates Alpha Vantage (primary) and Finnhub (news fallback).

    Instantiate per-request via FastAPI dependency injection; each client
    internally handles Redis caching so repeated calls within the TTL window
    never reach the external APIs.
    """

    def __init__(self, redis: aioredis.Redis) -> None:  # type: ignore[type-arg]
        self._av = AlphaVantageClient(redis)
        self._fh = FinnhubClient(redis)

    # ------------------------------------------------------------------
    # Symbol search
    # ------------------------------------------------------------------

    async def search(self, query: str) -> SearchResponse:
        raw = await self._av.search(query)
        matches: list[dict[str, Any]] = raw.get("bestMatches", [])
        results = [
            SearchResult(
                symbol=m.get("1. symbol", ""),
                name=m.get("2. name", ""),
                type=m.get("3. type", ""),
                region=m.get("4. region", ""),
                currency=m.get("8. currency", ""),
            )
            for m in matches
        ]
        return SearchResponse(results=results)

    # ------------------------------------------------------------------
    # Real-time quote
    # ------------------------------------------------------------------

    async def get_quote(self, symbol: str) -> Quote:
        raw = await self._av.get_quote(symbol)
        gq: dict[str, Any] = raw.get("Global Quote", {})
        raw_pct: str = gq.get("10. change percent", "0%")
        change_pct = float(raw_pct.rstrip("%")) if raw_pct else 0.0
        return Quote(
            symbol=gq.get("01. symbol", symbol.upper()),
            price=float(gq.get("05. price", 0)),
            open=float(gq.get("02. open", 0)),
            high=float(gq.get("03. high", 0)),
            low=float(gq.get("04. low", 0)),
            previous_close=float(gq.get("08. previous close", 0)),
            change=float(gq.get("09. change", 0)),
            change_percent=change_pct,
            volume=int(gq.get("06. volume", 0)),
            latest_trading_day=gq.get("07. latest trading day", ""),
        )

    # ------------------------------------------------------------------
    # OHLCV history
    # ------------------------------------------------------------------

    async def get_history(
        self, symbol: str, interval: str, outputsize: str
    ) -> OHLCVResponse:
        if interval in _INTRADAY_INTERVALS:
            raw = await self._av.get_intraday(symbol, interval, outputsize)
            ts_key = f"Time Series ({interval})"
        elif interval == "weekly":
            raw = await self._av.get_weekly(symbol)
            ts_key = "Weekly Time Series"
        else:
            # Default: daily
            raw = await self._av.get_daily(symbol, outputsize)
            ts_key = "Time Series (Daily)"

        series: dict[str, Any] = raw.get(ts_key, {})
        bars = [
            OHLCVBar(
                timestamp=ts,
                open=float(v.get("1. open", 0)),
                high=float(v.get("2. high", 0)),
                low=float(v.get("3. low", 0)),
                close=float(v.get("4. close", 0)),
                volume=int(v.get("5. volume", 0)),
            )
            for ts, v in series.items()
        ]
        # Sort ascending so the oldest bar is leftmost in charts.
        bars.sort(key=lambda b: b.timestamp)
        return OHLCVResponse(symbol=symbol.upper(), interval=interval, bars=bars)

    # ------------------------------------------------------------------
    # Technical indicators
    # ------------------------------------------------------------------

    async def get_indicators(self, symbol: str) -> TechnicalIndicators:
        # Fetch all five indicator series concurrently; individual failures
        # return an empty dict rather than aborting the whole response.
        sma_raw, ema_raw, rsi_raw, macd_raw, bb_raw = await asyncio.gather(
            _safe_fetch("sma", self._av.get_sma(symbol)),
            _safe_fetch("ema", self._av.get_ema(symbol)),
            _safe_fetch("rsi", self._av.get_rsi(symbol)),
            _safe_fetch("macd", self._av.get_macd(symbol)),
            _safe_fetch("bbands", self._av.get_bbands(symbol)),
        )

        def _simple(raw: dict[str, Any], ts_key: str, val_key: str) -> list[IndicatorValue]:
            series: dict[str, Any] = raw.get(ts_key, {})
            items = [
                IndicatorValue(timestamp=ts, value=float(v.get(val_key, 0)))
                for ts, v in series.items()
            ]
            items.sort(key=lambda x: x.timestamp)
            return items[-_MAX_INDICATOR_POINTS:]

        def _macd(raw: dict[str, Any]) -> list[MACDValue]:
            series: dict[str, Any] = raw.get("Technical Analysis: MACD", {})
            items = [
                MACDValue(
                    timestamp=ts,
                    macd=float(v.get("MACD", 0)),
                    signal=float(v.get("MACD_Signal", 0)),
                    histogram=float(v.get("MACD_Hist", 0)),
                )
                for ts, v in series.items()
            ]
            items.sort(key=lambda x: x.timestamp)
            return items[-_MAX_INDICATOR_POINTS:]

        def _bbands(raw: dict[str, Any]) -> list[BollingerBandValue]:
            series: dict[str, Any] = raw.get("Technical Analysis: BBANDS", {})
            items = [
                BollingerBandValue(
                    timestamp=ts,
                    upper=float(v.get("Real Upper Band", 0)),
                    middle=float(v.get("Real Middle Band", 0)),
                    lower=float(v.get("Real Lower Band", 0)),
                )
                for ts, v in series.items()
            ]
            items.sort(key=lambda x: x.timestamp)
            return items[-_MAX_INDICATOR_POINTS:]

        return TechnicalIndicators(
            symbol=symbol.upper(),
            sma_20=_simple(sma_raw, "Technical Analysis: SMA", "SMA"),
            ema_20=_simple(ema_raw, "Technical Analysis: EMA", "EMA"),
            rsi_14=_simple(rsi_raw, "Technical Analysis: RSI", "RSI"),
            macd=_macd(macd_raw),
            bbands=_bbands(bb_raw),
        )

    # ------------------------------------------------------------------
    # News (Alpha Vantage → Finnhub fallback)
    # ------------------------------------------------------------------

    async def get_news(self, symbol: str) -> NewsResponse:
        # Attempt Alpha Vantage NEWS_SENTIMENT first.
        try:
            raw = await self._av.get_news(symbol)
            feeds: list[dict[str, Any]] = raw.get("feed", [])
            items = [
                NewsItem(
                    headline=item.get("title", ""),
                    summary=item.get("summary", ""),
                    source=item.get("source", ""),
                    url=item.get("url", ""),
                    published_at=_parse_av_timestamp(item.get("time_published", "")),
                )
                for item in feeds[:20]
            ]
            return NewsResponse(symbol=symbol.upper(), items=items)
        except Exception as exc:
            logger.warning(
                "Alpha Vantage news unavailable for %s (%s); falling back to Finnhub",
                symbol,
                exc,
            )

        # Finnhub fallback.
        try:
            fh_items = await self._fh.get_news(symbol)
            items = [
                NewsItem(
                    headline=item.get("headline", ""),
                    summary=item.get("summary", ""),
                    source=item.get("source", ""),
                    url=item.get("url", ""),
                    published_at=int(item.get("datetime", 0)),
                )
                for item in fh_items[:20]
            ]
            return NewsResponse(symbol=symbol.upper(), items=items)
        except Exception as exc:
            logger.error("Finnhub news also failed for %s: %s", symbol, exc)
            return NewsResponse(symbol=symbol.upper(), items=[])
