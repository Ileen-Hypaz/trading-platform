from pydantic import BaseModel


class SearchResult(BaseModel):
    symbol: str
    name: str
    type: str
    region: str
    currency: str


class SearchResponse(BaseModel):
    results: list[SearchResult]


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


class NewsItem(BaseModel):
    headline: str
    summary: str
    source: str
    url: str
    published_at: int


class NewsResponse(BaseModel):
    symbol: str
    items: list[NewsItem]
