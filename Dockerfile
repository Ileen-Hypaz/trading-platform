FROM python:3.12-slim

# Install uv
RUN pip install uv --no-cache-dir

WORKDIR /app

# Copy dependency files
COPY pyproject.toml .
COPY uv.lock* ./

# Install dependencies (no dev deps)
RUN uv sync --no-dev --no-cache

# Copy application code
COPY app/ ./app/
COPY alembic/ ./alembic/
COPY alembic.ini .

# Non-root user for Cloud Run security
RUN addgroup --system appgroup && adduser --system --ingroup appgroup appuser
USER appuser

# Cloud Run uses PORT env var
ENV PORT=8080
EXPOSE 8080

CMD ["sh", "-c", "uv run uvicorn app.main:app --host 0.0.0.0 --port ${PORT}"]
