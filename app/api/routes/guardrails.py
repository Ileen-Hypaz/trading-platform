import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps.auth import require_api_key
from app.db.base import get_db
from app.db.models import GuardrailConfig
from app.guardrails.schemas import RuleConfigOut, RuleConfigUpdate

logger = logging.getLogger(__name__)

guardrails_router = APIRouter(prefix="/guardrails", tags=["guardrails"])


# ------------------------------------------------------------------
# List all rule configurations
# ------------------------------------------------------------------


@guardrails_router.get(
    "/rules",
    response_model=list[RuleConfigOut],
    summary="List all guardrail rule configurations",
)
async def list_rules(
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[RuleConfigOut]:
    """Return every guardrail rule with its current value and enabled state.

    Rules are returned ordered by rule_name for a stable, predictable response.
    """
    result = await db.execute(
        select(GuardrailConfig).order_by(GuardrailConfig.rule_name)
    )
    configs = result.scalars().all()
    return [RuleConfigOut.model_validate(cfg) for cfg in configs]


# ------------------------------------------------------------------
# Update a single rule (mutation — requires API key)
# ------------------------------------------------------------------


@guardrails_router.patch(
    "/rules/{rule_name}",
    response_model=RuleConfigOut,
    summary="Update a guardrail rule value or enabled state",
    dependencies=[Depends(require_api_key)],
)
async def update_rule(
    rule_name: str,
    body: RuleConfigUpdate,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> RuleConfigOut:
    """Update the threshold value and/or enabled state of a named guardrail rule.

    The rule_name must exactly match one of the six default rules seeded in
    the database:
        max_risk_per_trade, stop_loss_pct, take_profit_pct,
        daily_loss_cap, max_concurrent_positions, max_daily_trades

    At least one of value or enabled must be provided.  Changes are immediately
    persisted to Cloud SQL and take effect on the next evaluate() call.
    """
    if body.value is None and body.enabled is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="At least one of 'value' or 'enabled' must be provided.",
        )

    result = await db.execute(
        select(GuardrailConfig).where(GuardrailConfig.rule_name == rule_name)
    )
    config = result.scalar_one_or_none()

    if config is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Guardrail rule '{rule_name}' not found.",
        )

    if body.value is not None:
        config.value = body.value  # type: ignore[assignment]
    if body.enabled is not None:
        config.enabled = body.enabled  # type: ignore[assignment]

    await db.commit()
    await db.refresh(config)

    logger.info(
        "Guardrail rule updated: rule=%s value=%s enabled=%s",
        config.rule_name,
        float(config.value),
        config.enabled,
    )

    return RuleConfigOut.model_validate(config)
