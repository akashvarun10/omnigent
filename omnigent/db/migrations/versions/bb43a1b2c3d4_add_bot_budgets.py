"""add bot budgets: usage ledger, reservations, warnings, overrides

Revision ID: bb43a1b2c3d4
Revises: m40a1b2c3d4e
Create Date: 2026-08-16 00:00:00.000000

Adds four additive tables backing per-bot spending ceilings:
``bot_usage_ledger`` (deduplicated usage receipts), ``bot_budget_reservations``
(atomic pre-dispatch holds), ``bot_budget_warnings`` (threshold history), and
``bot_budget_overrides`` (temporary bot/task limit overrides). No existing
tables or rows are changed; budgets default to no enforced cap and report-only
mode.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.db_models import Uuid16

revision: str = "bb43a1b2c3d4"
down_revision: str | None = "m40a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the bot budget tables."""
    op.create_table(
        "bot_usage_ledger",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("user_id", sa.String(128), nullable=False),
        sa.Column("bot_id", sa.String(64), nullable=True),
        sa.Column("session_id", sa.String(64), nullable=True),
        sa.Column("task_id", sa.String(128), nullable=True),
        sa.Column("parent_run_id", sa.String(64), nullable=True),
        sa.Column("provider_request_id", sa.String(256), nullable=True),
        sa.Column("reservation_id", sa.String(64), nullable=True),
        sa.Column("cost_usd", sa.Float(), nullable=True),
        sa.Column("tokens", sa.BigInteger(), nullable=True),
        sa.Column("value_kind", sa.String(16), nullable=False),
        sa.Column("day_key", sa.String(10), nullable=False),
        sa.Column("timezone", sa.String(64), nullable=False, server_default="UTC"),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.CheckConstraint(
            "value_kind IN ('billed', 'estimated', 'unknown')",
            name="ck_bot_usage_ledger_value_kind",
        ),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
        sa.UniqueConstraint(
            "workspace_id",
            "user_id",
            "provider_request_id",
            name="uq_bot_usage_ledger_provider_request",
        ),
    )
    op.create_index(
        "ix_bot_usage_ledger_user_bot_time",
        "bot_usage_ledger",
        ["workspace_id", "user_id", "bot_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_bot_usage_ledger_user_session",
        "bot_usage_ledger",
        ["workspace_id", "user_id", "session_id"],
        unique=False,
    )
    op.create_index(
        "ix_bot_usage_ledger_user_task",
        "bot_usage_ledger",
        ["workspace_id", "user_id", "task_id"],
        unique=False,
    )

    op.create_table(
        "bot_budget_reservations",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("user_id", sa.String(128), nullable=False),
        sa.Column("bot_id", sa.String(64), nullable=False),
        sa.Column("session_id", sa.String(64), nullable=True),
        sa.Column("task_id", sa.String(128), nullable=True),
        sa.Column("parent_run_id", sa.String(64), nullable=True),
        sa.Column("provider_request_id", sa.String(256), nullable=True),
        sa.Column("estimated_cost_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("estimated_tokens", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(16), nullable=False, server_default="reserved"),
        sa.Column("actual_cost_usd", sa.Float(), nullable=True),
        sa.Column("actual_tokens", sa.BigInteger(), nullable=True),
        sa.Column("value_kind", sa.String(16), nullable=True),
        sa.Column("day_key", sa.String(10), nullable=False),
        sa.Column("timezone", sa.String(64), nullable=False, server_default="UTC"),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("expires_at", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        sa.CheckConstraint(
            "status IN ('reserved', 'committed', 'released', 'expired')",
            name="ck_bot_budget_reservations_status",
        ),
        sa.CheckConstraint(
            "value_kind IS NULL OR value_kind IN ('billed', 'estimated', 'unknown')",
            name="ck_bot_budget_reservations_value_kind",
        ),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
    )
    op.create_index(
        "ix_bot_budget_reservations_active",
        "bot_budget_reservations",
        ["workspace_id", "user_id", "bot_id", "status", "expires_at"],
        unique=False,
    )
    op.create_index(
        "ix_bot_budget_reservations_session",
        "bot_budget_reservations",
        ["workspace_id", "user_id", "session_id", "status"],
        unique=False,
    )

    op.create_table(
        "bot_budget_warnings",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("user_id", sa.String(128), nullable=False),
        sa.Column("bot_id", sa.String(64), nullable=False),
        sa.Column("task_id", sa.String(128), nullable=True),
        sa.Column("day_key", sa.String(10), nullable=False),
        sa.Column("metric", sa.String(16), nullable=False),
        sa.Column("threshold_value", sa.Float(), nullable=False),
        sa.Column("observed_value", sa.Float(), nullable=False),
        sa.Column("resets_at", sa.BigInteger(), nullable=False),
        sa.Column("dedupe_key", sa.String(512), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
        sa.UniqueConstraint(
            "workspace_id",
            "user_id",
            "dedupe_key",
            name="uq_bot_budget_warnings_dedupe",
        ),
    )
    op.create_index(
        "ix_bot_budget_warnings_bot_day",
        "bot_budget_warnings",
        ["workspace_id", "user_id", "bot_id", "day_key", "created_at"],
        unique=False,
    )

    op.create_table(
        "bot_budget_overrides",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("user_id", sa.String(128), nullable=False),
        sa.Column("bot_id", sa.String(64), nullable=False),
        sa.Column("task_id", sa.String(128), nullable=True),
        sa.Column("daily_cost_limit_usd", sa.Float(), nullable=True),
        sa.Column("daily_token_limit", sa.BigInteger(), nullable=True),
        sa.Column("reason", sa.String(512), nullable=False, server_default=""),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("expires_at", sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
    )
    op.create_index(
        "ix_bot_budget_overrides_bot",
        "bot_budget_overrides",
        ["workspace_id", "user_id", "bot_id", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    """Drop the bot budget tables."""
    op.drop_index("ix_bot_budget_overrides_bot", table_name="bot_budget_overrides")
    op.drop_table("bot_budget_overrides")
    op.drop_index("ix_bot_budget_warnings_bot_day", table_name="bot_budget_warnings")
    op.drop_table("bot_budget_warnings")
    op.drop_index("ix_bot_budget_reservations_session", table_name="bot_budget_reservations")
    op.drop_index("ix_bot_budget_reservations_active", table_name="bot_budget_reservations")
    op.drop_table("bot_budget_reservations")
    op.drop_index("ix_bot_usage_ledger_user_task", table_name="bot_usage_ledger")
    op.drop_index("ix_bot_usage_ledger_user_session", table_name="bot_usage_ledger")
    op.drop_index("ix_bot_usage_ledger_user_bot_time", table_name="bot_usage_ledger")
    op.drop_table("bot_usage_ledger")
