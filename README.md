# Trading Platform Backend

FastAPI backend for an AI-powered trading platform. Provides REST APIs for trade execution, market data ingestion, AI-driven signal generation, portfolio management, a guardrail rules engine, and an automated trading scheduler loop.

## Tech Stack

- **API Framework**: FastAPI 0.115+
- **ASGI Server**: Uvicorn
- **ORM**: SQLAlchemy 2.0 (async) with asyncpg
- **Migrations**: Alembic
- **Cache**: Redis (via redis-py asyncio)
- **AI**: Anthropic SDK — Claude Sonnet 4.5 with prompt caching
- **Configuration**: pydantic-settings (env-only, no hardcoded values)
- **Runtime**: Python 3.12
- **Packaging**: uv
- **Deployment**: Google Cloud Run via Cloud Build + Cloud Scheduler

## Project Structure

```
app/
  api/routes/       # FastAPI route handlers
  ai_engine/        # Claude signal generation (BUY/SELL/HOLD)
  auto_trading/     # Scheduler pipeline, schemas, Redis state
  brokerage/        # PaperBroker + broker abstraction
  guardrails/       # Rules engine (6 rules), SL/TP checks
  market_data/      # Alpha Vantage + Finnhub with Redis cache
  cache/            # Redis client lifecycle
  db/               # SQLAlchemy models + Alembic migrations
  config.py         # pydantic-settings singleton
  main.py           # FastAPI app factory + lifespan
infra/
  cloud-scheduler.sh  # Cloud Scheduler provisioning script
alembic/            # Migration scripts (001 → 004)
cloudbuild.yaml     # Cloud Build CI/CD pipeline
Dockerfile
```

## Installation & Setup

```bash
cp .env.example .env
# Edit .env with your local values

uv sync
uv run uvicorn app.main:app --reload
```

The API will be available at `http://localhost:8080`. The health endpoint is at `GET /health`.

## Environment Variables

Copy `.env.example` to `.env` and fill in real values before running locally. All variables are read exclusively from the environment — nothing is hardcoded.

| Variable | Required | Description |
|---|---|---|
| `DATABASE_URL` | Yes | PostgreSQL connection string (asyncpg driver) |
| `REDIS_URL` | Yes | Redis connection string |
| `ANTHROPIC_API_KEY` | Yes | Anthropic API key for AI signal generation |
| `ALPHA_VANTAGE_API_KEY` | No | Alpha Vantage market data API key |
| `FINNHUB_API_KEY` | No | Finnhub market data API key (fallback) |
| `CORS_ORIGINS` | No | Comma-separated allowed origins (default `*`) |
| `BROKER_TYPE` | No | `paper` (default) or `alpaca` |
| `INITIAL_CASH_BALANCE` | No | Starting cash for the paper portfolio (default `100000.0`) |
| `ALPACA_API_KEY` | No | Alpaca brokerage key (real/live broker only) |
| `ALPACA_SECRET_KEY` | No | Alpaca brokerage secret |
| `ALPACA_BASE_URL` | No | Alpaca base URL |
| `SCHEDULER_SECRET` | No* | Shared Bearer token for `POST /api/v1/auto-trading/run`. Required in production — see [Cloud Scheduler Setup](#cloud-scheduler-setup) |
| `PORT` | No | HTTP port (default `8080`) |
| `ENV` | No | `production` or `development` |
| `LOG_LEVEL` | No | Logging level (default `INFO`) |
| `SERVICE_NAME` | No | Service name reported by the health endpoint (default `trading-backend`) |

\* `SCHEDULER_SECRET` should always be set in production deployments. When empty the auth check is skipped (development mode only).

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

Alembic reads `DATABASE_URL` from the environment and converts the asyncpg URL to a synchronous psycopg2 URL automatically. Migration chain: `001_initial_schema` → `002_seed_guardrail_defaults` → `003_add_market_snapshots` → `004_add_auto_trading`.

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
| `GET` | `/market/history/{symbol}` | OHLCV bars |
| `GET` | `/market/indicators/{symbol}` | SMA-20, EMA-20, RSI-14, MACD, Bollinger Bands |
| `GET` | `/market/news/{symbol}` | News + sentiment |
| `GET` | `/market/snapshot/{symbol}` | Aggregated indicator + sentiment snapshot |

### Watchlist (`/watchlist`)
| Method | Path | Description |
|---|---|---|
| `GET` | `/watchlist` | List all tracked symbols |
| `POST` | `/watchlist` | Add a symbol |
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
| `POST` | `/signals/generate` | Generate BUY/SELL/HOLD signals for one or more symbols |
| `GET` | `/signals/latest` | Latest signal for each watchlist and open-position symbol |
| `GET` | `/signals/latest/{symbol}` | Latest signal for a single symbol |

### Guardrails (`/guardrails`)
| Method | Path | Description |
|---|---|---|
| `GET` | `/guardrails/rules` | List all rule configurations |
| `PATCH` | `/guardrails/rules/{rule_name}` | Update a rule value or enable/disable it |

### Auto-Trading (`/auto-trading`)
| Method | Path | Auth | Description |
|---|---|---|---|
| `POST` | `/auto-trading/run` | Bearer token | Cloud Scheduler trigger — runs the full pipeline |
| `GET` | `/auto-trading/status` | None | Current enabled + pause state |
| `PATCH` | `/auto-trading/toggle` | None | Enable or disable auto-trading |
| `GET` | `/auto-trading/logs` | None | Paginated trade activity log |

### Health
| Method | Path | Description |
|---|---|---|
| `GET` | `/health` | Liveness probe |

## Auto-Trading Architecture

The auto-trading system is triggered externally by Cloud Scheduler rather than running an in-process background loop. This design is intentional and well-suited for Cloud Run's stateless, scale-to-zero execution model.

### Execution Pipeline (per scheduler tick)

When `POST /api/v1/auto-trading/run` is called:

1. **Guard: daily-loss pause flag** — if the Redis key `auto_trade:daily_loss_paused` exists, the run is skipped immediately.
2. **Guard: DB enable toggle** — if auto-trading is disabled in `auto_trade_settings`, the run is skipped.
3. **Guard: run lock** — a Redis SET NX lock (`auto_trade:run_lock`, 5-minute TTL) prevents overlapping executions from duplicate Cloud Scheduler invocations or concurrent Cloud Run instances.
4. **Symbol collection** — union of watchlist symbols and open portfolio positions.
5. **Signal generation** — for each symbol: market snapshot → Claude Sonnet 4.5 → BUY/SELL/HOLD signal.
6. **Guardrail evaluation** — non-HOLD signals are evaluated against all six guardrail rules.
7. **Trade execution** — approved signals execute via PaperBroker.
8. **Daily-loss cap check** — after each executed trade, if total daily loss exceeds the cap threshold, the Redis pause flag is set with a TTL aligned to 4 PM ET.
9. **Stop-loss / take-profit checks** — all open positions are scanned for SL/TP triggers; triggered positions are sold immediately.
10. **Activity log** — every decision (executed, skipped, blocked) is persisted to `auto_trade_logs`.

### Stop-Loss / Take-Profit (SL/TP) Behaviour

SL/TP checks are performed inline during each scheduled pipeline run (step 9 above). This approach avoids the need for a long-running background process, which is incompatible with Cloud Run's stateless, scale-to-zero model. Each Cloud Scheduler invocation performs SL/TP evaluation without relying on any persistent in-container state — all required data (positions, prices, rule thresholds) is fetched from the database and market data APIs at run time.

### Redis Pause Flag TTL and Trading Day Boundaries

The daily-loss pause flag (`auto_trade:daily_loss_paused`) uses a time-to-live (TTL) calculated to expire at exactly 4:00 PM US Eastern Time (market close), regardless of the container's system timezone. The calculation:

- Uses `zoneinfo.ZoneInfo("America/New_York")` to obtain the current ET wall-clock time.
- If a breach occurs **before** 4 PM ET, the TTL is set to the seconds remaining until market close that day.
- If a breach occurs **at or after** 4 PM ET (after-hours), the TTL is set to the seconds remaining until 4 PM ET on the **next calendar day**.
- Minimum TTL is 60 seconds to avoid a near-zero expiry race condition.

This logic is timezone-aware and handles daylight-saving transitions correctly because `ZoneInfo` uses the IANA tz database.

The start-of-day portfolio value is cached in Redis under `auto_trade:start_of_day_value:{YYYY-MM-DD}` (UTC date) with a 36-hour TTL. This key survives across multiple intra-day scheduler invocations but is automatically replaced when the UTC date rolls over.

## Guardrail Rules

Six rules are seeded by migration `002_seed_guardrail_defaults` and configurable via `PATCH /guardrails/rules/{rule_name}`:

| Rule | Default | Description |
|---|---|---|
| `max_risk_per_trade` | 2% | Maximum portfolio fraction risked per single trade |
| `daily_loss_cap` | 5% | Halt trading when daily loss reaches this fraction |
| `stop_loss` | 5% | Auto-sell a position when unrealised loss reaches this fraction |
| `take_profit` | 10% | Auto-sell a position when unrealised gain reaches this fraction |
| `max_position_size` | 20% | Maximum portfolio fraction in any single position |
| `max_open_positions` | 10 | Maximum number of concurrent open positions |

## Deployment

### Automated CI/CD via Cloud Build

Deployments are automated via `cloudbuild.yaml`. Push to the configured trigger branch to:

1. Build the Docker image and push to Artifact Registry.
2. Deploy to Cloud Run with Secret Manager secrets injected as environment variables.

Default substitution values:

| Variable | Default |
|---|---|
| `_REGION` | `us-central1` |
| `_REPO` | `trading-platform` |
| `_SERVICE` | `trading-backend` |

Override via `--substitutions` in `gcloud builds submit` or through the Cloud Build trigger configuration.

### Secret Manager Secrets

The following secrets must exist in Secret Manager before the first Cloud Build deployment:

| Secret Name | Maps to Env Var | Description |
|---|---|---|
| `anthropic-api-key` | `ANTHROPIC_API_KEY` | Anthropic API key |
| `alpha-vantage-api-key` | `ALPHA_VANTAGE_API_KEY` | Alpha Vantage market data key |
| `finnhub-api-key` | `FINNHUB_API_KEY` | Finnhub market data key |
| `trading-scheduler-secret` | `SCHEDULER_SECRET` | Shared Bearer token for the `/run` endpoint |

Create secrets (replace placeholder values with real credentials):

```bash
echo -n "sk-ant-..." | gcloud secrets create anthropic-api-key --data-file=- --replication-policy=automatic
echo -n "..." | gcloud secrets create alpha-vantage-api-key --data-file=- --replication-policy=automatic
echo -n "..." | gcloud secrets create finnhub-api-key --data-file=- --replication-policy=automatic
# The scheduler secret is created automatically by infra/cloud-scheduler.sh
```

The Cloud Build / Cloud Run service account needs `roles/secretmanager.secretAccessor` on each secret:

```bash
SA="$(gcloud projects describe ${PROJECT_ID} --format='value(projectNumber)')-compute@developer.gserviceaccount.com"
for secret in anthropic-api-key alpha-vantage-api-key finnhub-api-key trading-scheduler-secret; do
  gcloud secrets add-iam-policy-binding "${secret}" \
    --member="serviceAccount:${SA}" \
    --role="roles/secretmanager.secretAccessor"
done
```

### Cloud Scheduler Setup

The `infra/cloud-scheduler.sh` script provisions everything needed to run the auto-trading scheduler:

```bash
export PROJECT_ID=your-gcp-project-id
export REGION=us-central1
export BACKEND_URL=https://trading-backend-<hash>-uc.a.run.app
bash infra/cloud-scheduler.sh
```

The script:
1. Creates a dedicated service account (`trading-scheduler-sa`) for Cloud Scheduler.
2. Grants `roles/run.invoker` on the backend Cloud Run service to that account.
3. Creates (or reuses) the `trading-scheduler-secret` Secret Manager secret with a randomly generated 48-byte token.
4. Creates or updates the Cloud Scheduler job with the `POST /api/v1/auto-trading/run` target.

**Default cron schedule**: `*/5 14-20 * * 1-5` (every 5 minutes, 14:00–20:59 UTC, Monday–Friday — covers NYSE market hours plus 30-minute buffer). Override via `CRON_SCHEDULE` env var before running the script.

#### Authentication Flow

The `/run` endpoint uses a two-layer auth model:

1. **Cloud Run IAM** (`--no-allow-unauthenticated`): Cloud Scheduler presents a Google-signed OIDC token in the `Authorization: Bearer <oidc_token>` header (auto-generated by `--oidc-service-account-email`). Cloud Run validates this token at the infrastructure level before the request reaches the application — only the `trading-scheduler-sa` service account can pass.
2. **Application-level shared secret** (`SCHEDULER_SECRET`): The scheduler job also sends `X-Scheduler-Secret: <token>` (a distinct custom header, separate from `Authorization`). The backend validates this against `SCHEDULER_SECRET` using constant-time comparison (`hmac.compare_digest`). Using a different header name avoids conflict with the OIDC `Authorization` header and keeps the second factor effective even if the Cloud Run IAM policy is ever relaxed.

To manually trigger a test run:

```bash
gcloud scheduler jobs run auto-trading-trigger \
  --location=us-central1 \
  --project=${PROJECT_ID}
```

To rotate the scheduler secret:

```bash
python3 -c 'import secrets; print(secrets.token_urlsafe(48))' | \
  gcloud secrets versions add trading-scheduler-secret --data-file=-
# Then re-run infra/cloud-scheduler.sh to update the job header
```
