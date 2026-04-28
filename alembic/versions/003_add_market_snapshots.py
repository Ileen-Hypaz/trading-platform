"""add market_snapshots table

Revision ID: 003
Revises: 002
Create Date: 2026-04-28 00:02:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "003"
down_revision: str | None = "002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "market_snapshots",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("symbol", sa.String(10), nullable=False),
        sa.Column(
            "captured_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("price", sa.Numeric(18, 4), nullable=False),
        # Latest scalar indicator values
        sa.Column("sma_20", sa.Numeric(18, 4), nullable=True),
        sa.Column("ema_20", sa.Numeric(18, 4), nullable=True),
        sa.Column("rsi_14", sa.Numeric(18, 4), nullable=True),
        sa.Column("macd_value", sa.Numeric(18, 4), nullable=True),
        sa.Column("macd_signal", sa.Numeric(18, 4), nullable=True),
        sa.Column("macd_histogram", sa.Numeric(18, 4), nullable=True),
        sa.Column("bb_upper", sa.Numeric(18, 4), nullable=True),
        sa.Column("bb_middle", sa.Numeric(18, 4), nullable=True),
        sa.Column("bb_lower", sa.Numeric(18, 4), nullable=True),
        # Aggregate sentiment
        sa.Column("sentiment_score", sa.Numeric(5, 4), nullable=True),
        sa.Column("sentiment_label", sa.String(50), nullable=True),
        sa.Column("news_count", sa.Integer, nullable=False, server_default=sa.text("0")),
        # Full rich context for AI engine
        sa.Column(
            "raw_indicators",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column(
            "raw_news",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_market_snapshots_symbol", "market_snapshots", ["symbol"])
    op.create_index("ix_market_snapshots_captured_at", "market_snapshots", ["captured_at"])
    # Composite index supports efficient "latest snapshot for symbol" queries
    op.create_index(
        "ix_market_snapshots_symbol_captured_at",
        "market_snapshots",
        ["symbol", "captured_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_market_snapshots_symbol_captured_at", table_name="market_snapshots")
    op.drop_index("ix_market_snapshots_captured_at", table_name="market_snapshots")
    op.drop_index("ix_market_snapshots_symbol", table_name="market_snapshots")
    op.drop_table("market_snapshots")
