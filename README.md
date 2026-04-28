# Trading Platform Backend

FastAPI backend for an AI-powered trading platform. Provides REST APIs for trade execution, market data ingestion, AI-driven signal generation, portfolio management, a guardrail rules engine, and an automated trading scheduler loop.

## Tech Stack

- **API Framework**: FastAPI 0.115+
- **ASGI Server**: Uvicorn
- **ORM**: SQLAlchemy 2.0 (async) with asyncpg
- **Migrations**: Alembic
- **Cache**: Redis (via redis-py asyncio)
- **AI**: Anthropic SDK — Claude Sonnet 4.5 (`claude-sonnet-4-5-20250929`) with structured outputs and prompt caching
- **Configuration**: pydantic-settings (env-only, no hardcoded values)
- **Runtime**: Python 3.12, packaged with uv
- **Deployment**: Google Cloud Run via Cloud Build + Cloud Scheduler

## Project Structure

```
app/
  api/routes/         # FastAPI route handlers
  ai_engine/          # Claude signal generation (BUY/SELL/HOLD)
  auto_trading/       # Scheduler pipeline, schemas, Redis state
  brokerage/          # PaperBroker + BrokerBase abstraction
  guardrails/         # Rules engine (6 rules), SL/TP checks
  market_data/        # Alpha Vantage + Finnhub with Redis cache
  cache/              # Redis client lifecycle
  db/                 # SQLAlchemy models + Alembic migrations
  middleware/         # CorrelationIdMiddleware, global error handlers
  utils/              # ErrorCode/ErrorResponse, retry helpers
  config.py           # pydantic-settings singleton
  main.py             # FastAPI app factory + lifespan
infra/
  cloud-scheduler.sh  # Cloud Scheduler provisioning script
alembic/              # Migration scripts (001 → 004)
cloudbuild.yaml       # Cloud Build CI/CD pipeline
docker-compose.yml    # Local dev: Postgres + Redis containers
Dockerfile
```

## Local Development

### Prerequisites

- Python 3.12+
- [uv](https://docs.astral.sh/uv/) (`pip install uv`)
- Docker and Docker Compose

### Option A: Fully local (local PostgreSQL + Redis)

Start a local Postgres and Redis via Docker Compose, then run the app with the uv dev server.

```bash
# 1. Start local Postgres + Redis
docker compose up -d

# 2. Install Python dependencies
uv sync

# 3. Configure environment
cp .env.example .env
# DATABASE_URL and REDIS_URL already match the docker-compose credentials.
# Fill in ANTHROPIC_API_KEY (required) and optionally ALPHA_VANTAGE_API_KEY,
# FINNHUB_API_KEY.

# 4. Apply database migrations
uv run alembic upgrade head

# 5. Start the development server (auto-reload on file changes)
uv run uvicorn app.main:app --reload --port 8080
```

The API is available at `http://localhost:8080`. The health endpoint is at `GET /health`.

### Option B: Cloud SQL Auth Proxy (develop against a Cloud SQL instance)

Use this when you need to develop against a Cloud SQL PostgreSQL instance (e.g. a shared dev database on GCP) rather than a local Postgres container.

**Prerequisites**: `gcloud` CLI authenticated, and a service account with `roles/cloudsql.client` on the target instance, or Application Default Credentials.

```bash
# 1. Start the Cloud SQL Auth Proxy
#    Replace PROJECT:REGION:INSTANCE with your Cloud SQL instance connection name.
CLOUD_SQL_INSTANCE="PROJECT:REGION:INSTANCE"

# Option 1 — service account JSON key:
docker run -d --name cloudsql-proxy \
  -p 127.0.0.1:5432:5432 \
  -v "$(pwd)/credentials/service-account.json":/credentials.json:ro \
  gcr.io/cloud-sql-connectors/cloud-sql-proxy:2 \
  --address=0.0.0.0 --port=5432 \
  --credentials-file=/credentials.json \
  "${CLOUD_SQL_INSTANCE}"

# Option 2 — Application Default Credentials (after gcloud auth application-default login):
docker run -d --name cloudsql-proxy \
  -p 127.0.0.1:5432:5432 \
  -v "${HOME}/.config/gcloud":/root/.config/gcloud:ro \
  gcr.io/cloud-sql-connectors/cloud-sql-proxy:2 \
  --address=0.0.0.0 --port=5432 \
  "${CLOUD_SQL_INSTANCE}"

# 2. Start Redis locally
docker compose up -d redis

# 3. Configure environment
cp .env.example .env
# Set DATABASE_URL to point to the Cloud SQL DB via the proxy on localhost:5432
# DATABASE_URL=postgresql+asyncpg://user:password@localhost:5432/trading_db
# REDIS_URL=redis://localhost:6379/0

# 4. Apply migrations and start the app
uv run alembic upgrade head
uv run uvicorn app.main:app --reload --port 8080
```

## Environment Variables

Copy `.env.example` to `.env` and fill in values before running locally. In production, all variables are injected by Cloud Run via Secret Manager — nothing is hardcoded.

| Variable | Required | Default | Description |
|---|---|---|---|
| `DATABASE_URL` | **Yes** | — | PostgreSQL connection string (asyncpg driver). e.g. `postgresql+asyncpg://user:pw@host:5432/db` |
| `REDIS_URL` | **Yes** | — | Redis connection string. e.g. `redis://localhost:6379/0` |
| `ANTHROPIC_API_KEY` | **Yes** | — | Anthropic API key for AI signal generation via Claude Sonnet 4.5 |
| `ALPHA_VANTAGE_API_KEY` | No | `""` | Alpha Vantage market data API key. Service degrades gracefully (returns stale data) when absent. |
| `FINNHUB_API_KEY` | No | `""` | Finnhub market data API key used as a fallback and for news/sentiment data. |
| `CORS_ORIGINS` | No | `*` | Comma-separated allowed CORS origins. e.g. `https://trading-frontend-xxx-uc.a.run.app` |
| `BROKER_TYPE` | No | `paper` | Broker implementation: `paper` (simulation) or `alpaca` (real broker stub — see [Brokerage Adapter](#brokerage-adapter)). |
| `INITIAL_CASH_BALANCE` | No | `100000.0` | Starting cash balance for a new paper portfolio. |
| `ALPACA_API_KEY` | No | `""` | Alpaca brokerage API key (only used when `BROKER_TYPE=alpaca`). |
| `ALPACA_SECRET_KEY` | No | `""` | Alpaca brokerage secret key (only used when `BROKER_TYPE=alpaca`). |
| `ALPACA_BASE_URL` | No | `""` | Alpaca base URL. e.g. `https://paper-api.alpaca.markets` |
| `SCHEDULER_SECRET` | No\* | `""` | Shared token validated in the `X-Scheduler-Secret` header on `POST /api/v1/auto-trading/run`. When empty the check is skipped (dev mode only). Must be set in production. |
| `PORT` | No | `8080` | HTTP port bound by Uvicorn. Cloud Run injects this automatically. |
| `ENV` | No | `production` | Runtime environment name reported by the health endpoint: `production` or `development`. |
| `LOG_LEVEL` | No | `INFO` | Root logger level: `DEBUG`, `INFO`, `WARNING`, `ERROR`. |
| `SERVICE_NAME` | No | `trading-backend` | Service name included in health-check responses for observability. |
| `RETRY_MAX_ATTEMPTS` | No | `3` | Maximum retry attempts for transient external API failures (Anthropic, Alpha Vantage, Finnhub). |
| `RETRY_BASE_DELAY_S` | No | `1.0` | Initial backoff delay in seconds. Doubles on each attempt with jitter. |
| `RETRY_MAX_DELAY_S` | No | `60.0` | Maximum backoff delay cap in seconds. |

\* `SCHEDULER_SECRET` must be set in every production deployment. When empty, the auth check on `/run` is skipped — intentional for local development, insecure in production.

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

Alembic reads `DATABASE_URL` from the environment and converts the asyncpg driver prefix to psycopg2 automatically. Migration chain: `001_initial_schema` → `002_seed_guardrail_defaults` → `003_add_market_snapshots` → `004_add_auto_trading`.

### Docker (single container)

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
| `POST` | `/auto-trading/run` | OIDC + X-Scheduler-Secret | Cloud Scheduler trigger — runs the full pipeline |
| `GET` | `/auto-trading/status` | None | Current enabled + pause state |
| `PATCH` | `/auto-trading/toggle` | None | Enable or disable auto-trading |
| `GET` | `/auto-trading/logs` | None | Paginated trade activity log |

### Health

| Method | Path | Description |
|---|---|---|
| `GET` | `/health` | Liveness probe — checks DB, Redis, and external APIs |

The health endpoint returns HTTP 200 with status `healthy` or `degraded` when core services are up, and HTTP 503 with `unhealthy` when the database or Redis is unreachable. External API checks (`alpha_vantage`, `finnhub`, `anthropic`) return `unreachable` or `unconfigured` and never cause an `unhealthy` status on their own.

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

### Stop-Loss / Take-Profit Behaviour

SL/TP checks run inline during each scheduled pipeline invocation (step 9). This avoids a long-running background process, which is incompatible with Cloud Run's scale-to-zero model. All required data (positions, prices, rule thresholds) is fetched fresh from the database and market data APIs each run — no persistent in-container state is assumed.

### Redis Pause Flag TTL and Trading Day Boundaries

The daily-loss pause flag (`auto_trade:daily_loss_paused`) uses a TTL calculated to expire at 4:00 PM US Eastern Time (market close), regardless of container timezone:

- Uses `zoneinfo.ZoneInfo("America/New_York")` to obtain the current ET wall-clock time.
- If a breach occurs **before** 4 PM ET, the TTL is set to seconds remaining until market close that day.
- If a breach occurs **at or after** 4 PM ET (after-hours), the TTL extends to 4 PM ET on the **next calendar day**.
- Minimum TTL is 60 seconds to avoid a near-zero expiry race condition.

The start-of-day portfolio value is cached in Redis under `auto_trade:start_of_day_value:{YYYY-MM-DD}` (UTC date) with a 36-hour TTL. This key persists across intra-day scheduler invocations and is automatically superseded when the UTC date rolls over.

## Guardrail Rules

Six rules are seeded by migration `002_seed_guardrail_defaults` and configurable at runtime via `PATCH /guardrails/rules/{rule_name}`:

| Rule | Default | Description |
|---|---|---|
| `max_risk_per_trade` | 2% | Maximum portfolio fraction risked per single trade |
| `daily_loss_cap` | 5% | Halt trading when daily loss reaches this fraction |
| `stop_loss` | 5% | Auto-sell a position when unrealised loss reaches this fraction |
| `take_profit` | 10% | Auto-sell a position when unrealised gain reaches this fraction |
| `max_position_size` | 20% | Maximum portfolio fraction in any single position |
| `max_open_positions` | 10 | Maximum number of concurrent open positions |

## AI Signal Engine

### Model Version Pinning

The engine uses `claude-sonnet-4-5-20250929`, pinned in `app/ai_engine/engine.py`:

```python
CLAUDE_MODEL = "claude-sonnet-4-5-20250929"
```

**Why pin the full dated version instead of a model alias?** Aliases such as `claude-sonnet-4-5` can be silently rerouted to a different snapshot. Pinning the full date-suffixed ID guarantees:

1. **Reproducibility** — every deployment runs against exactly the same model weights.
2. **Controlled upgrades** — a model change requires an explicit code edit, code review, and a new CI/CD deployment cycle.
3. **Structured-output stability** — `client.messages.parse()` with `response_format=SignalSchema` is an Anthropic beta feature (`betas=["prompt-caching-2024-07-31"]`). Beta surface areas can change across model snapshots; pinning prevents silent schema regressions.

**Monitoring the structured-outputs beta changelog:**

- Track the [Anthropic Python SDK releases](https://github.com/anthropic-ai/anthropic-sdk-python/releases) for changes to `messages.parse()`, the `response_format` parameter, or the `betas` list.
- After any `uv update anthropic`, verify that `client.messages.parse()` still returns a non-null `parsed` field for `SignalSchema`. When this check fails, the engine logs `Signal skipped | reason=parse_error` at `ERROR` level to Cloud Logging.
- When upgrading to a new Claude snapshot, update `CLAUDE_MODEL` in `app/ai_engine/engine.py`, test locally with `uv run uvicorn app.main:app`, confirm a signal can be generated end-to-end via `POST /api/v1/signals/generate`, and then deploy through the normal CI/CD pipeline.

### Prompt Caching

The system prompt (approximately 250 lines of analytical framework text) is marked `cache_control: {"type": "ephemeral"}`. Anthropic caches these tokens for a 5-minute window:

- **First call in a window** — `cache_creation_input_tokens > 0` (tokens written to cache, billed at normal input rate).
- **Subsequent calls within the window** — `cache_read_input_tokens > 0` (tokens read from cache at approximately 10% of the normal input cost).

The engine logs `cache_source=cache_hit|cache_write|no_cache` for every signal call. During an auto-trading pipeline run over multiple symbols in a single scheduler invocation, every symbol after the first should see a `cache_hit`. Monitor cache efficiency by filtering Cloud Logging for `Signal generated` INFO entries and inspecting the `cache_source` field.

## Brokerage Adapter

### PaperBroker (default, `BROKER_TYPE=paper`)

`PaperBroker` simulates market-order fills using live quotes from `MarketDataService`. All operations persist to PostgreSQL:

- **BUY**: deducts cash at the current quoted price, creates or updates the position with a weighted-average cost basis.
- **SELL**: credits cash at the current quoted price, reduces or closes the position.

No real money is involved. The paper portfolio is fully isolated per `Portfolio` ORM row, so multiple portfolios can coexist.

### Swapping to a Real Broker

The brokerage abstraction is defined in `app/brokerage/base.py`. To integrate a live broker:

1. **Implement `BrokerBase`** — create `app/brokerage/<name>_broker.py` and implement all five abstract methods:

   ```python
   from app.brokerage.base import BrokerBase

   class AlpacaBroker(BrokerBase):
       async def place_order(self, symbol, qty, side, order_type): ...
       async def get_positions(self): ...
       async def get_balance(self): ...
       async def get_trade_history(self, page, page_size): ...
       async def get_order_status(self, order_id): ...
   ```

2. **Wire up broker selection** — in `app/api/routes/brokerage.py`, update the broker factory to instantiate your new class when `BROKER_TYPE == "<name>"`.

3. **Add required secrets** — store the broker API key and secret in Secret Manager (see [Secret Manager Provisioning](#secret-manager--provisioning-secrets) below). The `ALPACA_API_KEY`, `ALPACA_SECRET_KEY`, and `ALPACA_BASE_URL` settings are already present in `app/config.py` for Alpaca.

4. **Update the deployment** — set `BROKER_TYPE=<name>` in the Cloud Run environment via `gcloud run services update --update-env-vars`.

The `RealBrokerStub` in `app/brokerage/real_broker_stub.py` raises `NotImplementedError` on all methods. This causes fast, visible failures if `BROKER_TYPE` is set to a non-`paper` value before a real implementation is wired in.

## Deployment

### Prerequisites

1. GCP project with billing enabled.
2. Enabled APIs: Cloud Run, Cloud Build, Artifact Registry, Secret Manager, Cloud Scheduler, Cloud SQL Admin.
3. A Cloud SQL for PostgreSQL instance and a Cloud Memorystore Redis instance, both on a shared VPC. The backend Cloud Run service connects to Cloud SQL via the Cloud SQL Auth Proxy sidecar (configured in the Cloud Run service's `--add-cloudsql-instances` flag and connection via Unix socket).

### Artifact Registry Repository

Create the Docker repository once, before the first build:

```bash
gcloud artifacts repositories create trading-platform \
  --repository-format=docker \
  --location=us-central1 \
  --project="${PROJECT_ID}"
```

### Secret Manager — Provisioning Secrets

Create all four secrets before the first Cloud Build deployment. Pipe credentials directly into `gcloud secrets create` so they never touch a file on disk.

```bash
# Anthropic API key — required for signal generation
echo -n "sk-ant-..." | gcloud secrets create anthropic-api-key \
  --data-file=- --replication-policy=automatic --project="${PROJECT_ID}"

# Alpha Vantage market data key
echo -n "<alpha-vantage-key>" | gcloud secrets create alpha-vantage-api-key \
  --data-file=- --replication-policy=automatic --project="${PROJECT_ID}"

# Finnhub market data key
echo -n "<finnhub-key>" | gcloud secrets create finnhub-api-key \
  --data-file=- --replication-policy=automatic --project="${PROJECT_ID}"

# Scheduler secret — created automatically by infra/cloud-scheduler.sh.
# To create it manually with a cryptographically random token:
python3 -c 'import secrets; print(secrets.token_urlsafe(48))' | \
  gcloud secrets create trading-scheduler-secret \
  --data-file=- --replication-policy=automatic --project="${PROJECT_ID}"
```

Grant the Cloud Run compute service account read access to each secret:

```bash
SA="$(gcloud projects describe "${PROJECT_ID}" \
  --format='value(projectNumber)')-compute@developer.gserviceaccount.com"

for secret in anthropic-api-key alpha-vantage-api-key finnhub-api-key trading-scheduler-secret; do
  gcloud secrets add-iam-policy-binding "${secret}" \
    --member="serviceAccount:${SA}" \
    --role="roles/secretmanager.secretAccessor" \
    --project="${PROJECT_ID}"
done
```

To rotate a secret at any time:

```bash
echo -n "<new-value>" | gcloud secrets versions add <secret-name> --data-file=-
# Cloud Run automatically picks up the latest version on the next deployment
# (or force a new revision: gcloud run services update trading-backend --region=us-central1)
```

### Cloud Build / Cloud Run Deployment

Push to the trigger branch to start an automated deployment. `cloudbuild.yaml` will:

1. Build the Docker image tagged with `$SHORT_SHA`.
2. Push to `${_REGION}-docker.pkg.dev/${PROJECT_ID}/trading-platform/trading-backend:${SHORT_SHA}`.
3. Deploy to the `trading-backend` Cloud Run service in `${_REGION}` with Secret Manager secrets injected as environment variables (`--set-secrets`).

Default substitution values (override in Cloud Build trigger settings or via `--substitutions`):

| Variable | Default |
|---|---|
| `_REGION` | `us-central1` |
| `_REPO` | `trading-platform` |
| `_SERVICE` | `trading-backend` |

**Manual trigger** (without a connected trigger branch):

```bash
gcloud builds submit . \
  --config=cloudbuild.yaml \
  --project="${PROJECT_ID}" \
  --substitutions="_REGION=us-central1,_REPO=trading-platform,_SERVICE=trading-backend"
```

After the first deployment, set the remaining environment variables that are not managed via Secret Manager:

```bash
gcloud run services update trading-backend \
  --update-env-vars="DATABASE_URL=postgresql+asyncpg://user:pw@/db?host=/cloudsql/PROJECT:REGION:INSTANCE" \
  --update-env-vars="REDIS_URL=redis://<memorystore-ip>:6379/0" \
  --update-env-vars="CORS_ORIGINS=https://trading-frontend-xxx-uc.a.run.app" \
  --region=us-central1 \
  --project="${PROJECT_ID}"
```

The Cloud Run service is deployed with `--no-allow-unauthenticated`. All inbound traffic requires a valid Google-signed OIDC token (Cloud Scheduler) or a direct request with appropriate IAM credentials. The `/health` endpoint can be made publicly accessible via Cloud Run's ingress settings if needed for external uptime monitoring.

### Cloud Scheduler Setup

The `infra/cloud-scheduler.sh` script provisions everything needed to trigger the auto-trading pipeline:

```bash
export PROJECT_ID=your-gcp-project-id
export REGION=us-central1
export BACKEND_URL=https://trading-backend-<hash>-uc.a.run.app
bash infra/cloud-scheduler.sh
```

The script:

1. Creates the `trading-scheduler-sa` service account (idempotent).
2. Grants `roles/run.invoker` on the `trading-backend` Cloud Run service to that account.
3. Creates (or reuses) the `trading-scheduler-secret` Secret Manager secret with a randomly generated 48-byte URL-safe token.
4. Creates or updates the Cloud Scheduler job targeting `POST /api/v1/auto-trading/run`.

**Default cron schedule**: `*/5 14-20 * * 1-5` (every 5 minutes, 14:00–20:59 UTC, Monday–Friday — covers NYSE market hours plus a 30-minute buffer). Override via the `CRON_SCHEDULE` environment variable before running the script.

#### Authentication Flow

The `/run` endpoint uses a two-layer auth model:

1. **Cloud Run IAM** (`--no-allow-unauthenticated`): Cloud Scheduler attaches a Google-signed OIDC token in the `Authorization: Bearer <oidc_token>` header. Cloud Run validates this at the infrastructure level before the request reaches the application — only `trading-scheduler-sa` passes.

2. **Application-level shared secret**: The scheduler job sends `X-Scheduler-Secret: <token>` (a distinct custom header, deliberately separate from `Authorization` to avoid collision with the OIDC token). The backend validates this against `SCHEDULER_SECRET` using constant-time comparison (`hmac.compare_digest`). This second factor remains effective even if the Cloud Run IAM policy is ever relaxed.

To manually trigger a test run:

```bash
gcloud scheduler jobs run auto-trading-trigger \
  --location=us-central1 \
  --project="${PROJECT_ID}"
```

To rotate the scheduler secret:

```bash
python3 -c 'import secrets; print(secrets.token_urlsafe(48))' | \
  gcloud secrets versions add trading-scheduler-secret --data-file=-
# Re-run the provisioning script to update the job header with the new value.
bash infra/cloud-scheduler.sh
```

To monitor auto-trading pipeline runs in Cloud Logging:

```bash
gcloud logging read \
  'resource.type=cloud_run_revision AND resource.labels.service_name=trading-backend' \
  --limit=50 \
  --project="${PROJECT_ID}"
```
