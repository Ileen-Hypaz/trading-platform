"""add auto-trading tables

Revision ID: 004
Revises: 003
Create Date: 2026-04-28 00:03:00.000000

Creates two tables:
  auto_trade_logs     – immutable activity log; one row per decision per run
  auto_trade_settings – singleton row for the enable/disable toggle

Also seeds auto_trade_settings with the default disabled state using a fixed
well-known UUID so the INSERT is idempotent (ON CONFLICT (id) DO NOTHING).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "004"
down_revision: str | None = "003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Fixed singleton UUID — must match AUTO_TRADE_SETTINGS_ID in the ORM model.
_SETTINGS_ID = "00000000-0000-0000-0000-000000000001"


def upgrade() -> None:
    # ------------------------------------------------------------------
    # auto_trade_logs
    # ------------------------------------------------------------------
    op.create_table(
        "auto_trade_logs",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "portfolio_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("portfolios.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "signal_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("ai_signals.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("symbol", sa.String(10), nullable=False),
        sa.Column("action", sa.String(10), nullable=False),
        sa.Column("qty", sa.Numeric(18, 6), nullable=True),
        sa.Column("price", sa.Numeric(18, 4), nullable=True),
        sa.Column("outcome", sa.String(20), nullable=False),
        sa.Column("reason", sa.Text, nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_auto_trade_logs_run_id", "auto_trade_logs", ["run_id"])
    op.create_index("ix_auto_trade_logs_portfolio_id", "auto_trade_logs", ["portfolio_id"])
    op.create_index("ix_auto_trade_logs_signal_id", "auto_trade_logs", ["signal_id"])
    op.create_index("ix_auto_trade_logs_symbol", "auto_trade_logs", ["symbol"])
    op.create_index("ix_auto_trade_logs_outcome", "auto_trade_logs", ["outcome"])
    op.create_index("ix_auto_trade_logs_created_at", "auto_trade_logs", ["created_at"])

    # ------------------------------------------------------------------
    # auto_trade_settings  (singleton — one row, fixed PK)
    # ------------------------------------------------------------------
    op.create_table(
        "auto_trade_settings",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "enabled",
            sa.Boolean,
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )

    # Seed the singleton row — idempotent via PK conflict.
    op.execute(
        sa.text(
            "INSERT INTO auto_trade_settings (id, enabled, updated_at) "
            "VALUES (:id, false, now()) "
            "ON CONFLICT (id) DO NOTHING"
        ).bindparams(id=_SETTINGS_ID)
    )


def downgrade() -> None:
    op.drop_index("ix_auto_trade_logs_created_at", table_name="auto_trade_logs")
    op.drop_index("ix_auto_trade_logs_outcome", table_name="auto_trade_logs")
    op.drop_index("ix_auto_trade_logs_symbol", table_name="auto_trade_logs")
    op.drop_index("ix_auto_trade_logs_signal_id", table_name="auto_trade_logs")
    op.drop_index("ix_auto_trade_logs_portfolio_id", table_name="auto_trade_logs")
    op.drop_index("ix_auto_trade_logs_run_id", table_name="auto_trade_logs")
    op.drop_table("auto_trade_logs")
    op.drop_table("auto_trade_settings")
