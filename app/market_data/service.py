import asyncio
import logging
from collections import Counter
from collections.abc import Awaitable
from datetime import datetime
from decimal import Decimal
from typing import Any

import redis.asyncio as aioredis
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.market_snapshot import MarketSnapshot
from app.market_data.alpha_vantage import AlphaVantageClient
from app.market_data.finnhub import FinnhubClient
from app.market_data.schemas import (
    BollingerBandValue,
    IndicatorValue,
    LatestIndicatorSnapshot,
    MACDValue,
    MarketSnapshotOut,
    NewsItem,
    NewsResponse,
    OHLCVBar,
    OHLCVResponse,
    Quote,
    SearchResponse,
    SearchResult,
    SentimentSummary,
    TechnicalIndicators,
)

logger = logging.getLogger(__name__)

_INTRADAY_INTERVALS = frozenset({"1min", "5min", "15min", "30min", "60min"})
_MAX_INDICATOR_POINTS = 30

# Private sentinel key injected by Alpha Vantage / Finnhub clients when
# returning data from the stale-backup cache.  Service methods must check for
# this key and propagate it to the ``is_stale`` field of response schemas.
_STALE_FLAG = "_stale"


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


def _decimal_or_none(value: float | None) -> Decimal | None:
    """Convert a Python float to Decimal for database persistence, preserving None."""
    if value is None:
        return None
    return Decimal(str(value))


class MarketDataService:
    """Orchestrates Alpha Vantage (primary) and Finnhub (news fallback).

    Instantiate per-request via FastAPI dependency injection; each client
    internally handles Redis caching so repeated calls within the TTL window
    never reach the external APIs.

    Staleness propagation
    ---------------------
    When a client returns data from its stale-backup cache (due to an upstream
    outage), it injects ``_stale: True`` into the returned dict (Alpha Vantage)
    or returns a ``(data, is_stale)`` tuple (Finnhub).  Each service method
    checks for this flag and sets ``is_stale=True`` on the outgoing Pydantic
    model so callers and API consumers can surface the degraded state.
    """

    def __init__(self, redis: aioredis.Redis) -> None:  # type: ignore[type-arg]
        self._av = AlphaVantageClient(redis)
        self._fh = FinnhubClient(redis)

    # ------------------------------------------------------------------
    # Symbol search
    # ------------------------------------------------------------------

    async def search(self, query: str) -> SearchResponse:
        raw = await self._av.search(query)
        is_stale = bool(raw.get(_STALE_FLAG, False))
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
        return SearchResponse(results=results, is_stale=is_stale)

    # ------------------------------------------------------------------
    # Real-time quote
    # ------------------------------------------------------------------

    async def get_quote(self, symbol: str) -> Quote:
        raw = await self._av.get_quote(symbol)
        is_stale = bool(raw.get(_STALE_FLAG, False))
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
            is_stale=is_stale,
        )

    # ------------------------------------------------------------------
    # OHLCV history
    # ------------------------------------------------------------------

    async def get_history(
        self, symbol: str, interval: str, outputsize: str
    ) -> OHLCVResponse:
        actual_interval = interval
        if interval in _INTRADAY_INTERVALS:
            try:
                raw = await self._av.get_intraday(symbol, interval, outputsize)
                ts_key = f"Time Series ({interval})"
            except Exception as exc:
                # TIME_SERIES_INTRADAY is a premium Alpha Vantage endpoint; on a
                # free API key it returns a rate-limit / premium error.  Fall back
                # to daily bars so the chart still renders rather than returning 503.
                logger.warning(
                    "Intraday history unavailable for %s interval=%s (%s); "
                    "falling back to daily bars",
                    symbol,
                    interval,
                    exc,
                )
                raw = await self._av.get_daily(symbol, outputsize)
                ts_key = "Time Series (Daily)"
                actual_interval = "daily"
        elif interval == "weekly":
            raw = await self._av.get_weekly(symbol)
            ts_key = "Weekly Time Series"
        else:
            # Default: daily
            raw = await self._av.get_daily(symbol, outputsize)
            ts_key = "Time Series (Daily)"

        is_stale = bool(raw.get(_STALE_FLAG, False))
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
        return OHLCVResponse(
            symbol=symbol.upper(), interval=actual_interval, bars=bars, is_stale=is_stale
        )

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

        # Propagate staleness from any constituent indicator fetch.
        any_stale = any(
            raw.get(_STALE_FLAG, False)
            for raw in (sma_raw, ema_raw, rsi_raw, macd_raw, bb_raw)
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
            is_stale=any_stale,
        )

    # ------------------------------------------------------------------
    # News (Alpha Vantage → Finnhub fallback)
    # ------------------------------------------------------------------

    async def get_news(self, symbol: str) -> NewsResponse:
        # Attempt Alpha Vantage NEWS_SENTIMENT first.
        try:
            raw = await self._av.get_news(symbol)
            is_stale = bool(raw.get(_STALE_FLAG, False))
            feeds: list[dict[str, Any]] = raw.get("feed", [])
            items = [
                self._build_news_item(symbol, item)
                for item in feeds[:20]
            ]
            return NewsResponse(symbol=symbol.upper(), items=items, is_stale=is_stale)
        except Exception as exc:
            logger.warning(
                "Alpha Vantage news unavailable for %s (%s); falling back to Finnhub",
                symbol,
                exc,
            )

        # Finnhub fallback — no sentiment scores available from this source.
        try:
            fh_items, fh_is_stale = await self._fh.get_news(symbol)
            items = [
                NewsItem(
                    headline=item.get("headline", ""),
                    summary=item.get("summary", ""),
                    source=item.get("source", ""),
                    url=item.get("url", ""),
                    published_at=int(item.get("datetime", 0)),
                    sentiment_score=None,
                    sentiment_label=None,
                )
                for item in fh_items[:20]
            ]
            return NewsResponse(symbol=symbol.upper(), items=items, is_stale=fh_is_stale)
        except Exception as exc:
            logger.error("Finnhub news also failed for %s: %s", symbol, exc)
            return NewsResponse(symbol=symbol.upper(), items=[])

    # ------------------------------------------------------------------
    # Market snapshot aggregation (indicators + sentiment → DB)
    # ------------------------------------------------------------------

    async def get_market_snapshot(
        self, symbol: str, db: AsyncSession
    ) -> MarketSnapshotOut:
        """Build an aggregated market snapshot, persist it, and return it.

        Concurrently fetches the live quote, all technical indicators, and
        news with sentiment.  Scalar latest-values are extracted from each
        indicator series and a relevance-weighted average sentiment score is
        computed from the Alpha Vantage ``ticker_sentiment`` data (falls back
        to a simple mean when relevance scores are unavailable).  The result is
        written to the ``market_snapshots`` table so that the AI engine can
        replay historical context and avoid re-fetching on every signal run.

        When any data source falls back to stale cache, ``is_stale`` is set to
        ``True`` on the returned snapshot so callers can log or surface the
        degraded data quality.
        """
        sym = symbol.upper()

        quote, indicators, news_resp = await asyncio.gather(
            self.get_quote(sym),
            self.get_indicators(sym),
            self.get_news(sym),
        )

        snapshot_is_stale = quote.is_stale or indicators.is_stale or news_resp.is_stale

        # Extract the most recent scalar value from each indicator series.
        sma_20 = indicators.sma_20[-1].value if indicators.sma_20 else None
        ema_20 = indicators.ema_20[-1].value if indicators.ema_20 else None
        rsi_14 = indicators.rsi_14[-1].value if indicators.rsi_14 else None

        if indicators.macd:
            last_macd = indicators.macd[-1]
            macd_value: float | None = last_macd.macd
            macd_signal: float | None = last_macd.signal
            macd_histogram: float | None = last_macd.histogram
        else:
            macd_value = macd_signal = macd_histogram = None

        if indicators.bbands:
            last_bb = indicators.bbands[-1]
            bb_upper: float | None = last_bb.upper
            bb_middle: float | None = last_bb.middle
            bb_lower: float | None = last_bb.lower
        else:
            bb_upper = bb_middle = bb_lower = None

        # Compute relevance-weighted (or simple) average sentiment.
        agg_score, agg_label = self._aggregate_sentiment(news_resp.items)

        # Persist to DB.
        snapshot = MarketSnapshot(
            symbol=sym,
            price=Decimal(str(quote.price)),
            sma_20=_decimal_or_none(sma_20),
            ema_20=_decimal_or_none(ema_20),
            rsi_14=_decimal_or_none(rsi_14),
            macd_value=_decimal_or_none(macd_value),
            macd_signal=_decimal_or_none(macd_signal),
            macd_histogram=_decimal_or_none(macd_histogram),
            bb_upper=_decimal_or_none(bb_upper),
            bb_middle=_decimal_or_none(bb_middle),
            bb_lower=_decimal_or_none(bb_lower),
            sentiment_score=(
                _decimal_or_none(round(agg_score, 4)) if agg_score is not None else None
            ),
            sentiment_label=agg_label,
            news_count=len(news_resp.items),
            raw_indicators=indicators.model_dump(),
            raw_news={"items": [item.model_dump() for item in news_resp.items]},
        )
        db.add(snapshot)
        await db.commit()
        await db.refresh(snapshot)

        if snapshot_is_stale:
            logger.warning(
                "Market snapshot built from stale cache data | symbol=%s",
                sym,
            )

        return MarketSnapshotOut(
            id=snapshot.id,
            symbol=sym,
            captured_at=snapshot.captured_at,
            price=quote.price,
            indicators=LatestIndicatorSnapshot(
                sma_20=sma_20,
                ema_20=ema_20,
                rsi_14=rsi_14,
                macd_value=macd_value,
                macd_signal=macd_signal,
                macd_histogram=macd_histogram,
                bb_upper=bb_upper,
                bb_middle=bb_middle,
                bb_lower=bb_lower,
            ),
            sentiment=SentimentSummary(
                score=agg_score,
                label=agg_label,
                news_count=len(news_resp.items),
            ),
            is_stale=snapshot_is_stale,
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _build_news_item(symbol: str, item: dict[str, Any]) -> NewsItem:
        """Extract a NewsItem from an Alpha Vantage feed entry.

        Searches ``ticker_sentiment`` for the specific symbol and attaches the
        ticker-level sentiment score and label when present.
        """
        ticker_sentiments: list[dict[str, Any]] = item.get("ticker_sentiment", [])
        ts_entry = next(
            (
                t
                for t in ticker_sentiments
                if t.get("ticker", "").upper() == symbol.upper()
            ),
            None,
        )

        sentiment_score: float | None = None
        sentiment_label: str | None = None
        relevance_score: float | None = None
        if ts_entry:
            try:
                sentiment_score = float(ts_entry.get("ticker_sentiment_score", 0))
                sentiment_label = ts_entry.get("ticker_sentiment_label") or None
                relevance_score = float(ts_entry.get("relevance_score", 1.0))
            except (ValueError, TypeError):
                pass

        return NewsItem(
            headline=item.get("title", ""),
            summary=item.get("summary", ""),
            source=item.get("source", ""),
            url=item.get("url", ""),
            published_at=_parse_av_timestamp(item.get("time_published", "")),
            sentiment_score=sentiment_score,
            sentiment_label=sentiment_label,
            relevance_score=relevance_score,
        )

    @staticmethod
    def _aggregate_sentiment(
        items: list[NewsItem],
    ) -> tuple[float | None, str | None]:
        """Compute a relevance-weighted average sentiment score from news items.

        When ``relevance_score`` is available (Alpha Vantage items), each
        article's sentiment score is weighted by how relevant the article is to
        the specific ticker (0.0–1.0 from AV).  Falls back to a simple
        arithmetic mean when no weights are present (e.g. Finnhub fallback).

        Returns ``(score, label)`` where *score* is in [-1.0, 1.0] and *label*
        is the most frequently occurring sentiment label.  Both are ``None``
        when no scored items exist.
        """
        scored = [item for item in items if item.sentiment_score is not None]
        if not scored:
            return None, None

        # Prefer relevance-weighted average; fall back to simple mean when
        # relevance scores are absent (all None, i.e. Finnhub source).
        total_weight = sum(
            item.relevance_score
            for item in scored
            if item.relevance_score is not None
        )
        if total_weight > 0:
            weighted_sum = sum(
                item.sentiment_score * item.relevance_score  # type: ignore[operator]
                for item in scored
                if item.sentiment_score is not None and item.relevance_score is not None
            )
            avg_score = weighted_sum / total_weight
        else:
            avg_score = sum(  # type: ignore[assignment]
                item.sentiment_score for item in scored if item.sentiment_score is not None
            ) / len(scored)

        label_counts: Counter[str] = Counter(
            item.sentiment_label
            for item in scored
            if item.sentiment_label
        )
        most_common_label = label_counts.most_common(1)[0][0] if label_counts else None

        return avg_score, most_common_label
