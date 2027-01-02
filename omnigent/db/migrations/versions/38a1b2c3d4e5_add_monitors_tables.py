"""add proactive monitors tables

Revision ID: 38a1b2c3d4e5
Revises: 3fd1939f09ed
Create Date: 2026-08-12 00:00:00.000000

Adds ``monitors``, ``monitor_observations``, and ``monitor_events`` for
scheduled/webhook monitoring, normalized observations with source evidence, and
deduplicated alert events. Additive only; code using these tables is gated on
the monitor store being configured.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import VARBINARY

from omnigent.db.db_models import Uuid16

revision: str = "38a1b2c3d4e5"
down_revision: str | None = "3fd1939f09ed"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ENVELOPE_BYTES = 16_383
_ENVELOPE = sa.LargeBinary().with_variant(VARBINARY(_ENVELOPE_BYTES), "mysql")


def upgrade() -> None:
    """Create the monitor tables and indexes."""
    op.create_table(
        "monitors",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("user_id", sa.String(128), nullable=False),
        sa.Column("name", sa.String(256), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("source_type", sa.String(32), nullable=False),
        sa.Column("source_config", _ENVELOPE, nullable=False),
        sa.Column("extraction", _ENVELOPE, nullable=False),
        sa.Column("comparison", sa.String(32), nullable=False),
        sa.Column("threshold", sa.Float(), nullable=True),
        sa.Column("quiet_hours", _ENVELOPE, nullable=True),
        sa.Column("timezone", sa.String(64), nullable=False),
        sa.Column("cooldown_seconds", sa.Integer(), nullable=False),
        sa.Column("delivery", _ENVELOPE, nullable=False),
        sa.Column("schedule_rrule", sa.String(512), nullable=True),
        sa.Column("next_check_at", sa.BigInteger(), nullable=True),
        sa.Column("webhook_secret", sa.String(256), nullable=True),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=True),
        sa.Column("last_check_at", sa.BigInteger(), nullable=True),
        sa.Column("last_status", sa.String(16), nullable=True),
        sa.Column("last_error", sa.String(1024), nullable=True),
        sa.Column("last_value", sa.Float(), nullable=True),
        sa.Column("last_value_text", sa.String(1024), nullable=True),
        sa.Column("last_successful_at", sa.BigInteger(), nullable=True),
        sa.Column("condition_active", sa.Boolean(), nullable=False),
        sa.Column("armed", sa.Boolean(), nullable=False),
        sa.Column("last_alerted_at", sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
    )
    op.create_index(
        "ix_monitors_user_created",
        "monitors",
        ["workspace_id", "user_id", "created_at", "id"],
        unique=False,
    )
    op.create_index(
        "ix_monitors_state_schedule",
        "monitors",
        ["workspace_id", "state", "next_check_at", "id"],
        unique=False,
    )

    op.create_table(
        "monitor_observations",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("monitor_id", Uuid16(), nullable=False),
        sa.Column("observed_at", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("value", sa.Float(), nullable=True),
        sa.Column("value_text", sa.String(1024), nullable=True),
        sa.Column("source_url", sa.String(2048), nullable=True),
        sa.Column("evidence", _ENVELOPE, nullable=True),
        sa.Column("error", sa.String(1024), nullable=True),
        sa.Column("dedupe_key", sa.String(256), nullable=True),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
    )
    op.create_index(
        "ix_monitor_observations_monitor_observed",
        "monitor_observations",
        ["workspace_id", "monitor_id", "observed_at", "id"],
        unique=False,
    )
    op.create_index(
        "uq_monitor_observations_monitor_dedupe",
        "monitor_observations",
        ["workspace_id", "monitor_id", "dedupe_key"],
        unique=True,
    )

    op.create_table(
        "monitor_events",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("monitor_id", Uuid16(), nullable=False),
        sa.Column("event_key", sa.String(256), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("observed_at", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("previous_value", sa.Float(), nullable=True),
        sa.Column("new_value", sa.Float(), nullable=True),
        sa.Column("threshold", sa.Float(), nullable=True),
        sa.Column("summary", sa.String(1024), nullable=True),
        sa.Column("source_url", sa.String(2048), nullable=True),
        sa.Column("observation_id", Uuid16(), nullable=True),
        sa.Column("delivery_status", sa.String(32), nullable=False),
        sa.Column("delivered_at", sa.BigInteger(), nullable=True),
        sa.Column("deliver_after", sa.BigInteger(), nullable=True),
        sa.Column("inbox_item_id", Uuid16(), nullable=True),
        sa.Column("delivery_error", sa.String(1024), nullable=True),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
    )
    op.create_index(
        "uq_monitor_events_monitor_event_key",
        "monitor_events",
        ["workspace_id", "monitor_id", "event_key"],
        unique=True,
    )
    op.create_index(
        "ix_monitor_events_monitor_observed",
        "monitor_events",
        ["workspace_id", "monitor_id", "observed_at", "id"],
        unique=False,
    )


def downgrade() -> None:
    """Drop the monitor tables."""
    op.drop_index("ix_monitor_events_monitor_observed", table_name="monitor_events")
    op.drop_index("uq_monitor_events_monitor_event_key", table_name="monitor_events")
    op.drop_table("monitor_events")
    op.drop_index("uq_monitor_observations_monitor_dedupe", table_name="monitor_observations")
    op.drop_index("ix_monitor_observations_monitor_observed", table_name="monitor_observations")
    op.drop_table("monitor_observations")
    op.drop_index("ix_monitors_state_schedule", table_name="monitors")
    op.drop_index("ix_monitors_user_created", table_name="monitors")
    op.drop_table("monitors")
