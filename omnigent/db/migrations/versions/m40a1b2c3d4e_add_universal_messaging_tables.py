"""Add the universal messaging tables.

Revision ID: m40a1b2c3d4e
Revises: 3fd1939f09ed
Create Date: 2026-12-01 00:00:00.000000

Adds server-side storage for messaging channel settings, explicit account
pairing, thread-to-session mappings, inbound event deduplication and the
outbound delivery ledger. No existing table is modified.

Deployment order: apply this schema before enabling ``universal_messaging``.
Application code gated off reads or writes none of these tables, so older
servers and mixed fleets can run beside it. An older server started after this
revision refuses the revision it does not know.

Rollback: turn off ``universal_messaging`` on every server, downgrade to
``3fd1939f09ed`` with a build that knows it, then start the older release. The
downgrade drops all six tables and their stored channels, pairings, mappings,
event dedupe records and delivery receipts. Channel state can be re-created by
pairing again; unsent deliveries are lost, which is accepted for the pilot.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "m40a1b2c3d4e"
down_revision: str | None = "3fd1939f09ed"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    """Create the universal messaging tables and indexes."""
    op.create_table(
        "messaging_channels",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("owner_user_id", sa.String(length=128), nullable=False),
        sa.Column("bot_id", sa.String(length=64), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("external_workspace_id", sa.String(length=128), nullable=False),
        sa.Column("external_channel_id", sa.String(length=128), nullable=False),
        sa.Column("channel_type", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("settings_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
        sa.UniqueConstraint(
            "workspace_id",
            "provider",
            "external_workspace_id",
            "external_channel_id",
            "bot_id",
            name="uq_messaging_channels_destination",
        ),
    )
    op.create_index(
        "ix_messaging_channels_owner",
        "messaging_channels",
        ["workspace_id", "owner_user_id", "bot_id", "id"],
    )
    op.create_index(
        "ix_messaging_channels_lookup",
        "messaging_channels",
        [
            "workspace_id",
            "provider",
            "external_workspace_id",
            "external_channel_id",
            "status",
            "id",
        ],
    )

    op.create_table(
        "messaging_pairings",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("owner_user_id", sa.String(length=128), nullable=False),
        sa.Column("bot_id", sa.String(length=64), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("external_workspace_id", sa.String(length=128), nullable=False),
        sa.Column("external_user_id", sa.String(length=128), nullable=False),
        sa.Column("external_channel_id", sa.String(length=128), nullable=True),
        sa.Column("display_name", sa.String(length=128), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        sa.Column("revoked_at", sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
        sa.UniqueConstraint(
            "workspace_id",
            "provider",
            "external_workspace_id",
            "external_user_id",
            name="uq_messaging_pairings_sender",
        ),
    )
    op.create_index(
        "ix_messaging_pairings_owner",
        "messaging_pairings",
        ["workspace_id", "owner_user_id", "bot_id", "id"],
    )

    op.create_table(
        "messaging_pairing_codes",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("code_hash", sa.String(length=64), nullable=False),
        sa.Column("owner_user_id", sa.String(length=128), nullable=False),
        sa.Column("bot_id", sa.String(length=64), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("external_workspace_id", sa.String(length=128), nullable=False),
        sa.Column("external_channel_id", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("expires_at", sa.BigInteger(), nullable=False),
        sa.Column("consumed_at", sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint("workspace_id", "code_hash"),
    )
    op.create_index(
        "ix_messaging_pairing_codes_expiry",
        "messaging_pairing_codes",
        ["expires_at", "workspace_id", "code_hash"],
    )

    op.create_table(
        "messaging_threads",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("mapping_key", sa.String(length=64), nullable=False),
        sa.Column("owner_user_id", sa.String(length=128), nullable=False),
        sa.Column("bot_id", sa.String(length=64), nullable=False),
        sa.Column("pairing_id", sa.String(length=64), nullable=False),
        sa.Column("channel_id", sa.String(length=64), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("external_workspace_id", sa.String(length=128), nullable=False),
        sa.Column("external_channel_id", sa.String(length=128), nullable=False),
        sa.Column("thread_key", sa.String(length=256), nullable=False),
        sa.Column("channel_type", sa.String(length=32), nullable=False),
        sa.Column("session_scope", sa.String(length=16), nullable=False),
        sa.Column("session_id", sa.String(length=128), nullable=False),
        sa.Column("last_order_ms", sa.BigInteger(), nullable=True),
        sa.Column("last_order_event_id", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
        sa.UniqueConstraint("workspace_id", "mapping_key", name="uq_messaging_threads_mapping"),
    )
    op.create_index(
        "ix_messaging_threads_owner",
        "messaging_threads",
        ["workspace_id", "owner_user_id", "bot_id", "updated_at", "id"],
    )
    op.create_index(
        "ix_messaging_threads_session",
        "messaging_threads",
        ["workspace_id", "session_id", "updated_at", "id"],
    )

    op.create_table(
        "messaging_events",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("event_id", sa.String(length=128), nullable=False),
        sa.Column("owner_user_id", sa.String(length=128), nullable=True),
        sa.Column("channel_id", sa.String(length=64), nullable=True),
        sa.Column("pairing_id", sa.String(length=64), nullable=True),
        sa.Column("kind", sa.String(length=32), nullable=True),
        sa.Column("outcome", sa.String(length=64), nullable=True),
        sa.Column("detail_json", sa.Text(), nullable=True),
        sa.Column("received_at", sa.BigInteger(), nullable=False),
        sa.Column("expires_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "provider", "event_id"),
    )
    op.create_index(
        "ix_messaging_events_expiry",
        "messaging_events",
        ["expires_at", "workspace_id", "provider", "event_id"],
    )

    op.create_table(
        "messaging_deliveries",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("owner_user_id", sa.String(length=128), nullable=False),
        sa.Column("bot_id", sa.String(length=64), nullable=False),
        sa.Column("channel_id", sa.String(length=64), nullable=False),
        sa.Column("pairing_id", sa.String(length=64), nullable=True),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("external_workspace_id", sa.String(length=128), nullable=False),
        sa.Column("external_channel_id", sa.String(length=128), nullable=False),
        sa.Column("thread_key", sa.String(length=256), nullable=True),
        sa.Column("reply_to_message_id", sa.String(length=128), nullable=True),
        sa.Column("delivery_key", sa.String(length=128), nullable=False),
        sa.Column("operation", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("max_attempts", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", sa.BigInteger(), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("content_digest", sa.String(length=64), nullable=False),
        sa.Column("provider_message_id", sa.String(length=128), nullable=True),
        sa.Column("last_error_code", sa.String(length=64), nullable=True),
        sa.Column("last_http_status", sa.Integer(), nullable=True),
        sa.Column("receipt_status", sa.String(length=16), nullable=True),
        sa.Column("receipt_updated_at", sa.BigInteger(), nullable=True),
        sa.Column("expires_at", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
        sa.UniqueConstraint(
            "workspace_id",
            "provider",
            "delivery_key",
            name="uq_messaging_deliveries_key",
        ),
    )
    op.create_index(
        "ix_messaging_deliveries_due",
        "messaging_deliveries",
        ["workspace_id", "status", "next_attempt_at", "id"],
    )
    op.create_index(
        "ix_messaging_deliveries_channel_hour",
        "messaging_deliveries",
        ["workspace_id", "channel_id", "created_at", "id"],
    )
    op.create_index(
        "ix_messaging_deliveries_message",
        "messaging_deliveries",
        ["workspace_id", "channel_id", "provider_message_id", "id"],
    )
    op.create_index(
        "ix_messaging_deliveries_provider_message",
        "messaging_deliveries",
        ["workspace_id", "provider", "provider_message_id", "id"],
    )
    op.create_index(
        "ix_messaging_deliveries_owner",
        "messaging_deliveries",
        ["workspace_id", "owner_user_id", "bot_id", "channel_id", "id"],
    )
    op.create_index(
        "ix_messaging_deliveries_expiry",
        "messaging_deliveries",
        ["expires_at", "workspace_id", "id"],
    )


def downgrade() -> None:
    """Drop the universal messaging tables and their stored pilot state."""
    op.drop_index("ix_messaging_deliveries_expiry", table_name="messaging_deliveries")
    op.drop_index("ix_messaging_deliveries_owner", table_name="messaging_deliveries")
    op.drop_index("ix_messaging_deliveries_provider_message", table_name="messaging_deliveries")
    op.drop_index("ix_messaging_deliveries_message", table_name="messaging_deliveries")
    op.drop_index("ix_messaging_deliveries_channel_hour", table_name="messaging_deliveries")
    op.drop_index("ix_messaging_deliveries_due", table_name="messaging_deliveries")
    op.drop_table("messaging_deliveries")
    op.drop_index("ix_messaging_events_expiry", table_name="messaging_events")
    op.drop_table("messaging_events")
    op.drop_index("ix_messaging_threads_owner", table_name="messaging_threads")
    op.drop_index("ix_messaging_threads_session", table_name="messaging_threads")
    op.drop_table("messaging_threads")
    op.drop_index("ix_messaging_pairing_codes_expiry", table_name="messaging_pairing_codes")
    op.drop_table("messaging_pairing_codes")
    op.drop_index("ix_messaging_pairings_owner", table_name="messaging_pairings")
    op.drop_table("messaging_pairings")
    op.drop_index("ix_messaging_channels_lookup", table_name="messaging_channels")
    op.drop_index("ix_messaging_channels_owner", table_name="messaging_channels")
    op.drop_table("messaging_channels")
