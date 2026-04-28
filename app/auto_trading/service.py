"""Auto-trading execution service.

Implements the full scheduler-triggered pipeline:

  1. Check the Redis daily-loss pause flag — short-circuit if set.
  2. Check the DB enable/disable toggle — short-circuit if disabled.
  3. Acquire a Redis run lock for idempotency across duplicate Cloud Scheduler
     invocations or concurrent Cloud Run instances.
  4. Collect all target symbols (watchlist ∪ portfolio positions).
  5. For each symbol, generate a fresh AI signal via Claude Sonnet 4.5.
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
from zoneinfo import ZoneInfo

import redis.asyncio as aioredis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai_engine.engine import AISignalEngine
from app.auto_trading.schemas import AutoTradeActivityEntry, AutoTradingRunResult
from app.brokerage.paper_broker import PaperBroker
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
# Key template for the start-of-day portfolio value cache (one entry per UTC date).
_REDIS_SOD_VALUE_KEY_TPL = "auto_trade:start_of_day_value:{date}"

# Run-lock TTL in seconds — must be longer than the expected pipeline duration.
# Cloud Run invocations have a maximum request timeout; 5 min is a safe default.
_RUN_LOCK_TTL_SECONDS = 300

# Eastern Time zone for daily trading-day boundary (4 PM ET = market close).
_ET = ZoneInfo("America/New_York")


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

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    async def run(self) -> AutoTradingRunResult:
        """Execute the full auto-trading pipeline for the current scheduler tick.

        Returns a structured summary without raising; all per-symbol errors are
        captured and reflected in the activity log / result counters.
        """
        run_id = uuid.uuid4()

        # Adopt run_id as the correlation ID for this scheduler invocation so
        # every log entry in the pipeline carries the same trace identifier that
        # is also stored in auto_trade_logs.run_id — enabling operators to join
        # Cloud Run logs with database records for a given run.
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

        # Gather all target symbols (watchlist ∪ portfolio positions).
        symbols = await self._get_all_symbols()
        if not symbols:
            logger.info("Auto-trading run %s: no symbols to process.", run_id)
            return AutoTradingRunResult(
                run_id=run_id,
                status="completed",
                symbols_processed=0,
                daily_loss_paused=await self._is_paused(),
            )

        # Load portfolio and build initial state snapshot.
        portfolio = await self._get_or_create_portfolio()
        portfolio_state = await self._build_portfolio_state(portfolio)

        # Get (or initialise) start-of-day portfolio value for daily-loss tracking.
        start_of_day_value = await self._get_or_init_start_of_day_value(
            portfolio_state.total_portfolio_value
        )
        portfolio_state = portfolio_state.model_copy(
            update={"start_of_day_value": start_of_day_value}
        )

        # Load guardrail rules once for the whole run (qty calculation needs them).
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
                # Refresh portfolio state after each executed trade so subsequent
                # guardrail evaluations use up-to-date cash/position figures.
                portfolio_state = await self._build_portfolio_state(portfolio)
                portfolio_state = portfolio_state.model_copy(
                    update={"start_of_day_value": start_of_day_value}
                )
                # Check daily-loss cap and set pause flag if breached.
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

        # Run stop-loss / take-profit checks on all open positions.
        sl_tp_entries = await self._run_sl_tp_checks(
            run_id=run_id, portfolio=portfolio, portfolio_state=portfolio_state
        )
        activity.extend(sl_tp_entries)
        trades_executed += len(sl_tp_entries)

        # Final daily-loss cap check (covers SL/TP sells that may have pushed the cap).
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

        Returns an (activity_entry, outcome) pair.  All decisions — executed,
        skipped, and blocked — produce a persisted AutoTradeLog row.
        """
        sym = symbol.upper()

        # Generate a fresh signal (market snapshot → Claude Sonnet 4.5).
        snapshot = await self._market.get_market_snapshot(sym, self._db)
        signal = await self._engine.generate_signal(snapshot, self._db)

        current_price = float(signal.price_at_signal)
        action = signal.action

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
            if qty < 1e-6:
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
            # Only sell when we hold a position in this symbol.
            position_snap = next(
                (p for p in portfolio_state.open_positions if p.symbol.upper() == sym),
                None,
            )
            if position_snap is None or position_snap.qty < 1e-6:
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
                sym,
                action.value,
                run_id,
                reason[:120],
            )
            return entry, AutoTradeOutcome.BLOCKED

        # Execute the trade via PaperBroker.
        await self._broker.place_order(
            symbol=sym,
            qty=qty,
            side=side.value,
            order_type="market",
        )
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
            "Trade EXECUTED | symbol=%s action=%s qty=%.6f price=%.4f run=%s",
            sym,
            action.value,
            qty,
            current_price,
            run_id,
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
        """Set the Redis pause flag when the daily loss cap is breached.

        Returns True when the breach threshold is met or exceeded, False
        otherwise.  If the flag is already active (e.g. set by a concurrent
        invocation), it is refreshed with the current 4 PM ET TTL.
        """
        rule = rules.get(RULE_DAILY_LOSS_CAP)
        if rule is None or not rule.enabled:
            return False

        threshold = float(rule.value)
        start_val = portfolio_state.start_of_day_value
        current_val = portfolio_state.total_portfolio_value

        if start_val <= 0:
            return False

        daily_loss_pct = (start_val - current_val) / start_val

        if daily_loss_pct < threshold:
            return False

        # Breach confirmed — set the pause flag with TTL to 4 PM ET.
        ttl = _seconds_until_4pm_et()
        payload = json.dumps(
            {
                "set_at": datetime.now(UTC).isoformat(),
                "daily_loss_pct": round(daily_loss_pct, 6),
                "threshold": threshold,
                "start_of_day_value": round(start_val, 4),
                "current_portfolio_value": round(current_val, 4),
            }
        )
        await self._redis.set(REDIS_DAILY_LOSS_PAUSE_KEY, payload, ex=ttl)
        logger.warning(
            "Daily loss cap BREACHED: loss=%.2f%% threshold=%.2f%%. "
            "Auto-trading paused for %d seconds (until ~4 PM ET).",
            daily_loss_pct * 100,
            threshold * 100,
            ttl,
        )
        return True

    # ------------------------------------------------------------------
    # Start-of-day portfolio value tracking
    # ------------------------------------------------------------------

    async def _get_or_init_start_of_day_value(self, current_value: float) -> float:
        """Return today's start-of-day portfolio value, initialising it on first call.

        The value is cached in Redis under a date-keyed key for the current UTC
        date so it survives across multiple scheduler invocations within one
        trading day.  On the very first invocation of each day, the current
        portfolio value is captured as the baseline.
        """
        today_str = datetime.now(UTC).strftime("%Y-%m-%d")
        redis_key = _REDIS_SOD_VALUE_KEY_TPL.format(date=today_str)

        cached = await self._redis.get(redis_key)
        if cached is not None:
            try:
                return float(cached)
            except (ValueError, TypeError):
                pass

        # Not yet set for today — use the current portfolio value as baseline.
        # TTL of 36 hours ensures the key outlives the trading day.
        await self._redis.set(redis_key, str(round(current_value, 4)), ex=36 * 3600)
        logger.info(
            "Start-of-day portfolio value initialised: $%.2f (key=%s)", current_value, redis_key
        )
        return current_value

    # ------------------------------------------------------------------
    # Portfolio state helpers
    # ------------------------------------------------------------------

    async def _get_or_create_portfolio(self) -> Portfolio:
        """Return the default portfolio, creating it on first use."""
        from app.config import get_settings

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
        """Build a PortfolioState snapshot with live current prices.

        Position prices are fetched concurrently from MarketDataService.
        Falls back to avg_cost when a live quote is unavailable.
        """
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
        total_market_value = 0.0
        for pos, price in zip(positions, prices):
            qty = float(pos.qty)
            avg_cost = float(pos.avg_cost)
            effective_price = price if price > 0 else avg_cost
            market_value = round(qty * effective_price, 4)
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

        cash = float(portfolio.cash_balance)
        total_value = cash + total_market_value

        return PortfolioState(
            portfolio_id=portfolio.id,
            cash_balance=cash,
            # Ensure total_portfolio_value > 0 for division safety.
            total_portfolio_value=max(total_value, 0.01),
            # start_of_day_value will be overridden by the caller once the
            # Redis-cached value is resolved.
            start_of_day_value=max(total_value, 0.01),
            open_positions=snapshots,
        )

    async def _safe_quote_price(self, symbol: str) -> float:
        """Fetch a live quote price, returning 0.0 on any failure."""
        try:
            quote = await self._market.get_quote(symbol)
            return float(quote.price)
        except Exception as exc:
            logger.warning("Could not fetch quote for %s: %s", symbol, exc)
            return 0.0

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
        price: float,
        rules: dict[str, GuardrailConfig],
    ) -> float:
        """Calculate the BUY quantity based on the max_risk_per_trade fraction.

        Falls back to 1% of portfolio value if the rule is absent or disabled.
        Returns 0.0 when the price is non-positive or the resulting qty is
        negligibly small.
        """
        if price <= 0:
            return 0.0

        rule = rules.get(RULE_MAX_RISK_PER_TRADE)
        risk_fraction = float(rule.value) if rule and rule.enabled else 0.01

        trade_value = risk_fraction * portfolio_state.total_portfolio_value
        qty = round(trade_value / price, 6)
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
            # Row absent (pre-migration or reset) — treat as disabled.
            return False
        return bool(settings_row.enabled)

    async def _acquire_run_lock(self, run_id: uuid.UUID) -> bool:
        """Acquire the Redis run lock.

        Uses SET NX (set-if-not-exists) with a TTL so the lock automatically
        expires if the process crashes before releasing it.  Returns True when
        the lock was successfully acquired, False when another run holds it.
        """
        result = await self._redis.set(
            REDIS_RUN_LOCK_KEY,
            str(run_id),
            nx=True,
            ex=_RUN_LOCK_TTL_SECONDS,
        )
        return result is not None

    async def _release_run_lock(self) -> None:
        """Release the Redis run lock unconditionally."""
        await self._redis.delete(REDIS_RUN_LOCK_KEY)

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
        qty: float | None,
        price: float | None,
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
            qty=qty,
            price=price,
            reason=reason,
            signal_id=signal_id,
            created_at=now,
        )
