"""Guardrail Rules Engine.

Enforces six configurable risk controls before auto-trading executes a trade
and monitors open positions for stop-loss / take-profit thresholds.

Rule names (must match guardrail_configs.rule_name in the DB):
    max_risk_per_trade       – max fraction of portfolio risked on one BUY (default 2%)
    stop_loss_pct            – auto-sell when position drops by this fraction (default 5%)
    take_profit_pct          – auto-sell when position gains by this fraction (default 10%)
    daily_loss_cap           – pause trading when daily portfolio loss exceeds fraction (default 6%)
    max_concurrent_positions – max number of open positions allowed simultaneously (default 5)
    max_daily_trades         – max number of trades (any side) per calendar day (default 10)
"""

import logging
import uuid
from datetime import datetime, time
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokerage.base import BrokerBase
from app.db.models import GuardrailConfig, GuardrailLog, Trade
from app.db.models.enums import TradeSide
from app.guardrails.schemas import (
    EvaluationResult,
    PortfolioState,
    PositionSnapshot,
    RuleViolation,
    StopLossTakeProfitTrigger,
    TradeProposal,
)

logger = logging.getLogger(__name__)

# Eastern Time — used for the daily-trade boundary so the count resets at midnight ET
# rather than UTC midnight (which may fall mid-trading-day during DST).
_ET = ZoneInfo("America/New_York")

# Canonical rule name constants — referenced by both the engine and the API layer.
RULE_MAX_RISK_PER_TRADE = "max_risk_per_trade"
RULE_STOP_LOSS_PCT = "stop_loss_pct"
RULE_TAKE_PROFIT_PCT = "take_profit_pct"
RULE_DAILY_LOSS_CAP = "daily_loss_cap"
RULE_MAX_CONCURRENT_POSITIONS = "max_concurrent_positions"
RULE_MAX_DAILY_TRADES = "max_daily_trades"

ALL_RULES = (
    RULE_MAX_RISK_PER_TRADE,
    RULE_STOP_LOSS_PCT,
    RULE_TAKE_PROFIT_PCT,
    RULE_DAILY_LOSS_CAP,
    RULE_MAX_CONCURRENT_POSITIONS,
    RULE_MAX_DAILY_TRADES,
)


class GuardrailEngine:
    """Evaluates proposed trades and monitors positions against configurable rules.

    A new instance should be created per request (or per scheduler invocation)
    because it holds a reference to an AsyncSession that is scoped to a single
    unit of work.
    """

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    # ------------------------------------------------------------------
    # Rule configuration loading
    # ------------------------------------------------------------------

    async def _load_rules(self) -> dict[str, GuardrailConfig]:
        """Load all guardrail configs from the DB keyed by rule_name."""
        result = await self._db.execute(select(GuardrailConfig))
        rows = result.scalars().all()
        return {row.rule_name: row for row in rows}

    # ------------------------------------------------------------------
    # Pre-trade evaluation
    # ------------------------------------------------------------------

    async def evaluate(
        self,
        proposal: TradeProposal,
        portfolio: PortfolioState,
    ) -> EvaluationResult:
        """Evaluate a proposed trade against all active guardrail rules.

        Runs every enabled rule in a single pass.  Returns an EvaluationResult
        that is approved only when no rule is violated.  All violations are
        collected so the caller receives a complete rejection picture rather
        than stopping at the first failure.

        Does NOT execute any trade — that remains the caller's responsibility.
        """
        rules = await self._load_rules()
        violations: list[RuleViolation] = []

        # --- Rule 1: max_risk_per_trade (BUY only) ---
        rule = rules.get(RULE_MAX_RISK_PER_TRADE)
        if rule and rule.enabled and proposal.side == TradeSide.BUY:
            threshold = Decimal(str(rule.value))
            trade_value = proposal.qty * proposal.price
            risk_pct = trade_value / portfolio.total_portfolio_value
            if risk_pct > threshold:
                violations.append(
                    RuleViolation(
                        rule_name=RULE_MAX_RISK_PER_TRADE,
                        reason=(
                            f"Trade value ${trade_value:,.4f} is {float(risk_pct):.2%} of portfolio "
                            f"(${portfolio.total_portfolio_value:,.4f}), exceeding the "
                            f"{float(threshold):.2%} maximum risk per trade."
                        ),
                        threshold=float(threshold),
                        actual_value=float(round(risk_pct, 6)),
                    )
                )

        # --- Rule 2: daily_loss_cap ---
        rule = rules.get(RULE_DAILY_LOSS_CAP)
        if rule and rule.enabled:
            threshold = Decimal(str(rule.value))
            start_val = portfolio.start_of_day_value
            current_val = portfolio.total_portfolio_value
            # Loss is positive when the portfolio shrank since open of day.
            daily_loss_pct = (start_val - current_val) / start_val
            if daily_loss_pct >= threshold:
                violations.append(
                    RuleViolation(
                        rule_name=RULE_DAILY_LOSS_CAP,
                        reason=(
                            f"Daily portfolio loss of {float(daily_loss_pct):.2%} has reached or "
                            f"exceeded the {float(threshold):.2%} cap "
                            f"(start-of-day value ${start_val:,.4f}, "
                            f"current value ${current_val:,.4f}). "
                            "Auto-trading is paused for the remainder of the day."
                        ),
                        threshold=float(threshold),
                        actual_value=float(round(daily_loss_pct, 6)),
                    )
                )

        # --- Rule 3: max_concurrent_positions (BUY of a new symbol only) ---
        rule = rules.get(RULE_MAX_CONCURRENT_POSITIONS)
        if rule and rule.enabled and proposal.side == TradeSide.BUY:
            threshold = int(rule.value)
            open_symbols = {p.symbol.upper() for p in portfolio.open_positions}
            is_new_symbol = proposal.symbol.upper() not in open_symbols
            if is_new_symbol and len(open_symbols) >= threshold:
                violations.append(
                    RuleViolation(
                        rule_name=RULE_MAX_CONCURRENT_POSITIONS,
                        reason=(
                            f"Opening a position in {proposal.symbol} would create "
                            f"{len(open_symbols) + 1} concurrent positions, exceeding the "
                            f"maximum of {threshold}."
                        ),
                        threshold=float(threshold),
                        actual_value=float(len(open_symbols)),
                    )
                )

        # --- Rule 4: max_daily_trades ---
        rule = rules.get(RULE_MAX_DAILY_TRADES)
        if rule and rule.enabled:
            threshold = int(rule.value)
            # Use Eastern Time midnight as the daily boundary so the trade counter
            # resets at midnight ET (consistent with market-open hours) rather than
            # UTC midnight which falls during trading hours for US markets.
            today_et = datetime.now(tz=_ET).date()
            today_start_et = datetime.combine(today_et, time.min, tzinfo=_ET)
            count_result = await self._db.execute(
                select(func.count(Trade.id)).where(
                    Trade.portfolio_id == portfolio.portfolio_id,
                    Trade.created_at >= today_start_et,
                )
            )
            trades_today: int = count_result.scalar_one()
            if trades_today >= threshold:
                violations.append(
                    RuleViolation(
                        rule_name=RULE_MAX_DAILY_TRADES,
                        reason=(
                            f"Already executed {trades_today} trade(s) today (ET), "
                            f"which meets the maximum of {threshold} trades per day."
                        ),
                        threshold=float(threshold),
                        actual_value=float(trades_today),
                    )
                )

        # Persist a guardrail log entry for each violation.
        for violation in violations:
            await self._log_violation(
                rule_name=violation.rule_name,
                reason=violation.reason,
                portfolio_id=portfolio.portfolio_id,
                trade_id=None,
                extra={
                    "symbol": proposal.symbol,
                    "side": proposal.side.value,
                    "qty": float(proposal.qty),
                    "price": float(proposal.price),
                    "threshold": violation.threshold,
                    "actual_value": violation.actual_value,
                },
            )

        if violations:
            await self._db.commit()

        return EvaluationResult(
            approved=len(violations) == 0,
            violations=violations,
        )

    # ------------------------------------------------------------------
    # Stop-loss / take-profit position monitoring
    # ------------------------------------------------------------------

    async def check_stop_loss_take_profit(
        self,
        positions: list[PositionSnapshot],
        portfolio_id: uuid.UUID,
        broker: BrokerBase,
    ) -> list[StopLossTakeProfitTrigger]:
        """Check open positions for stop-loss / take-profit breaches and execute sells.

        Designed to be called by the market data polling loop on each price
        update.  For every position that has breached a threshold, an automatic
        SELL order is placed via the provided broker and a guardrail log entry
        is persisted.

        Stop-loss takes precedence over take-profit: if a position somehow
        satisfies both conditions simultaneously only the stop-loss sell is
        executed.

        Returns the list of triggered positions so the caller can record the
        outcome or update downstream state.
        """
        rules = await self._load_rules()
        triggers: list[StopLossTakeProfitTrigger] = []

        sl_rule = rules.get(RULE_STOP_LOSS_PCT)
        tp_rule = rules.get(RULE_TAKE_PROFIT_PCT)

        sl_threshold = Decimal(str(sl_rule.value)) if sl_rule and sl_rule.enabled else None
        tp_threshold = Decimal(str(tp_rule.value)) if tp_rule and tp_rule.enabled else None

        for position in positions:
            avg_cost = position.avg_cost
            current_price = position.current_price

            if avg_cost <= Decimal("0") or current_price <= Decimal("0"):
                continue

            pnl_pct = (current_price - avg_cost) / avg_cost  # negative = loss

            trigger: StopLossTakeProfitTrigger | None = None

            # Stop-loss: position has fallen below entry by stop_loss_pct.
            if sl_threshold is not None and pnl_pct <= -sl_threshold:
                trigger = StopLossTakeProfitTrigger(
                    symbol=position.symbol,
                    qty=position.qty,
                    avg_cost=avg_cost,
                    current_price=current_price,
                    trigger_type="stop_loss",
                    pnl_pct=round(float(pnl_pct), 6),
                )
                await self._log_violation(
                    rule_name=RULE_STOP_LOSS_PCT,
                    reason=(
                        f"{position.symbol} stop-loss triggered: price ${current_price:.4f} is "
                        f"{abs(float(pnl_pct)):.2%} below avg cost ${avg_cost:.4f} "
                        f"(threshold {float(sl_threshold):.2%})."
                    ),
                    portfolio_id=portfolio_id,
                    trade_id=None,
                    extra={
                        "symbol": position.symbol,
                        "qty": float(position.qty),
                        "avg_cost": float(avg_cost),
                        "current_price": float(current_price),
                        "pnl_pct": round(float(pnl_pct), 6),
                        "threshold": float(sl_threshold),
                    },
                )

            # Take-profit: position has risen above entry by take_profit_pct.
            # Only checked when stop-loss did not fire.
            elif tp_threshold is not None and pnl_pct >= tp_threshold:
                trigger = StopLossTakeProfitTrigger(
                    symbol=position.symbol,
                    qty=position.qty,
                    avg_cost=avg_cost,
                    current_price=current_price,
                    trigger_type="take_profit",
                    pnl_pct=round(float(pnl_pct), 6),
                )
                await self._log_violation(
                    rule_name=RULE_TAKE_PROFIT_PCT,
                    reason=(
                        f"{position.symbol} take-profit triggered: price ${current_price:.4f} is "
                        f"{float(pnl_pct):.2%} above avg cost ${avg_cost:.4f} "
                        f"(threshold {float(tp_threshold):.2%})."
                    ),
                    portfolio_id=portfolio_id,
                    trade_id=None,
                    extra={
                        "symbol": position.symbol,
                        "qty": float(position.qty),
                        "avg_cost": float(avg_cost),
                        "current_price": float(current_price),
                        "pnl_pct": round(float(pnl_pct), 6),
                        "threshold": float(tp_threshold),
                    },
                )

            if trigger is None:
                continue

            # Execute the automatic sell order via PaperBroker.
            try:
                await broker.place_order(
                    symbol=trigger.symbol,
                    qty=float(trigger.qty),
                    side=TradeSide.SELL.value,
                    order_type="market",
                )
                logger.info(
                    "Auto-%s executed: symbol=%s qty=%s pnl_pct=%.4f",
                    trigger.trigger_type,
                    trigger.symbol,
                    trigger.qty,
                    trigger.pnl_pct,
                )
                triggers.append(trigger)
            except Exception as exc:
                logger.error(
                    "Failed to execute auto-%s for %s: %s",
                    trigger.trigger_type,
                    trigger.symbol,
                    exc,
                )

        if triggers:
            await self._db.commit()

        return triggers

    # ------------------------------------------------------------------
    # Audit logging
    # ------------------------------------------------------------------

    async def _log_violation(
        self,
        rule_name: str,
        reason: str,
        portfolio_id: uuid.UUID | None,
        trade_id: uuid.UUID | None,
        extra: dict[str, Any] | None,
    ) -> None:
        """Append a guardrail violation row to the session without committing.

        The calling method is responsible for issuing commit() after all
        violations have been accumulated so they are written atomically.
        """
        from datetime import UTC

        log_entry = GuardrailLog(
            rule_name=rule_name,
            triggered_at=datetime.now(UTC),
            reason=reason,
            trade_id=trade_id,
            portfolio_id=portfolio_id,
            extra=extra,
        )
        self._db.add(log_entry)
        symbol = extra.get("symbol", "?") if extra else "?"
        logger.warning(
            "Guardrail triggered | rule=%s symbol=%s portfolio_id=%s reason=%s",
            rule_name,
            symbol,
            portfolio_id,
            reason,
        )
