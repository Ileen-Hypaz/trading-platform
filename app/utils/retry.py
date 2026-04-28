"""Shared retry utility — exponential backoff with full jitter.

All external API clients (Alpha Vantage, Finnhub, Anthropic) use
:func:`retry_async` / :func:`retry_sync` to wrap individual network calls
with configurable retry budgets.  Each attempt emits a structured log entry
compatible with Cloud Run's log ingestion.

Transient detection covers:
  * ``httpx`` network and HTTP-status errors (429, 500, 502, 503, 504).
  * Anthropic SDK errors: RateLimitError, APITimeoutError,
    InternalServerError, APIConnectionError.

Non-transient errors (e.g. ValueError, 400 Bad Request, Alpha Vantage
``RateLimitError`` / ``Error Message`` responses) propagate immediately
without consuming retry budget.

Retry-After header
------------------
When the upstream server includes a ``Retry-After`` header (numeric seconds),
that value is used as the sleep duration for that retry instead of the
computed backoff.  This is most relevant for Anthropic 429 responses.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable

import httpx

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _jitter(value: float, *, factor: float = 0.25) -> float:
    """Apply ±*factor* uniform random jitter to *value*."""
    return value * (1.0 + random.uniform(-factor, factor))


def _retry_after_seconds(exc: Exception) -> float | None:
    """Extract a ``Retry-After`` delay (seconds) from an HTTP exception.

    Returns ``None`` when no header is present or it cannot be parsed.
    """
    response = getattr(exc, "response", None)
    if response is None:
        return None
    headers = getattr(response, "headers", {})
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if raw is None:
        return None
    try:
        return float(raw)
    except (ValueError, TypeError):
        return None


def _is_transient(exc: Exception) -> bool:
    """Return ``True`` for exceptions that are worth retrying.

    Covers transient network failures and well-known retryable HTTP status
    codes.  Non-transient exceptions (bad requests, auth failures, custom
    application-level errors) return ``False`` so they propagate immediately.
    """
    # httpx network-level failures.
    if isinstance(exc, (httpx.TimeoutException, httpx.ConnectError, httpx.RemoteProtocolError)):
        return True
    # httpx HTTP-status errors — retry only on rate-limit and server errors.
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in {429, 500, 502, 503, 504}

    # Anthropic SDK errors — import lazily to avoid hard coupling if not used.
    try:
        import anthropic  # type: ignore[import-untyped]

        if isinstance(
            exc,
            (
                anthropic.RateLimitError,
                anthropic.APITimeoutError,
                anthropic.InternalServerError,
                anthropic.APIConnectionError,
            ),
        ):
            return True
    except ImportError:
        pass

    return False


# ---------------------------------------------------------------------------
# Async retry
# ---------------------------------------------------------------------------


async def retry_async[T](
    fn: Callable[[], Awaitable[T]],
    *,
    max_attempts: int,
    base_delay: float,
    max_delay: float,
    label: str = "call",
) -> T:
    """Invoke *fn()* up to *max_attempts* times with exponential backoff + jitter.

    Each transient failure is logged at WARNING with attempt counter and
    computed delay.  When all attempts are exhausted the final exception is
    logged at ERROR and re-raised.

    Non-transient exceptions are re-raised immediately without retry.

    Args:
        fn: Zero-argument async callable to invoke.
        max_attempts: Maximum number of attempts (≥ 1, includes the first call).
        base_delay: Initial retry delay in seconds before jitter.
        max_delay: Upper bound on the delay (before jitter) for any attempt.
        label: Human-readable identifier included in every log entry.

    Returns:
        The return value of the first successful *fn()* call.

    Raises:
        The last exception when *max_attempts* are exhausted.
    """
    last_exc: Exception | None = None

    for attempt in range(1, max_attempts + 1):
        try:
            return await fn()
        except Exception as exc:
            last_exc = exc

            if not _is_transient(exc):
                raise

            if attempt == max_attempts:
                break

            # Respect an explicit Retry-After header when present.
            delay = _retry_after_seconds(exc)
            if delay is None:
                raw_delay = min(base_delay * (2 ** (attempt - 1)), max_delay)
                delay = _jitter(raw_delay)

            logger.warning(
                "Transient failure | label=%s attempt=%d/%d "
                "error=%s delay=%.2fs",
                label,
                attempt,
                max_attempts,
                type(exc).__name__,
                delay,
            )
            await asyncio.sleep(delay)

    logger.error(
        "All retry attempts exhausted | label=%s attempts=%d "
        "final_error=%s: %s",
        label,
        max_attempts,
        type(last_exc).__name__,
        last_exc,
    )
    raise last_exc  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Synchronous retry (for thread-pool workers, e.g. Anthropic SDK calls)
# ---------------------------------------------------------------------------


def retry_sync[T](
    fn: Callable[[], T],
    *,
    max_attempts: int,
    base_delay: float,
    max_delay: float,
    label: str = "call",
) -> T:
    """Synchronous counterpart of :func:`retry_async`.

    Intended for use inside ``asyncio.to_thread`` workers where ``await``
    is unavailable.  Uses :func:`time.sleep` which is safe in a thread-pool
    context and does not block the event loop.
    """
    last_exc: Exception | None = None

    for attempt in range(1, max_attempts + 1):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc

            if not _is_transient(exc):
                raise

            if attempt == max_attempts:
                break

            delay = _retry_after_seconds(exc)
            if delay is None:
                raw_delay = min(base_delay * (2 ** (attempt - 1)), max_delay)
                delay = _jitter(raw_delay)

            logger.warning(
                "Transient failure | label=%s attempt=%d/%d "
                "error=%s delay=%.2fs",
                label,
                attempt,
                max_attempts,
                type(exc).__name__,
                delay,
            )
            time.sleep(delay)

    logger.error(
        "All retry attempts exhausted | label=%s attempts=%d "
        "final_error=%s: %s",
        label,
        max_attempts,
        type(last_exc).__name__,
        last_exc,
    )
    raise last_exc  # type: ignore[misc]
