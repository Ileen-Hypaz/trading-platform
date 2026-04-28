from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, Field


class SearchResult(BaseModel):
    symbol: str
    name: str
    type: str
    region: str
    currency: str


class SearchResponse(BaseModel):
    results: list[SearchResult]
    # True when the response was served from stale cache due to an upstream
    # API outage.  Clients may surface this to indicate data freshness.
    is_stale: bool = False


class Quote(BaseModel):
    symbol: str
    price: float
    open: float
    high: float
    low: float
    previous_close: float
    change: float
    change_percent: float
    volume: int
    latest_trading_day: str
    # True when the quote was served from stale cache due to an upstream
    # API outage.  Clients may surface this to indicate data freshness.
    is_stale: bool = False


class OHLCVBar(BaseModel):
    timestamp: str
    open: float
    high: float
    low: float
    close: float
    volume: int


class OHLCVResponse(BaseModel):
    symbol: str
    interval: str
    bars: list[OHLCVBar]
    is_stale: bool = False


class IndicatorValue(BaseModel):
    timestamp: str
    value: float


class MACDValue(BaseModel):
    timestamp: str
    macd: float
    signal: float
    histogram: float


class BollingerBandValue(BaseModel):
    timestamp: str
    upper: float
    middle: float
    lower: float


class TechnicalIndicators(BaseModel):
    symbol: str
    sma_20: list[IndicatorValue]
    ema_20: list[IndicatorValue]
    rsi_14: list[IndicatorValue]
    macd: list[MACDValue]
    bbands: list[BollingerBandValue]
    is_stale: bool = False


class NewsItem(BaseModel):
    headline: str
    summary: str
    source: str
    url: str
    published_at: int
    # Ticker-specific sentiment extracted from Alpha Vantage NEWS_SENTIMENT feed.
    # All three fields are None when the data source is Finnhub, which does not
    # supply sentiment or relevance information.
    sentiment_score: float | None = None   # ticker_sentiment_score  (-1.0 to 1.0)
    sentiment_label: str | None = None     # ticker_sentiment_label  (e.g. "Bullish")
    relevance_score: float | None = None   # how relevant the article is to the ticker (0.0–1.0)


class NewsResponse(BaseModel):
    symbol: str
    items: list[NewsItem]
    is_stale: bool = False


# ---------------------------------------------------------------------------
# Watchlist schemas
# ---------------------------------------------------------------------------


class WatchlistAdd(BaseModel):
    symbol: str = Field(..., min_length=1, max_length=10, description="Ticker symbol to track")
    name: str | None = Field(None, description="Optional company display name")
    notes: str | None = Field(None, description="Optional free-text notes")


class WatchlistItem(BaseModel):
    id: uuid.UUID
    symbol: str
    name: str | None
    notes: str | None
    added_at: datetime

    model_config = {"from_attributes": True}


class WatchlistListResponse(BaseModel):
    items: list[WatchlistItem]
    total: int


# ---------------------------------------------------------------------------
# Market snapshot schemas (aggregated indicators + sentiment for AI engine)
# ---------------------------------------------------------------------------


class LatestIndicatorSnapshot(BaseModel):
    """Scalar values from the most recent data point of each indicator series."""

    sma_20: float | None = None
    ema_20: float | None = None
    rsi_14: float | None = None
    macd_value: float | None = None
    macd_signal: float | None = None
    macd_histogram: float | None = None
    bb_upper: float | None = None
    bb_middle: float | None = None
    bb_lower: float | None = None


class SentimentSummary(BaseModel):
    """Aggregated news sentiment for a symbol."""

    score: float | None = None  # relevance-weighted average of ticker_sentiment_score, -1.0 to 1.0
    label: str | None = None    # most frequent ticker_sentiment_label
    news_count: int = 0


class MarketSnapshotOut(BaseModel):
    """Full aggregated market snapshot ready for the AI signal engine."""

    id: uuid.UUID
    symbol: str
    captured_at: datetime
    price: float
    indicators: LatestIndicatorSnapshot
    sentiment: SentimentSummary
    # True when any constituent data (quote, indicators, or news) was served
    # from stale cache due to an upstream API outage.
    is_stale: bool = False
