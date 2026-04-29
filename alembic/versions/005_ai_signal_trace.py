"""Add AI signal trace/observability columns

Revision ID: 005
Revises: 004
Create Date: 2026-04-29 00:00:00.000000

Adds 12 new columns to the ``ai_signals`` table for full signal traceability:
  snapshot_id           – FK to market_snapshots.id (nullable)
  prompt_version        – SHA-256 prefix of the system prompt (VARCHAR 50, nullable)
  raw_response          – Full Anthropic Message object (JSONB, nullable)
  parsed_output         – Validated SignalSchema dict (JSONB, nullable)
  input_tokens          – Input token count (INTEGER, nullable)
  output_tokens         – Output token count (INTEGER, nullable)
  cache_creation_tokens – Prompt-cache write tokens (INTEGER, nullable)
  cache_read_tokens     – Prompt-cache read tokens (INTEGER, nullable)
  request_metadata      – Model/max_tokens/timestamp (JSONB, nullable)
  validation_passed     – Pydantic validation success (BOOLEAN NOT NULL DEFAULT TRUE)
  guardrail_result      – Serialised EvaluationResult (JSONB, nullable)
  trade_id              – FK to trades.id (nullable)

All new columns except ``validation_passed`` are nullable so that existing rows
are unaffected and the migration requires no backfill.  The underlying DB column
types for the original float→Decimal ORM change (Numeric) are unchanged — no
migration is needed for that conversion.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = "005"
down_revision = "004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # snapshot_id — nullable FK to market_snapshots.id
    op.add_column(
        "ai_signals",
        sa.Column(
            "snapshot_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
        ),
    )
    op.create_foreign_key(
        "fk_ai_signals_snapshot_id",
        "ai_signals",
        "market_snapshots",
        ["snapshot_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_ai_signals_snapshot_id", "ai_signals", ["snapshot_id"])

    # prompt_version — short hash of the system prompt text
    op.add_column(
        "ai_signals",
        sa.Column("prompt_version", sa.String(50), nullable=True),
    )

    # raw_response — full Anthropic Message serialised as JSONB
    op.add_column(
        "ai_signals",
        sa.Column("raw_response", postgresql.JSONB(), nullable=True),
    )

    # parsed_output — validated SignalSchema dict
    op.add_column(
        "ai_signals",
        sa.Column("parsed_output", postgresql.JSONB(), nullable=True),
    )

    # Token usage fields
    op.add_column(
        "ai_signals",
        sa.Column("input_tokens", sa.Integer(), nullable=True),
    )
    op.add_column(
        "ai_signals",
        sa.Column("output_tokens", sa.Integer(), nullable=True),
    )
    op.add_column(
        "ai_signals",
        sa.Column("cache_creation_tokens", sa.Integer(), nullable=True),
    )
    op.add_column(
        "ai_signals",
        sa.Column("cache_read_tokens", sa.Integer(), nullable=True),
    )

    # request_metadata — model name, max_tokens, timestamp
    op.add_column(
        "ai_signals",
        sa.Column("request_metadata", postgresql.JSONB(), nullable=True),
    )

    # validation_passed — NOT NULL with default TRUE
    op.add_column(
        "ai_signals",
        sa.Column(
            "validation_passed",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )

    # guardrail_result — serialised EvaluationResult (set after guardrail evaluation)
    op.add_column(
        "ai_signals",
        sa.Column("guardrail_result", postgresql.JSONB(), nullable=True),
    )

    # trade_id — nullable FK to trades.id
    op.add_column(
        "ai_signals",
        sa.Column(
            "trade_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
        ),
    )
    op.create_foreign_key(
        "fk_ai_signals_trade_id",
        "ai_signals",
        "trades",
        ["trade_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_ai_signals_trade_id", "ai_signals", ["trade_id"])


def downgrade() -> None:
    # Remove FK constraints and indexes before dropping columns.
    op.drop_index("ix_ai_signals_trade_id", table_name="ai_signals")
    op.drop_constraint("fk_ai_signals_trade_id", "ai_signals", type_="foreignkey")
    op.drop_column("ai_signals", "trade_id")

    op.drop_column("ai_signals", "guardrail_result")
    op.drop_column("ai_signals", "validation_passed")
    op.drop_column("ai_signals", "request_metadata")
    op.drop_column("ai_signals", "cache_read_tokens")
    op.drop_column("ai_signals", "cache_creation_tokens")
    op.drop_column("ai_signals", "output_tokens")
    op.drop_column("ai_signals", "input_tokens")
    op.drop_column("ai_signals", "parsed_output")
    op.drop_column("ai_signals", "raw_response")
    op.drop_column("ai_signals", "prompt_version")

    op.drop_index("ix_ai_signals_snapshot_id", table_name="ai_signals")
    op.drop_constraint("fk_ai_signals_snapshot_id", "ai_signals", type_="foreignkey")
    op.drop_column("ai_signals", "snapshot_id")
