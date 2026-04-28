"""seed guardrail defaults

Revision ID: 002
Revises: 001
Create Date: 2026-04-28 00:01:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "002"
down_revision: str | None = "001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Default guardrail rules
_DEFAULTS = [
    {
        "rule_name": "max_risk_per_trade",
        "value": "0.02",
        "enabled": True,
        "description": "Maximum fraction of portfolio value risked on a single trade (2%)",
    },
    {
        "rule_name": "stop_loss_pct",
        "value": "0.05",
        "enabled": True,
        "description": "Automatic stop-loss trigger at 5% loss from entry price",
    },
    {
        "rule_name": "take_profit_pct",
        "value": "0.10",
        "enabled": True,
        "description": "Automatic take-profit trigger at 10% gain from entry price",
    },
    {
        "rule_name": "daily_loss_cap",
        "value": "0.06",
        "enabled": True,
        "description": "Maximum cumulative portfolio loss allowed in a single trading day (6%)",
    },
    {
        "rule_name": "max_concurrent_positions",
        "value": "5",
        "enabled": True,
        "description": "Maximum number of open positions held simultaneously",
    },
    {
        "rule_name": "max_daily_trades",
        "value": "10",
        "enabled": True,
        "description": "Maximum number of trades allowed per calendar day",
    },
]


def upgrade() -> None:
    for row in _DEFAULTS:
        op.execute(
            sa.text(
                "INSERT INTO guardrail_configs (id, rule_name, value, enabled, description) "
                "VALUES (gen_random_uuid(), :rule_name, :value, :enabled, :description) "
                "ON CONFLICT (rule_name) DO NOTHING"
            ).bindparams(
                rule_name=row["rule_name"],
                value=row["value"],
                enabled=row["enabled"],
                description=row["description"],
            )
        )


def downgrade() -> None:
    names = [row["rule_name"] for row in _DEFAULTS]
    for name in names:
        op.execute(
            sa.text(
                "DELETE FROM guardrail_configs WHERE rule_name = :rule_name"
            ).bindparams(rule_name=name)
        )
