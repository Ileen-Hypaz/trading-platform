from functools import lru_cache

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

    # Brokerage
    BROKER_TYPE: str = "paper"
    INITIAL_CASH_BALANCE: float = 100_000.0
    ALPACA_API_KEY: str = ""
    ALPACA_SECRET_KEY: str = ""
    ALPACA_BASE_URL: str = ""

    # Cloud Scheduler authentication
    # When set, POST /api/v1/auto-trading/run requires
    # "Authorization: Bearer <value>" matching this secret.
    # Leave empty to disable auth enforcement (development only).
    SCHEDULER_SECRET: str = ""


@lru_cache
def get_settings() -> Settings:
    return Settings()
