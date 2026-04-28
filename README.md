# Trading Platform Backend

FastAPI backend for an AI-powered trading platform. Provides REST APIs for trade execution, market data ingestion, AI-driven analysis, and portfolio management.

## Tech Stack

- **API Framework**: FastAPI 0.115+
- **ASGI Server**: Uvicorn (dev) / Gunicorn + Uvicorn workers (prod)
- **ORM**: SQLAlchemy 2.0 (async) with asyncpg
- **Migrations**: Alembic
- **Cache / Pub-Sub**: Redis (via redis-py asyncio)
- **AI**: Anthropic SDK
- **Configuration**: pydantic-settings (env-only, no hardcoded values)
- **Runtime**: Python 3.12
- **Packaging**: uv
- **Deployment**: Google Cloud Run via Cloud Build

## Installation & Setup

```bash
cp .env.example .env
# Edit .env with your local values

uv sync
uv run uvicorn app.main:app --reload
```

The API will be available at `http://localhost:8080`. The health endpoint is at `GET /health`.

## Environment Variables

Copy `.env.example` to `.env` and fill in real values before running locally. All variables are documented in `.env.example`. Required variables:

| Variable | Description |
|---|---|
| `DATABASE_URL` | PostgreSQL connection string (asyncpg driver) |
| `REDIS_URL` | Redis connection string |
| `ANTHROPIC_API_KEY` | Anthropic API key for AI features |

See `.env.example` for the full list including optional market data and brokerage keys.

## Running the Project

### Database Migrations

```bash
# Apply all pending migrations
uv run alembic upgrade head

# Create a new migration after model changes
uv run alembic revision --autogenerate -m "describe your change"

# Downgrade one revision
uv run alembic downgrade -1
```

Alembic reads `DATABASE_URL` from the environment and converts the asyncpg URL to a synchronous psycopg2 URL automatically.

### Docker

```bash
# Build the image
docker build -t trading-backend .

# Run locally (requires .env)
docker run --env-file .env -p 8080:8080 trading-backend
```

## API Endpoints

All routes are prefixed with `/api/v1` unless noted.

### Market Data (`/market`)
| Method | Path | Description |
|---|---|---|
| `GET` | `/market/search?q=` | Symbol typeahead search |
| `GET` | `/market/quote/{symbol}` | Real-time quote |
| `GET` | `/market/history/{symbol}` | OHLCV bars (interval/outputsize params) |
| `GET` | `/market/indicators/{symbol}` | SMA-20, EMA-20, RSI-14, MACD, Bollinger Bands |
| `GET` | `/market/news/{symbol}` | News + sentiment (Alpha Vantage → Finnhub fallback) |
| `GET` | `/market/snapshot/{symbol}` | Build & persist aggregated indicator+sentiment snapshot |

### Watchlist (`/watchlist`)
| Method | Path | Description |
|---|---|---|
| `GET` | `/watchlist` | List all tracked symbols |
| `POST` | `/watchlist` | Add a symbol (body: `{symbol, name?, notes?}`) |
| `DELETE` | `/watchlist/{symbol}` | Remove a symbol |

### Brokerage (`/brokerage`)
| Method | Path | Description |
|---|---|---|
| `POST` | `/brokerage/orders` | Place a buy or sell order |
| `GET` | `/brokerage/portfolio` | Portfolio positions with live P&L |
| `GET` | `/brokerage/balance` | Cash balance |
| `GET` | `/brokerage/trades` | Paginated trade history |

### Signals (`/signals`)
| Method | Path | Description |
|---|---|---|
| `POST` | `/signals/generate` | Generate BUY/SELL/HOLD signals for one or more symbols (body: `{symbols: []}`) |
| `GET` | `/signals/latest` | Latest signal for each watchlist and open-position symbol |
| `GET` | `/signals/latest/{symbol}` | Latest signal for a single symbol (404 if none) |

### Health
| Method | Path | Description |
|---|---|---|
| `GET` | `/health` | Liveness probe |

## Deployment

Deployments are automated via **Google Cloud Build** using `cloudbuild.yaml`.

1. Push to the configured trigger branch.
2. Cloud Build builds the Docker image, pushes it to Artifact Registry, and deploys to Cloud Run.
3. The Cloud Run service runs as a non-root user and reads all configuration from Secret Manager / environment variables injected at deploy time.

Default substitution values in `cloudbuild.yaml`:

| Variable | Default |
|---|---|
| `_REGION` | `us-central1` |
| `_REPO` | `trading-platform` |
| `_SERVICE` | `trading-backend` |

Override these via `--substitutions` in `gcloud builds submit` or through the Cloud Build trigger configuration.
