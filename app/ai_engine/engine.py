"""AI Signal Engine — Claude Sonnet 4.5 structured-output trading signals.

Each call to :meth:`AISignalEngine.generate_signal` fetches a market snapshot,
submits it to Claude via ``client.messages.parse()`` with grammar-constrained
structured outputs, and persists the result to the ``ai_signals`` table.

The system prompt is cached via Anthropic's prompt-caching beta: the first call
within a cache window writes the prompt tokens; subsequent calls within that
window read them from cache, dramatically reducing input token costs when
generating signals for multiple symbols in the same session.

Retry and resilience
--------------------
Transient Anthropic errors (rate limit, timeout, connection failure, 500s) are
retried with exponential backoff using :func:`app.utils.retry.retry_sync`
inside the thread-pool worker.  Each failure mode is also logged as a distinct
structured entry so Cloud Run operators can differentiate:

  * ``reason=rate_limit``    — 429 from Anthropic API.
  * ``reason=timeout``       — Request timed out before completion.
  * ``reason=api_error``     — Other non-retryable Anthropic API error.
  * ``reason=parse_error``   — Claude returned a non-null stop but ``parsed``
                               was ``None`` (grammar-constrained output failed).

When signal generation fails for a symbol the exception is re-raised so the
caller (``POST /signals/generate`` route or ``AutoTradingService._process_symbol``)
can skip that symbol gracefully and continue with the rest of the pipeline.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from typing import Any

import anthropic
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai_engine.schemas import SignalSchema
from app.config import get_settings
from app.db.models.ai_signal import AISignal
from app.db.models.enums import SignalAction
from app.market_data.schemas import MarketSnapshotOut
from app.utils.retry import retry_sync

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

CLAUDE_MODEL = "claude-sonnet-4-5-20250929"

# Signals expire 24 h after generation — stale signals should not drive trades.
SIGNAL_TTL_HOURS = 24

# ---------------------------------------------------------------------------
# System prompt — stable, reusable, cached across all symbol calls
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """\
You are an expert quantitative trading signal analyst with deep knowledge of \
technical analysis, market microstructure, and news-driven price dynamics.

Your sole responsibility is to evaluate the structured market data provided for \
a single equity symbol and produce a precise, schema-validated trading signal: \
BUY, SELL, or HOLD — together with a calibrated confidence score and a concise \
rationale grounded in the numbers supplied.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
ANALYTICAL FRAMEWORK
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

## 1. Moving Averages — Trend Identification

Simple Moving Average (SMA-20):
  The 20-period simple moving average smooths short-term price noise.
  • Price well above SMA-20: short-term uptrend, potential momentum continuation.
  • Price well below SMA-20: short-term downtrend, potential continuation or mean-reversion.
  • Price near SMA-20: indecision; look to other signals for direction.

Exponential Moving Average (EMA-20):
  Weights recent bars more heavily than SMA, making it more responsive to new data.
  • Rising EMA-20 with price above: bullish momentum accelerating.
  • Falling EMA-20 with price below: bearish momentum accelerating.
  • When EMA-20 > SMA-20: short-term momentum leads the broader average — bullish bias.
  • When EMA-20 < SMA-20: short-term momentum lags — bearish bias.

## 2. RSI-14 — Momentum and Overbought/Oversold

The Relative Strength Index ranges from 0 to 100.
  • RSI > 70: overbought — risk of reversal or consolidation; temper bullish signals.
  • RSI < 30: oversold — risk of bounce; temper bearish signals.
  • RSI 50–70: positive momentum, room to run higher.
  • RSI 30–50: negative momentum, potential to fall further.
  • RSI near 50 with flat trajectory: neutral momentum; insufficient directional signal alone.

## 3. MACD — Crossovers and Divergence

MACD = EMA(12) – EMA(26). Signal line = EMA(9) of MACD. Histogram = MACD – Signal.
  • MACD above signal line (histogram > 0): bullish; larger histogram = stronger momentum.
  • MACD below signal line (histogram < 0): bearish; more negative = stronger momentum.
  • MACD rising toward zero from negative: bearish momentum fading; early recovery signal.
  • MACD falling toward zero from positive: bullish momentum fading; caution warranted.
  • Large histogram spike followed by contraction: momentum exhaustion; watch for reversal.

## 4. Bollinger Bands — Volatility Context

Upper band = SMA-20 + 2σ. Lower band = SMA-20 – 2σ. Middle band = SMA-20.
  • Price at or above upper band: volatility expansion, possible overbought — confirm with RSI.
  • Price at or below lower band: volatility expansion, possible oversold — confirm with MACD.
  • Price squeezing toward middle band from below: potential breakout setup.
  • Narrow bands (upper ≈ lower relative to price): low-volatility coil; breakout imminent.
  • Price bouncing off middle band upward: trend continuation signal in an uptrend.

## 5. News Sentiment — External Catalysts

Sentiment score spans –1.0 (extremely bearish) to +1.0 (extremely bullish).
Labels: Bearish | Somewhat-Bearish | Neutral | Somewhat-Bullish | Bullish.
  • score > 0.25 with Bullish/Somewhat-Bullish label: positive catalyst supports longs.
  • score < –0.25 with Bearish/Somewhat-Bearish label: negative catalyst supports shorts.
  • score near 0.0 or label Neutral: sentiment is not a directional factor.
  • news_count = 0: no sentiment data — do not treat absence as neutral; reduce confidence.
  • news_count ≥ 5 with consistent label: high-confidence catalyst confirmation.
  • Conflicting sentiment (high absolute score but low news_count): treat with suspicion.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
SIGNAL DECISION RULES
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

BUY — favorable entry with positive risk/reward:
  ✔ Price above SMA-20 and EMA-20 (or both trending upward).
  ✔ RSI between 40 and 68 — momentum positive but not exhausted.
  ✔ MACD above signal line, or histogram expanding positively.
  ✔ Price below upper Bollinger band (not in overbought squeeze).
  ✔ Sentiment score ≥ 0.0 (neutral-to-bullish).
  Partial alignment (3 of 5 signals): BUY with reduced confidence (0.4–0.6).

SELL — unfavorable conditions; existing holders should exit:
  ✔ Price below SMA-20 and EMA-20 (or both trending downward).
  ✔ RSI above 70 (overbought) or falling below 50 from higher levels.
  ✔ MACD below signal line, or histogram expanding negatively.
  ✔ Price at or above upper Bollinger band with declining momentum.
  ✔ Sentiment score ≤ 0.0 (neutral-to-bearish).
  Partial alignment (3 of 5 signals): SELL with reduced confidence (0.4–0.6).

HOLD — insufficient evidence to act; preserve current position:
  • Mixed signals with no clear majority direction.
  • RSI in 45–55 range with flat moving averages.
  • MACD near zero with minimal histogram.
  • Sentiment near 0 or news_count = 0.
  • Multiple indicator fields missing/null, limiting analytical certainty.
  Default to HOLD when uncertain; the cost of inaction is lower than a wrong trade.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
CONFIDENCE CALIBRATION
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

0.85–1.00  All five signal classes align strongly; sentiment confirms direction.
0.65–0.84  Four of five classes align; one diverges mildly.
0.45–0.64  Three of five align; two diverge or are missing.
0.25–0.44  Two or fewer align; high uncertainty — lean toward HOLD.
0.00–0.24  No reliable alignment or critical data missing — always HOLD.

Penalise confidence when:
  • Multiple indicator fields are null/unavailable (–0.10 per missing class).
  • news_count = 0 (–0.10).
  • RSI at extreme (> 75 or < 25) — reversal risk undermines trend signals (–0.10).
  • Bollinger bands are unusually narrow relative to price (potential false signal).

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
OUTPUT REQUIREMENTS
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Produce exactly three fields:

  signal     : One of the literals "BUY", "SELL", or "HOLD" — nothing else.
  confidence : A float in [0.0, 1.0] rounded to four decimal places.
  rationale  : 2–5 sentences referencing specific numeric indicator values from
               the data provided. Do not invent data not present in the input.
               Mention which indicators supported the signal and which (if any)
               diverged.

Never fabricate values. If a field is null, say so in the rationale and factor
it into confidence reduction. Ground every claim in the numbers supplied.\
"""


# ---------------------------------------------------------------------------
# Helper — format snapshot as a structured user message
# ---------------------------------------------------------------------------


def _fmt(value: float | None, decimals: int = 4) -> str:
    """Format an optional float as a fixed-decimal string or 'n/a'."""
    if value is None:
        return "n/a"
    return f"{value:.{decimals}f}"


def _build_user_message(snapshot: MarketSnapshotOut) -> str:
    """Render a MarketSnapshotOut as a structured text block for Claude."""
    ind = snapshot.indicators
    sent = snapshot.sentiment

    price = snapshot.price

    # Compute percentage distance from moving averages when available.
    sma_pct = (
        f"{((price - ind.sma_20) / ind.sma_20) * 100:+.2f}%"
        if ind.sma_20
        else "n/a"
    )
    ema_pct = (
        f"{((price - ind.ema_20) / ind.ema_20) * 100:+.2f}%"
        if ind.ema_20
        else "n/a"
    )

    # Bollinger band width and price position as % of band range.
    bb_position_str = "n/a"
    if ind.bb_upper is not None and ind.bb_lower is not None and ind.bb_upper != ind.bb_lower:
        band_range = ind.bb_upper - ind.bb_lower
        bb_position = ((price - ind.bb_lower) / band_range) * 100
        bb_position_str = f"{bb_position:.1f}% (0%=lower band, 100%=upper band)"

    return (
        f"Generate a trading signal for: {snapshot.symbol}\n"
        f"\n"
        f"Snapshot captured at: {snapshot.captured_at.isoformat()}\n"
        f"Current price:        ${price:.4f}\n"
        f"\n"
        f"## Technical Indicators (latest bar values)\n"
        f"  SMA-20:              {_fmt(ind.sma_20)}  (price vs SMA: {sma_pct})\n"
        f"  EMA-20:              {_fmt(ind.ema_20)}  (price vs EMA: {ema_pct})\n"
        f"  RSI-14:              {_fmt(ind.rsi_14, 2)}\n"
        f"  MACD value:          {_fmt(ind.macd_value)}\n"
        f"  MACD signal:         {_fmt(ind.macd_signal)}\n"
        f"  MACD histogram:      {_fmt(ind.macd_histogram)}\n"
        f"  Bollinger upper:     {_fmt(ind.bb_upper)}\n"
        f"  Bollinger middle:    {_fmt(ind.bb_middle)}\n"
        f"  Bollinger lower:     {_fmt(ind.bb_lower)}\n"
        f"  Price in BB range:   {bb_position_str}\n"
        f"\n"
        f"## News Sentiment\n"
        f"  Score:               {_fmt(sent.score, 4) if sent.score is not None else 'n/a'}\n"
        f"  Label:               {sent.label or 'n/a'}\n"
        f"  Articles analysed:   {sent.news_count}\n"
    )


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class AISignalEngine:
    """Generates schema-validated trading signals via Claude Sonnet 4.5.

    The Anthropic client is synchronous; calls are dispatched to a thread-pool
    via :func:`asyncio.to_thread` so the FastAPI event-loop is never blocked.

    A single engine instance should be shared across requests (see
    :func:`get_engine`).  The ``Anthropic`` client is thread-safe.

    Retry behaviour
    ---------------
    Transient Anthropic errors (rate limit, timeout, connection error, 5xx) are
    retried inside the thread-pool worker up to ``RETRY_MAX_ATTEMPTS`` times
    with exponential backoff.  Each retry emits a structured WARNING log entry.

    After all retries are exhausted, :meth:`generate_signal` logs a structured
    ERROR entry that distinguishes the failure reason and re-raises so the
    caller can skip this symbol without crashing the pipeline.
    """

    def __init__(self, api_key: str) -> None:
        self._client = anthropic.Anthropic(api_key=api_key)

    # ------------------------------------------------------------------
    # Public async interface
    # ------------------------------------------------------------------

    async def generate_signal(
        self, snapshot: MarketSnapshotOut, db: AsyncSession
    ) -> AISignal:
        """Generate a signal for *snapshot*, persist it, and return the ORM row.

        Logs a structured entry for each Anthropic failure mode and re-raises
        so the caller can skip this symbol gracefully:
          - anthropic.RateLimitError  → reason=rate_limit
          - anthropic.APITimeoutError → reason=timeout
          - ValueError (parse=None)   → reason=parse_error
          - other anthropic.APIError  → reason=api_error

        When the snapshot was built from stale market data a WARNING is emitted
        before the Claude call so operators can correlate data quality with
        signal quality.
        """
        if snapshot.is_stale:
            logger.warning(
                "Signal generation using stale market data | symbol=%s",
                snapshot.symbol,
            )

        try:
            parsed, usage_info = await asyncio.to_thread(self._call_claude, snapshot)
        except anthropic.RateLimitError as exc:
            logger.error(
                "Signal skipped | symbol=%s reason=rate_limit error=%s",
                snapshot.symbol,
                exc,
            )
            raise
        except anthropic.APITimeoutError as exc:
            logger.error(
                "Signal skipped | symbol=%s reason=timeout error=%s",
                snapshot.symbol,
                exc,
            )
            raise
        except ValueError as exc:
            logger.error(
                "Signal skipped | symbol=%s reason=parse_error error=%s",
                snapshot.symbol,
                exc,
            )
            raise
        except anthropic.APIError as exc:
            logger.error(
                "Signal skipped | symbol=%s reason=api_error error=%s",
                snapshot.symbol,
                exc,
            )
            raise

        self._log_cache_usage(snapshot.symbol, usage_info)

        orm_signal = await self._persist(snapshot, parsed, db)
        return orm_signal

    async def get_latest_for_symbol(
        self, symbol: str, db: AsyncSession
    ) -> AISignal | None:
        """Return the most-recent persisted signal for *symbol*, or None."""
        result = await db.execute(
            select(AISignal)
            .where(AISignal.symbol == symbol.upper())
            .order_by(desc(AISignal.generated_at))
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def get_latest_all(
        self, symbols: list[str], db: AsyncSession
    ) -> list[AISignal]:
        """Return the most-recent signal for each symbol in *symbols*.

        Symbols with no persisted signals are silently omitted from the result.
        """
        if not symbols:
            return []

        upper_symbols = [s.upper() for s in symbols]

        # Subquery: find the max generated_at per symbol.
        subq = (
            select(
                AISignal.symbol,
                func.max(AISignal.generated_at).label("max_ts"),
            )
            .where(AISignal.symbol.in_(upper_symbols))
            .group_by(AISignal.symbol)
            .subquery()
        )

        result = await db.execute(
            select(AISignal)
            .join(
                subq,
                (AISignal.symbol == subq.c.symbol)
                & (AISignal.generated_at == subq.c.max_ts),
            )
            .order_by(desc(AISignal.generated_at))
        )
        return list(result.scalars().all())

    # ------------------------------------------------------------------
    # Private sync helper — runs in thread pool
    # ------------------------------------------------------------------

    def _call_claude(
        self, snapshot: MarketSnapshotOut
    ) -> tuple[SignalSchema, dict[str, Any]]:
        """Synchronous Anthropic API call with retry — safe to run via asyncio.to_thread.

        Transient errors (rate limit, timeout, connection failure, 5xx) are
        retried with exponential backoff.  Non-transient errors (bad request,
        auth) and parse failures propagate immediately.

        Returns the parsed :class:`SignalSchema` and a dict of cache-usage
        fields extracted from the response ``usage`` object.
        """
        settings = get_settings()
        user_message = _build_user_message(snapshot)

        def _once() -> tuple[SignalSchema, dict[str, Any]]:
            # Build the tool definition manually from the Pydantic schema.
            # This avoids messages.parse() altogether so the code is compatible
            # with any anthropic SDK version that supports tool use — no reliance
            # on response_format, betas, or Pydantic-model auto-conversion which
            # were added in later SDK releases.
            tool_def: dict[str, Any] = {
                "name": "generate_signal",
                "description": (
                    "Generate a structured trading signal from the provided market data."
                ),
                "input_schema": SignalSchema.model_json_schema(),
            }

            response = self._client.messages.create(
                model=CLAUDE_MODEL,
                max_tokens=512,
                # System prompt with cache_control so repeated calls within a
                # cache window skip re-tokenising the large prompt.
                system=[
                    {
                        "type": "text",
                        "text": SYSTEM_PROMPT,
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
                messages=[{"role": "user", "content": user_message}],
                tools=[tool_def],
                # Force the model to always call the tool so we always get
                # a structured JSON response.
                tool_choice={"type": "any"},
            )

            # Extract the tool_use content block produced by the model.
            tool_use_block = next(
                (block for block in response.content if block.type == "tool_use"),
                None,
            )
            if tool_use_block is None:
                raise ValueError(
                    f"Claude returned no structured output for {snapshot.symbol}; "
                    f"stop_reason={response.stop_reason}"
                )

            # Validate the raw dict against SignalSchema.
            parsed = SignalSchema.model_validate(tool_use_block.input)

            usage = response.usage
            usage_info: dict[str, Any] = {
                "input_tokens": getattr(usage, "input_tokens", 0),
                "output_tokens": getattr(usage, "output_tokens", 0),
                "cache_creation_input_tokens": getattr(
                    usage, "cache_creation_input_tokens", 0
                ),
                "cache_read_input_tokens": getattr(
                    usage, "cache_read_input_tokens", 0
                ),
            }
            return parsed, usage_info

        return retry_sync(
            _once,
            max_attempts=settings.RETRY_MAX_ATTEMPTS,
            base_delay=settings.RETRY_BASE_DELAY_S,
            max_delay=settings.RETRY_MAX_DELAY_S,
            label=f"anthropic.signal.{snapshot.symbol}",
        )

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _log_cache_usage(symbol: str, usage_info: dict[str, Any]) -> None:
        """Emit a structured INFO log with token and cache-efficiency metrics."""
        cache_created = usage_info.get("cache_creation_input_tokens", 0) or 0
        cache_read = usage_info.get("cache_read_input_tokens", 0) or 0
        if cache_read > 0:
            source = "cache_hit"
        elif cache_created > 0:
            source = "cache_write"
        else:
            source = "no_cache"

        logger.info(
            "Signal generated | symbol=%s model=%s "
            "input_tokens=%s output_tokens=%s "
            "cache_creation=%s cache_read=%s cache_source=%s",
            symbol,
            CLAUDE_MODEL,
            usage_info.get("input_tokens", 0),
            usage_info.get("output_tokens", 0),
            cache_created,
            cache_read,
            source,
        )

    @staticmethod
    async def _persist(
        snapshot: MarketSnapshotOut,
        parsed: SignalSchema,
        db: AsyncSession,
    ) -> AISignal:
        """Write the signal to the database and return the refreshed ORM row."""
        now = datetime.now(tz=UTC)

        orm_signal = AISignal(
            symbol=snapshot.symbol.upper(),
            action=SignalAction(parsed.signal),
            confidence=Decimal(str(round(parsed.confidence, 4))),
            rationale=parsed.rationale,
            price_at_signal=Decimal(str(snapshot.price)),
            model_id=CLAUDE_MODEL,
            generated_at=now,
            expires_at=now + timedelta(hours=SIGNAL_TTL_HOURS),
        )
        db.add(orm_signal)
        await db.commit()
        await db.refresh(orm_signal)

        logger.info(
            "Signal persisted | id=%s symbol=%s action=%s confidence=%.4f",
            orm_signal.id,
            orm_signal.symbol,
            orm_signal.action.value,
            float(orm_signal.confidence),
        )
        return orm_signal


# ---------------------------------------------------------------------------
# Dependency factory — singleton engine shared across requests
# ---------------------------------------------------------------------------


@lru_cache(maxsize=1)
def _create_engine() -> AISignalEngine:
    settings = get_settings()
    return AISignalEngine(api_key=settings.ANTHROPIC_API_KEY)


def get_engine() -> AISignalEngine:
    """FastAPI dependency that returns the shared :class:`AISignalEngine` instance."""
    return _create_engine()
