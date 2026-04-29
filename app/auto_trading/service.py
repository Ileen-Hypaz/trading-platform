"""Auto-trading execution service.

Implements the full scheduler-triggered pipeline:

  1. Check the Redis daily-loss pause flag — short-circuit if set.
  2. Check the DB enable/disable toggle — short-circuit if disabled.
  3. Acquire a Redis run lock for idempotency across duplicate Cloud Scheduler
     invocations or concurrent Cloud Run instances.
  4. Collect all target symbols (watchlist ∪ portfolio positions).
  5. For each symbol, apply hard pre-trade blocks (stale data, missing
     indicators, market hours, minimum confidence), then generate a fresh
     AI signal via Claude Sonnet 4.5.
  6. Route non-HOLD signals through the GuardrailEngine.
  7. Execute approved trades via PaperBroker.
  8. After each executed trade, recalculate the day's portfolio loss and set
     the Redis pause flag (with TTL aligned to 4 PM ET) if the daily_loss_cap
     is breached.
  9. Run stop-loss / take-profit checks on all open positions.
 10. Persist every decision to auto_trade_logs regardless of outcome.
 11. Return a structured AutoTradingRunResult summary.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

import redis.asyncio as aioredis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai_engine.engine import AISignalEngine
from app.auto_trading.schemas import AutoTradeActivityEntry, AutoTradingRunResult
from app.brokerage.paper_broker import PaperBroker
from app.config import get_settings
from app.db.models.auto_trade_log import AutoTradeLog
from app.db.models.auto_trade_settings import AUTO_TRADE_SETTINGS_ID, AutoTradeSettings
from app.db.models.enums import AutoTradeOutcome, SignalAction, TradeSide
from app.db.models.guardrail_config import GuardrailConfig
from app.db.models.portfolio import Portfolio
from app.db.models.position import Position
from app.db.models.watchlist import Watchlist
from app.guardrails.engine import RULE_DAILY_LOSS_CAP, RULE_MAX_RISK_PER_TRADE, GuardrailEngine
from app.guardrails.schemas import PortfolioState, PositionSnapshot, TradeProposal
from app.market_data.service import MarketDataService
from app.utils.correlation import set_correlation_id

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Redis key constants
# ---------------------------------------------------------------------------

REDIS_DAILY_LOSS_PAUSE_KEY = "auto_trade:daily_loss_paused"
REDIS_RUN_LOCK_KEY = "auto_trade:run_lock"
# Key template for the start-of-day portfolio value cache (one entry per ET date).
_REDIS_SOD_VALUE_KEY_TPL = "auto_trade:start_of_day_value:{date}"

# Run-lock TTL in seconds — must be longer than the expected pipeline duration.
_RUN_LOCK_TTL_SECONDS = 300

# Eastern Time zone for daily trading-day boundary.
_ET = ZoneInfo("America/New_York")

# Lua script for atomic compare-and-delete of the run lock.
# Returns 1 when the key was deleted (owned), 0 when the key was not held
# by this run (either missing or owned by a different run UUID).
_RELEASE_LOCK_LUA = """\
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("DEL", KEYS[1])
else
    return 0
end
"""


# ---------------------------------------------------------------------------
# Module-level helper — 4 PM ET TTL
# ---------------------------------------------------------------------------


def _seconds_until_4pm_et() -> int:
    """Return the number of seconds from *now* until 4 PM Eastern Time today.

    If the current ET time is already at or past 4 PM, the TTL is calculated
    to the *next* calendar day's 4 PM — this prevents the pause from expiring
    immediately when a daily-loss breach occurs in after-hours.

    Minimum returned value is 60 seconds to avoid a zero/negative TTL.
    """
    now_et = datetime.now(tz=_ET)
    market_close_today = now_et.replace(hour=16, minute=0, second=0, microsecond=0)
    if now_et >= market_close_today:
        market_close_today += timedelta(days=1)
    return max(60, int((market_close_today - now_et).total_seconds()))


# US Federal holidays (NYSE closed) — YYYY-MM-DD strings for quick lookup.
# Module-level constant so the frozenset is built once at import time.
# Covers 2024–2027; update annually by appending the next year's dates.
_US_MARKET_HOLIDAYS: frozenset[str] = frozenset({
    # 2024
    "2024-01-01", "2024-01-15", "2024-02-19", "2024-03-29",
    "2024-05-27", "2024-06-19", "2024-07-04", "2024-09-02",
    "2024-11-28", "2024-12-25",
    # 2025
    "2025-01-01", "2025-01-20", "2025-02-17", "2025-04-18",
    "2025-05-26", "2025-06-19", "2025-07-04", "2025-09-01",
    "2025-11-27", "2025-12-25",
    # 2026
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03",
    "2026-05-25", "2026-06-19", "2026-07-03", "2026-09-07",
    "2026-11-26", "2026-12-25",
    # 2027
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26",
    "2027-05-31", "2027-06-18", "2027-07-05", "2027-09-06",
    "2027-11-25", "2027-12-24",
})


def _is_market_open() -> bool:
    """Return True when the US equity market is currently open.

    Checks Mon–Fri, 09:30–16:00 Eastern Time against a hard-coded list of US
    federal holidays (2024–2027).  No external library dependency required.
    """
    now_et = datetime.now(tz=_ET)

    # Weekends
    if now_et.weekday() >= 5:
        return False

    # Market hours: 09:30 – 16:00 ET
    open_time = now_et.replace(hour=9, minute=30, second=0, microsecond=0)
    close_time = now_et.replace(hour=16, minute=0, second=0, microsecond=0)
    if not (open_time <= now_et < close_time):
        return False

    date_str = now_et.strftime("%Y-%m-%d")
    return date_str not in _US_MARKET_HOLIDAYS


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class AutoTradingService:
    """Orchestrates the auto-trading scheduler pipeline.

    Instantiate once per HTTP request (same scoping as AsyncSession).
    """

    def __init__(
        self,
        db: AsyncSession,
        redis: aioredis.Redis,  # type: ignore[type-arg]
        engine: AISignalEngine,
        broker: PaperBroker,
        market_service: MarketDataService,
    ) -> None:
        self._db = db
        self._redis = redis
        self._engine = engine
        self._broker = broker
        self._market = market_service
        # Stores the run UUID used as the lock value so _release_run_lock can
        # perform an atomic compare-and-delete via Lua.
        self._current_run_id: uuid.UUID | None = None

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    async def run(self) -> AutoTradingRunResult:
        """Execute the full auto-trading pipeline for the current scheduler tick."""
        run_id = uuid.uuid4()
        set_correlation_id(str(run_id))

        # Guard 1: Redis daily-loss pause flag
        if await self._is_paused():
            logger.info("Auto-trading skipped: daily-loss pause flag is active.")
            return AutoTradingRunResult(
                run_id=run_id,
                status="skipped_paused",
                daily_loss_paused=True,
            )

        # Guard 2: DB enable/disable toggle
        if not await self._is_enabled():
            logger.info("Auto-trading skipped: feature is disabled via settings.")
            return AutoTradingRunResult(run_id=run_id, status="skipped_disabled")

        # Guard 3: Idempotency lock — prevent overlapping runs from duplicate triggers
        if not await self._acquire_run_lock(run_id):
            logger.info("Auto-trading skipped: another run is already in progress.")
            return AutoTradingRunResult(run_id=run_id, status="skipped_already_running")

        try:
            result = await self._execute_pipeline(run_id)
        finally:
            await self._release_run_lock()

        return result

    # ------------------------------------------------------------------
    # Pipeline implementation
    # ------------------------------------------------------------------

    async def _execute_pipeline(self, run_id: uuid.UUID) -> AutoTradingRunResult:
        activity: list[AutoTradeActivityEntry] = []
        trades_executed = 0
        trades_blocked = 0
        trades_skipped = 0

        symbols = await self._get_all_symbols()
        if not symbols:
            logger.info("Auto-trading run %s: no symbols to process.", run_id)
            return AutoTradingRunResult(
                run_id=run_id,
                status="completed",
                symbols_processed=0,
                daily_loss_paused=await self._is_paused(),
            )

        portfolio = await self._get_or_create_portfolio()
        portfolio_state = await self._build_portfolio_state(portfolio)

        start_of_day_value = await self._get_or_init_start_of_day_value(
            portfolio_state.total_portfolio_value
        )
        portfolio_state = portfolio_state.model_copy(
            update={"start_of_day_value": start_of_day_value}
        )

        rules = await self._load_rules()

        for symbol in symbols:
            try:
                entry, outcome = await self._process_symbol(
                    run_id=run_id,
                    symbol=symbol,
                    portfolio=portfolio,
                    portfolio_state=portfolio_state,
                    rules=rules,
                )
            except Exception as exc:
                logger.error(
                    "Unexpected error processing symbol %s: %s", symbol, exc, exc_info=True
                )
                entry = await self._persist_log(
                    run_id=run_id,
                    portfolio_id=portfolio.id,
                    signal_id=None,
                    symbol=symbol,
                    action="UNKNOWN",
                    qty=None,
                    price=None,
                    outcome=AutoTradeOutcome.SKIPPED,
                    reason=f"Processing error: {str(exc)[:200]}",
                )
                outcome = AutoTradeOutcome.SKIPPED

            activity.append(entry)
            if outcome == AutoTradeOutcome.EXECUTED:
                trades_executed += 1
                portfolio_state = await self._build_portfolio_state(portfolio)
                portfolio_state = portfolio_state.model_copy(
                    update={"start_of_day_value": start_of_day_value}
                )
                if await self._check_and_set_daily_loss_pause(portfolio_state, rules):
                    logger.warning(
                        "Daily loss cap breached mid-run. Stopping after %d executed trade(s).",
                        trades_executed,
                    )
                    break
            elif outcome == AutoTradeOutcome.BLOCKED:
                trades_blocked += 1
            else:
                trades_skipped += 1

        sl_tp_entries = await self._run_sl_tp_checks(
            run_id=run_id, portfolio=portfolio, portfolio_state=portfolio_state
        )
        activity.extend(sl_tp_entries)
        trades_executed += len(sl_tp_entries)

        if trades_executed > 0:
            portfolio_state = await self._build_portfolio_state(portfolio)
            portfolio_state = portfolio_state.model_copy(
                update={"start_of_day_value": start_of_day_value}
            )
            await self._check_and_set_daily_loss_pause(portfolio_state, rules)

        return AutoTradingRunResult(
            run_id=run_id,
            status="completed",
            symbols_processed=len(symbols),
            trades_executed=trades_executed,
            trades_blocked=trades_blocked,
            trades_skipped=trades_skipped,
            daily_loss_paused=await self._is_paused(),
            activity=activity,
        )

    async def _process_symbol(
        self,
        run_id: uuid.UUID,
        symbol: str,
        portfolio: Portfolio,
        portfolio_state: PortfolioState,
        rules: dict[str, GuardrailConfig],
    ) -> tuple[AutoTradeActivityEntry, AutoTradeOutcome]:
        """Generate a signal for *symbol* and run the full evaluation pipeline.

        Applies hard blocks (in order) before calling Claude:
          1. Stale market data
          2. Insufficient indicator data
          3. Market closed (unless ALLOW_AFTER_HOURS_TRADING is set)

        After signal generation:
          4. Confidence below AI_MIN_CONFIDENCE threshold

        Returns an (activity_entry, outcome) pair.
        """
        sym = symbol.upper()
        settings = get_settings()

        snapshot = await self._market.get_market_snapshot(sym, self._db)

        # Hard block 1 — Stale market data
        if snapshot.is_stale:
            entry = await self._persist_log(
                run_id=run_id,
                portfolio_id=portfolio.id,
                signal_id=None,
                symbol=sym,
                action="UNKNOWN",
                qty=None,
                price=None,
                outcome=AutoTradeOutcome.SKIPPED,
                reason="Stale market data: trade blocked",
            )
            logger.info("Symbol %s skipped: stale market data.", sym)
            return entry, AutoTradeOutcome.SKIPPED

        # Hard block 2 — Missing indicators
        ind = snapshot.indicators
        indicator_fields = [
            ind.sma_20, ind.ema_20, ind.rsi_14,
            ind.macd_value, ind.macd_signal, ind.macd_histogram,
            ind.bb_upper, ind.bb_middle, ind.bb_lower,
        ]
        missing_count = sum(1 for f in indicator_fields if f is None)
        if missing_count >= settings.MAX_MISSING_INDICATORS:
            entry = await self._persist_log(
                run_id=run_id,
                portfolio_id=portfolio.id,
                signal_id=None,
                symbol=sym,
                action="UNKNOWN",
                qty=None,
                price=None,
                outcome=AutoTradeOutcome.SKIPPED,
                reason=f"Insufficient indicator data ({missing_count} of 9 indicators missing)",
            )
            logger.info("Symbol %s skipped: %d missing indicators.", sym, missing_count)
            return entry, AutoTradeOutcome.SKIPPED

        # Hard block 3 — Market hours
        if not settings.ALLOW_AFTER_HOURS_TRADING and not _is_market_open():
            entry = await self._persist_log(
                run_id=run_id,
                portfolio_id=portfolio.id,
                signal_id=None,
                symbol=sym,
                action="UNKNOWN",
                qty=None,
                price=None,
                outcome=AutoTradeOutcome.SKIPPED,
                reason="Market closed",
            )
            logger.info("Symbol %s skipped: market is closed.", sym)
            return entry, AutoTradeOutcome.SKIPPED

        # Generate a fresh signal (market snapshot → Claude Sonnet 4.5).
        signal = await self._engine.generate_signal(snapshot, self._db)

        current_price = Decimal(str(signal.price_at_signal))
        action = signal.action

        # Hard block 4 — Confidence threshold
        if float(signal.confidence) < settings.AI_MIN_CONFIDENCE:
            entry = await self._persist_log(
                run_id=run_id,
                portfolio_id=portfolio.id,
                signal_id=signal.id,
                symbol=sym,
                action=action.value,
                qty=None,
                price=current_price,
                outcome=AutoTradeOutcome.SKIPPED,
                reason=(
                    f"Signal confidence {float(signal.confidence):.4f} below "
                    f"threshold {settings.AI_MIN_CONFIDENCE}"
                ),
            )
            logger.info(
                "Symbol %s skipped: confidence %.4f below threshold %.4f.",
                sym,
                float(signal.confidence),
                settings.AI_MIN_CONFIDENCE,
            )
            return entry, AutoTradeOutcome.SKIPPED

        # HOLD signals produce no trade — log and move on.
        if action == SignalAction.HOLD:
            entry = await self._persist_log(
                run_id=run_id,
                portfolio_id=portfolio.id,
                signal_id=signal.id,
                symbol=sym,
                action=action.value,
                qty=None,
                price=current_price,
                outcome=AutoTradeOutcome.SKIPPED,
                reason="Signal is HOLD — no action taken.",
            )
            return entry, AutoTradeOutcome.SKIPPED

        # Determine trade qty based on signal direction.
        if action == SignalAction.BUY:
            qty = self._calculate_buy_qty(
                portfolio_state=portfolio_state,
                price=current_price,
                rules=rules,
            )
            if qty < Decimal("1e-6"):
                entry = await self._persist_log(
                    run_id=run_id,
                    portfolio_id=portfolio.id,
                    signal_id=signal.id,
                    symbol=sym,
                    action=action.value,
                    qty=None,
                    price=current_price,
                    outcome=AutoTradeOutcome.SKIPPED,
                    reason="Computed trade quantity is too small to execute.",
                )
                return entry, AutoTradeOutcome.SKIPPED
            side = TradeSide.BUY

        else:  # SELL
            position_snap = next(
                (p for p in portfolio_state.open_positions if p.symbol.upper() == sym),
                None,
            )
            if position_snap is None or position_snap.qty < Decimal("1e-6"):
                entry = await self._persist_log(
                    run_id=run_id,
                    portfolio_id=portfolio.id,
                    signal_id=signal.id,
                    symbol=sym,
                    action=action.value,
                    qty=None,
                    price=current_price,
                    outcome=AutoTradeOutcome.SKIPPED,
                    reason="No open position to sell.",
                )
                return entry, AutoTradeOutcome.SKIPPED
            qty = position_snap.qty
            side = TradeSide.SELL

        # Evaluate the proposed trade against all guardrail rules.
        proposal = TradeProposal(symbol=sym, qty=qty, side=side, price=current_price)
        guardrail = GuardrailEngine(self._db)
        eval_result = await guardrail.evaluate(proposal, portfolio_state)

        # Persist guardrail result on the signal row for full traceability regardless
        # of approval outcome.  The commit happens inside _persist_log below.
        signal.guardrail_result = eval_result.model_dump()  # type: ignore[assignment]

        if not eval_result.approved:
            reason = "; ".join(v.reason for v in eval_result.violations)
            entry = await self._persist_log(
                run_id=run_id,
                portfolio_id=portfolio.id,
                signal_id=signal.id,
                symbol=sym,
                action=action.value,
                qty=qty,
                price=current_price,
                outcome=AutoTradeOutcome.BLOCKED,
                reason=reason,
            )
            logger.info(
                "Trade BLOCKED by guardrail | symbol=%s action=%s run=%s reason=%s",
                sym, action.value, run_id, reason[:120],
            )
            return entry, AutoTradeOutcome.BLOCKED

        # Execute the trade via PaperBroker.
        trade_result = await self._broker.place_order(
            symbol=sym,
            qty=float(qty),
            side=side.value,
            order_type="market",
        )
        # Link signal → trade for forward traceability.
        trade_id = trade_result.get("id")
        if trade_id is not None:
            signal.trade_id = trade_id  # type: ignore[assignment]

        entry = await self._persist_log(
            run_id=run_id,
            portfolio_id=portfolio.id,
            signal_id=signal.id,
            symbol=sym,
            action=action.value,
            qty=qty,
            price=current_price,
            outcome=AutoTradeOutcome.EXECUTED,
            reason=None,
        )
        logger.info(
            "Trade EXECUTED | symbol=%s action=%s qty=%s price=%s run=%s",
            sym, action.value, qty, current_price, run_id,
        )
        return entry, AutoTradeOutcome.EXECUTED

    # ------------------------------------------------------------------
    # Stop-loss / take-profit
    # ------------------------------------------------------------------

    async def _run_sl_tp_checks(
        self,
        run_id: uuid.UUID,
        portfolio: Portfolio,
        portfolio_state: PortfolioState,
    ) -> list[AutoTradeActivityEntry]:
        """Run SL/TP position monitoring and log each triggered sell."""
        if not portfolio_state.open_positions:
            return []

        guardrail = GuardrailEngine(self._db)
        triggers = await guardrail.check_stop_loss_take_profit(
            positions=portfolio_state.open_positions,
            portfolio_id=portfolio.id,
            broker=self._broker,
        )

        entries: list[AutoTradeActivityEntry] = []
        for trigger in triggers:
            entry = await self._persist_log(
                run_id=run_id,
                portfolio_id=portfolio.id,
                signal_id=None,
                symbol=trigger.symbol,
                action=SignalAction.SELL.value,
                qty=trigger.qty,
                price=trigger.current_price,
                outcome=AutoTradeOutcome.EXECUTED,
                reason=(
                    f"Auto-{trigger.trigger_type.replace('_', '-')} triggered: "
                    f"P&L {trigger.pnl_pct:+.2%}."
                ),
            )
            entries.append(entry)
        return entries

    # ------------------------------------------------------------------
    # Daily-loss cap enforcement
    # ------------------------------------------------------------------

    async def _check_and_set_daily_loss_pause(
        self,
        portfolio_state: PortfolioState,
        rules: dict[str, GuardrailConfig],
    ) -> bool:
        """Set the Redis pause flag when the daily loss cap is breached."""
        rule = rules.get(RULE_DAILY_LOSS_CAP)
        if rule is None or not rule.enabled:
            return False

        threshold = Decimal(str(rule.value))
        start_val = portfolio_state.start_of_day_value
        current_val = portfolio_state.total_portfolio_value

        if start_val <= Decimal("0"):
            return False

        daily_loss_pct = (start_val - current_val) / start_val

        if daily_loss_pct < threshold:
            return False

        ttl = _seconds_until_4pm_et()
        payload = json.dumps(
            {
                "set_at": datetime.now(UTC).isoformat(),
                "daily_loss_pct": float(round(daily_loss_pct, 6)),
                "threshold": float(threshold),
                "start_of_day_value": float(round(start_val, 4)),
                "current_portfolio_value": float(round(current_val, 4)),
            }
        )
        await self._redis.set(REDIS_DAILY_LOSS_PAUSE_KEY, payload, ex=ttl)
        logger.warning(
            "Daily loss cap BREACHED: loss=%.2f%% threshold=%.2f%%. "
            "Auto-trading paused for %d seconds (until ~4 PM ET).",
            float(daily_loss_pct) * 100,
            float(threshold) * 100,
            ttl,
        )
        return True

    # ------------------------------------------------------------------
    # Start-of-day portfolio value tracking
    # ------------------------------------------------------------------

    async def _get_or_init_start_of_day_value(self, current_value: Decimal) -> Decimal:
        """Return today's start-of-day portfolio value, initialising it on first call.

        The value is cached in Redis under an ET date-keyed key so it survives
        across multiple scheduler invocations within one trading day.
        """
        # Use ET date so the baseline resets at midnight Eastern Time
        # (not UTC midnight, which falls mid-afternoon ET during DST).
        today_str = datetime.now(tz=_ET).strftime("%Y-%m-%d")
        redis_key = _REDIS_SOD_VALUE_KEY_TPL.format(date=today_str)

        cached = await self._redis.get(redis_key)
        if cached is not None:
            try:
                return Decimal(str(cached))
            except Exception:
                pass

        # Not yet set for today — use the current portfolio value as baseline.
        # TTL of 36 hours ensures the key outlives the trading day.
        sod_str = str(current_value.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))
        await self._redis.set(redis_key, sod_str, ex=36 * 3600)
        logger.info(
            "Start-of-day portfolio value initialised: %s (key=%s)", sod_str, redis_key
        )
        return current_value

    # ------------------------------------------------------------------
    # Portfolio state helpers
    # ------------------------------------------------------------------

    async def _get_or_create_portfolio(self) -> Portfolio:
        """Return the default portfolio, creating it on first use."""
        result = await self._db.execute(
            select(Portfolio).order_by(Portfolio.created_at).limit(1)
        )
        portfolio = result.scalar_one_or_none()
        if portfolio is None:
            settings = get_settings()
            portfolio = Portfolio(
                name="Default Portfolio",
                cash_balance=settings.INITIAL_CASH_BALANCE,
                initial_balance=settings.INITIAL_CASH_BALANCE,
            )
            self._db.add(portfolio)
            await self._db.commit()
            await self._db.refresh(portfolio)
        return portfolio

    async def _build_portfolio_state(self, portfolio: Portfolio) -> PortfolioState:
        """Build a PortfolioState snapshot with live current prices."""
        result = await self._db.execute(
            select(Position).where(
                Position.portfolio_id == portfolio.id,
                Position.qty > 0,
            )
        )
        positions = list(result.scalars().all())

        if positions:
            prices = await asyncio.gather(
                *[self._safe_quote_price(p.symbol) for p in positions]
            )
        else:
            prices = []

        snapshots: list[PositionSnapshot] = []
        total_market_value = Decimal("0")
        for pos, price in zip(positions, prices):
            qty = Decimal(str(pos.qty))
            avg_cost = Decimal(str(pos.avg_cost))
            effective_price = price if price > Decimal("0") else avg_cost
            market_value = (qty * effective_price).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            total_market_value += market_value
            snapshots.append(
                PositionSnapshot(
                    symbol=pos.symbol,
                    qty=qty,
                    avg_cost=avg_cost,
                    current_price=effective_price,
                    market_value=market_value,
                )
            )

        cash = Decimal(str(portfolio.cash_balance))
        total_value = cash + total_market_value
        min_value = Decimal("0.01")

        return PortfolioState(
            portfolio_id=portfolio.id,
            cash_balance=cash,
            total_portfolio_value=max(total_value, min_value),
            start_of_day_value=max(total_value, min_value),
            open_positions=snapshots,
        )

    async def _safe_quote_price(self, symbol: str) -> Decimal:
        """Fetch a live quote price, returning Decimal('0') on any failure."""
        try:
            quote = await self._market.get_quote(symbol)
            return Decimal(str(quote.price))
        except Exception as exc:
            logger.warning("Could not fetch quote for %s: %s", symbol, exc)
            return Decimal("0")

    # ------------------------------------------------------------------
    # Symbol collection
    # ------------------------------------------------------------------

    async def _get_all_symbols(self) -> list[str]:
        """Return the de-duplicated union of watchlist and portfolio symbols."""
        wl_result = await self._db.execute(select(Watchlist.symbol))
        watchlist_symbols: set[str] = set(wl_result.scalars().all())

        pos_result = await self._db.execute(
            select(Position.symbol).where(Position.qty > 0).distinct()
        )
        position_symbols: set[str] = set(pos_result.scalars().all())

        all_symbols = sorted(watchlist_symbols | position_symbols)
        logger.debug(
            "Auto-trading symbol universe: watchlist=%d positions=%d total=%d",
            len(watchlist_symbols),
            len(position_symbols),
            len(all_symbols),
        )
        return all_symbols

    # ------------------------------------------------------------------
    # Guardrail rule helpers
    # ------------------------------------------------------------------

    async def _load_rules(self) -> dict[str, GuardrailConfig]:
        """Load all guardrail configs from DB keyed by rule_name."""
        result = await self._db.execute(select(GuardrailConfig))
        rows = result.scalars().all()
        return {row.rule_name: row for row in rows}

    @staticmethod
    def _calculate_buy_qty(
        portfolio_state: PortfolioState,
        price: Decimal,
        rules: dict[str, GuardrailConfig],
    ) -> Decimal:
        """Calculate the BUY quantity based on the max_risk_per_trade fraction.

        Falls back to 1% of portfolio value if the rule is absent or disabled.
        Returns Decimal('0') when the price is non-positive.
        """
        if price <= Decimal("0"):
            return Decimal("0")

        rule = rules.get(RULE_MAX_RISK_PER_TRADE)
        risk_fraction = Decimal(str(rule.value)) if rule and rule.enabled else Decimal("0.01")

        trade_value = risk_fraction * portfolio_state.total_portfolio_value
        qty = (trade_value / price).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
        return qty

    # ------------------------------------------------------------------
    # Redis helpers
    # ------------------------------------------------------------------

    async def _is_paused(self) -> bool:
        """Return True when the daily-loss pause flag is present in Redis."""
        return await self._redis.exists(REDIS_DAILY_LOSS_PAUSE_KEY) == 1

    async def _is_enabled(self) -> bool:
        """Return True when auto-trading is enabled in the DB settings row."""
        result = await self._db.execute(
            select(AutoTradeSettings).where(
                AutoTradeSettings.id == AUTO_TRADE_SETTINGS_ID
            )
        )
        settings_row = result.scalar_one_or_none()
        if settings_row is None:
            return False
        return bool(settings_row.enabled)

    async def _acquire_run_lock(self, run_id: uuid.UUID) -> bool:
        """Acquire the Redis run lock using SET NX.

        Stores the run UUID as the lock value so the Lua-based release can
        verify ownership before deleting.
        """
        result = await self._redis.set(
            REDIS_RUN_LOCK_KEY,
            str(run_id),
            nx=True,
            ex=_RUN_LOCK_TTL_SECONDS,
        )
        if result is not None:
            self._current_run_id = run_id
        return result is not None

    async def _release_run_lock(self) -> None:
        """Release the Redis run lock atomically via a Lua compare-and-delete.

        Only deletes the key when its current value matches the run UUID stored
        at acquisition time.  This prevents a race where a slow run's lock TTL
        expires, a new run acquires the lock, and the slow run then deletes the
        new run's lock on exit.
        """
        if self._current_run_id is None:
            return
        await self._redis.eval(
            _RELEASE_LOCK_LUA,
            1,
            REDIS_RUN_LOCK_KEY,
            str(self._current_run_id),
        )

    # ------------------------------------------------------------------
    # Activity log persistence
    # ------------------------------------------------------------------

    async def _persist_log(
        self,
        run_id: uuid.UUID,
        portfolio_id: uuid.UUID | None,
        signal_id: uuid.UUID | None,
        symbol: str,
        action: str,
        qty: Decimal | None,
        price: Decimal | None,
        outcome: AutoTradeOutcome,
        reason: str | None,
    ) -> AutoTradeActivityEntry:
        """Write an AutoTradeLog row and return its API representation."""
        now = datetime.now(UTC)
        log_row = AutoTradeLog(
            run_id=run_id,
            portfolio_id=portfolio_id,
            signal_id=signal_id,
            symbol=symbol,
            action=action,
            qty=qty,
            price=price,
            outcome=outcome.value,
            reason=reason,
            created_at=now,
        )
        self._db.add(log_row)
        await self._db.commit()

        return AutoTradeActivityEntry(
            symbol=symbol,
            action=action,
            outcome=outcome.value,
            qty=float(qty) if qty is not None else None,
            price=float(price) if price is not None else None,
            reason=reason,
            signal_id=signal_id,
            created_at=now,
        )
