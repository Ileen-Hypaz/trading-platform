from decimal import Decimal
from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    # Database
    DATABASE_URL: str

    # Redis
    REDIS_URL: str

    # Anthropic
    ANTHROPIC_API_KEY: str

    # Market data providers
    ALPHA_VANTAGE_API_KEY: str = ""
    FINNHUB_API_KEY: str = ""

    # CORS
    CORS_ORIGINS: str = "*"

    # Service
    PORT: int = 8080
    ENV: str = "production"
    LOG_LEVEL: str = "INFO"
    SERVICE_NAME: str = "trading-backend"

    # Application-level API authentication
    # When APP_AUTH_ENABLED=True, all mutation endpoints require
    # Authorization: Bearer <APP_API_KEY> header.
    APP_AUTH_ENABLED: bool = True
    APP_API_KEY: str = ""

    # Brokerage
    BROKER_TYPE: str = "paper"
    INITIAL_CASH_BALANCE: Decimal = Decimal("100000.00")
    ALPACA_API_KEY: str = ""
    ALPACA_SECRET_KEY: str = ""
    ALPACA_BASE_URL: str = ""
    # When BROKER_TYPE is not "paper", this flag must be True to allow execution.
    # Prevents accidentally routing live orders before explicit opt-in.
    ENABLE_REAL_BROKER: bool = False

    # Cloud Scheduler authentication
    # When set, POST /api/v1/auto-trading/run requires the
    # X-Scheduler-Secret header to carry this value (constant-time comparison).
    # An empty value is REJECTED in production — do not rely on the old bypass behaviour.
    SCHEDULER_SECRET: str = ""

    # Auto-trading signal quality gates
    AI_MIN_CONFIDENCE: float = 0.45
    ALLOW_AFTER_HOURS_TRADING: bool = False
    MAX_MISSING_INDICATORS: int = 4

    # External API retry configuration
    # Applied to Alpha Vantage, Finnhub, and Anthropic calls.
    RETRY_MAX_ATTEMPTS: int = 3      # Total attempts (including the first call).
    RETRY_BASE_DELAY_S: float = 1.0  # Initial backoff delay in seconds.
    RETRY_MAX_DELAY_S: float = 60.0  # Maximum backoff delay in seconds (before jitter).

    @field_validator("INITIAL_CASH_BALANCE", mode="before")
    @classmethod
    def _coerce_initial_cash_balance(cls, v: object) -> Decimal:
        """Accept string or numeric env-var values and coerce to Decimal."""
        if isinstance(v, Decimal):
            return v
        return Decimal(str(v))


@lru_cache
def get_settings() -> Settings:
    return Settings()
