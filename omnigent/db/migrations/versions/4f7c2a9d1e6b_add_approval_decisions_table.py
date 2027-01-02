"""add approval_decisions table

Revision ID: 4f7c2a9d1e6b
Revises: 42a1b2c3d4e5
Create Date: 2026-11-10 00:00:00.000000

Adds the ``approval_decisions`` table for the Approval Center. Each row binds
an actor's decision to the exact pending payload digest and records the
execution outcome. Concurrent or replayed decisions collide on the unique
``(workspace_id, session_id, elicitation_id, payload_digest)`` key, while a
changed payload gets a new digest and therefore needs a new decision.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import VARBINARY

from omnigent.db.db_models import Uuid16

revision: str = "4f7c2a9d1e6b"
down_revision: str | None = "42a1b2c3d4e5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ENVELOPE_BYTES = 16_383
_ENVELOPE = sa.LargeBinary().with_variant(VARBINARY(_ENVELOPE_BYTES), "mysql")

_SQLITE_CHECKS: tuple[tuple[str, str], ...] = (
    (
        "workspace_id IS NULL OR typeof(workspace_id) = 'integer'",
        "ck_approval_decisions_workspace_id_integer",
    ),
    (
        "created_at IS NULL OR typeof(created_at) = 'integer'",
        "ck_approval_decisions_created_at_integer",
    ),
    (
        "updated_at IS NULL OR typeof(updated_at) = 'integer'",
        "ck_approval_decisions_updated_at_integer",
    ),
    ("length(CAST(id AS BLOB)) = 16", "ck_approval_decisions_id_uuid"),
)


def _sqlite_checks() -> list[sa.CheckConstraint]:
    if op.get_bind().dialect.name not in {"sqlite", "cloudflare_d1"}:
        return []
    return [sa.CheckConstraint(expr, name=name) for expr, name in _SQLITE_CHECKS]


def upgrade() -> None:
    """Create the ``approval_decisions`` table and its indexes."""
    op.create_table(
        "approval_decisions",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("session_id", sa.String(64), nullable=False),
        sa.Column("elicitation_id", sa.String(255), nullable=False),
        sa.Column("payload_digest", sa.String(64), nullable=False),
        sa.Column("decision", sa.String(32), nullable=False),
        sa.Column("actor", sa.String(128), nullable=False),
        sa.Column("comment", sa.String(2000), nullable=True),
        sa.Column("required_approver", sa.String(32), nullable=False),
        sa.Column("risk", sa.String(32), nullable=False),
        sa.Column("target", _ENVELOPE, nullable=False),
        sa.Column("execution_status", sa.String(32), nullable=False),
        sa.Column("execution_result", _ENVELOPE, nullable=True),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        sa.CheckConstraint(
            "decision IN ('approve', 'deny', 'request_changes', 'cancel')",
            name="ck_approval_decisions_decision",
        ),
        sa.CheckConstraint(
            "execution_status IN ('pending', 'succeeded', 'failed', 'disconnected')",
            name="ck_approval_decisions_execution_status",
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "session_id",
            "elicitation_id",
            "payload_digest",
            name="uq_approval_decisions_action_digest",
        ),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
        *_sqlite_checks(),
    )
    op.create_index(
        "ix_approval_decisions_session_elicitation",
        "approval_decisions",
        ["workspace_id", "session_id", "elicitation_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_approval_decisions_actor_created",
        "approval_decisions",
        ["workspace_id", "actor", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    """Drop the ``approval_decisions`` table."""
    op.drop_index("ix_approval_decisions_actor_created", table_name="approval_decisions")
    op.drop_index("ix_approval_decisions_session_elicitation", table_name="approval_decisions")
    op.drop_table("approval_decisions")
