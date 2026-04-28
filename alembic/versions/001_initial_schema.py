"""initial schema

Revision ID: 001
Revises:
Create Date: 2026-04-28 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # ------------------------------------------------------------------
    # Enum types — created explicitly so ORM models use create_type=False
    # ------------------------------------------------------------------
    op.execute("CREATE TYPE trade_side AS ENUM ('BUY', 'SELL')")
    op.execute("CREATE TYPE trade_status AS ENUM ('PENDING', 'FILLED', 'CANCELLED', 'REJECTED')")
    op.execute("CREATE TYPE trade_source AS ENUM ('MANUAL', 'AUTO')")
    op.execute("CREATE TYPE signal_action AS ENUM ('BUY', 'SELL', 'HOLD')")

    # ------------------------------------------------------------------
    # portfolios
    # ------------------------------------------------------------------
    op.create_table(
        "portfolios",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("cash_balance", sa.Numeric(18, 4), nullable=False),
        sa.Column("initial_balance", sa.Numeric(18, 4), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )

    # ------------------------------------------------------------------
    # ai_signals  (no FK deps)
    # ------------------------------------------------------------------
    op.create_table(
        "ai_signals",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("symbol", sa.String(10), nullable=False),
        sa.Column(
            "action",
            sa.Enum("BUY", "SELL", "HOLD", name="signal_action", create_type=False),
            nullable=False,
        ),
        sa.Column("confidence", sa.Numeric(5, 4), nullable=False),
        sa.Column("rationale", sa.Text, nullable=False),
        sa.Column("price_at_signal", sa.Numeric(18, 4), nullable=False),
        sa.Column("model_id", sa.String(100), nullable=False),
        sa.Column(
            "generated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_ai_signals_symbol", "ai_signals", ["symbol"])
    op.create_index("ix_ai_signals_generated_at", "ai_signals", ["generated_at"])

    # ------------------------------------------------------------------
    # watchlist
    # ------------------------------------------------------------------
    op.create_table(
        "watchlist",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("symbol", sa.String(10), nullable=False),
        sa.Column("name", sa.String(200), nullable=True),
        sa.Column("notes", sa.Text, nullable=True),
        sa.Column(
            "added_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("symbol", name="uq_watchlist_symbol"),
    )
    op.create_index("ix_watchlist_symbol", "watchlist", ["symbol"])

    # ------------------------------------------------------------------
    # positions  (FK → portfolios)
    # ------------------------------------------------------------------
    op.create_table(
        "positions",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("portfolio_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("symbol", sa.String(10), nullable=False),
        sa.Column("qty", sa.Numeric(18, 6), nullable=False),
        sa.Column("avg_cost", sa.Numeric(18, 4), nullable=False),
        sa.Column("current_price", sa.Numeric(18, 4), nullable=True),
        sa.Column(
            "opened_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["portfolio_id"], ["portfolios.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_positions_portfolio_id", "positions", ["portfolio_id"])
    op.create_index("ix_positions_symbol", "positions", ["symbol"])
    op.create_index(
        "ix_positions_portfolio_symbol",
        "positions",
        ["portfolio_id", "symbol"],
        unique=True,
    )

    # ------------------------------------------------------------------
    # trades  (FK → portfolios, FK → ai_signals)
    # ------------------------------------------------------------------
    op.create_table(
        "trades",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("portfolio_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("symbol", sa.String(10), nullable=False),
        sa.Column(
            "side",
            sa.Enum("BUY", "SELL", name="trade_side", create_type=False),
            nullable=False,
        ),
        sa.Column("qty", sa.Numeric(18, 6), nullable=False),
        sa.Column("price", sa.Numeric(18, 4), nullable=False),
        sa.Column("total_amount", sa.Numeric(18, 4), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "PENDING", "FILLED", "CANCELLED", "REJECTED",
                name="trade_status",
                create_type=False,
            ),
            nullable=False,
        ),
        sa.Column(
            "source",
            sa.Enum("MANUAL", "AUTO", name="trade_source", create_type=False),
            nullable=False,
        ),
        sa.Column("ai_signal_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("notes", sa.Text, nullable=True),
        sa.Column("executed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["portfolio_id"], ["portfolios.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["ai_signal_id"], ["ai_signals.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_trades_portfolio_id", "trades", ["portfolio_id"])
    op.create_index("ix_trades_symbol", "trades", ["symbol"])
    op.create_index("ix_trades_ai_signal_id", "trades", ["ai_signal_id"])
    op.create_index("ix_trades_created_at", "trades", ["created_at"])

    # ------------------------------------------------------------------
    # guardrail_configs
    # ------------------------------------------------------------------
    op.create_table(
        "guardrail_configs",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("rule_name", sa.String(100), nullable=False),
        sa.Column("value", sa.Numeric(18, 6), nullable=False),
        sa.Column("enabled", sa.Boolean, nullable=False),
        sa.Column("description", sa.Text, nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("rule_name", name="uq_guardrail_configs_rule_name"),
    )
    op.create_index("ix_guardrail_configs_rule_name", "guardrail_configs", ["rule_name"])

    # ------------------------------------------------------------------
    # guardrail_logs  (FK → trades, portfolios)
    # ------------------------------------------------------------------
    op.create_table(
        "guardrail_logs",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("rule_name", sa.String(100), nullable=False),
        sa.Column(
            "triggered_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("reason", sa.Text, nullable=False),
        sa.Column("trade_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("portfolio_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("extra", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.ForeignKeyConstraint(["trade_id"], ["trades.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["portfolio_id"], ["portfolios.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_guardrail_logs_rule_name", "guardrail_logs", ["rule_name"])
    op.create_index("ix_guardrail_logs_triggered_at", "guardrail_logs", ["triggered_at"])
    op.create_index("ix_guardrail_logs_trade_id", "guardrail_logs", ["trade_id"])
    op.create_index("ix_guardrail_logs_portfolio_id", "guardrail_logs", ["portfolio_id"])


def downgrade() -> None:
    op.drop_table("guardrail_logs")
    op.drop_table("guardrail_configs")
    op.drop_table("trades")
    op.drop_table("positions")
    op.drop_table("watchlist")
    op.drop_table("ai_signals")
    op.drop_table("portfolios")

    op.execute("DROP TYPE IF EXISTS signal_action")
    op.execute("DROP TYPE IF EXISTS trade_source")
    op.execute("DROP TYPE IF EXISTS trade_status")
    op.execute("DROP TYPE IF EXISTS trade_side")
