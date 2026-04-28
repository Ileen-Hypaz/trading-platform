import enum


class TradeSide(enum.StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class TradeStatus(enum.StrEnum):
    PENDING = "PENDING"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"


class TradeSource(enum.StrEnum):
    MANUAL = "MANUAL"
    AUTO = "AUTO"


class SignalAction(enum.StrEnum):
    BUY = "BUY"
    SELL = "SELL"
    HOLD = "HOLD"


class AutoTradeOutcome(enum.StrEnum):
    EXECUTED = "executed"
    SKIPPED = "skipped"
    BLOCKED = "blocked"
