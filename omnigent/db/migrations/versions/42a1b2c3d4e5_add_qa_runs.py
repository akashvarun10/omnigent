"""Add isolated engineering QA runs and reports.

Revision ID: 42a1b2c3d4e5
Revises: 38a1b2c3d4e5
Create Date: 2026-01-02 00:00:00.000000

Adds ``qa_runs``: one row per repository, pull request and tested head SHA.
The table stores routing metadata, deduplication keys, supersession state, the
resolved check configuration and the report payload in bounded JSON envelopes.
Rows are scoped by ``workspace_id`` and owner, with no database-level foreign
keys (schema Rule R032) and no database defaults.

Additive; no existing data changes. Deploy the migration before enabling the
default-off ``engineering_qa`` feature on servers that write rows. An older
build refuses to start against this revision, so rollback requires downgrading
with a build that knows this revision and stopping newer servers first.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import VARBINARY

from omnigent.db.db_models import QA_MAX_STORED_BYTES, Uuid16

revision: str = "42a1b2c3d4e5"
down_revision: str | None = "38a1b2c3d4e5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "qa_runs"
_ENVELOPE = sa.LargeBinary().with_variant(VARBINARY(QA_MAX_STORED_BYTES), "mysql")


def upgrade() -> None:
    """Create ``qa_runs`` and its dedupe, supersession and listing indexes."""
    op.create_table(
        _TABLE,
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("user_id", sa.String(128), nullable=False),
        sa.Column("repository", sa.String(512), nullable=False),
        sa.Column("pull_request_number", sa.Integer(), nullable=True),
        sa.Column("base_sha", sa.String(64), nullable=False),
        sa.Column("head_sha", sa.String(64), nullable=False),
        sa.Column("trigger", sa.String(32), nullable=False),
        sa.Column("event_id", sa.String(128), nullable=True),
        sa.Column("dedupe_key", sa.String(64), nullable=False),
        sa.Column("trusted", sa.Boolean(), nullable=False),
        sa.Column("fork_repository", sa.String(512), nullable=True),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("verdict", sa.String(32), nullable=True),
        sa.Column("approved", sa.Boolean(), nullable=False),
        sa.Column("stale", sa.Boolean(), nullable=False),
        sa.Column("stale_reason", sa.String(255), nullable=True),
        sa.Column("previous_run_id", Uuid16(), nullable=True),
        sa.Column("check_config", _ENVELOPE, nullable=True),
        sa.Column("config_digest", sa.String(64), nullable=True),
        sa.Column("report", _ENVELOPE, nullable=True),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        sa.Column("started_at", sa.BigInteger(), nullable=True),
        sa.Column("completed_at", sa.BigInteger(), nullable=True),
        sa.Column("pr_updated_at", sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
    )
    op.create_index(
        "uq_qa_runs_dedupe_key",
        _TABLE,
        ["workspace_id", "user_id", "dedupe_key"],
        unique=True,
    )
    op.create_index(
        "uq_qa_runs_event_id",
        _TABLE,
        ["workspace_id", "user_id", "event_id"],
        unique=True,
    )
    op.create_index(
        "ix_qa_runs_repo_created",
        _TABLE,
        [
            "workspace_id",
            "user_id",
            "repository",
            "pull_request_number",
            "created_at",
            "id",
        ],
        unique=False,
    )
    op.create_index(
        "ix_qa_runs_user_created",
        _TABLE,
        ["workspace_id", "user_id", "created_at", "id"],
        unique=False,
    )


def downgrade() -> None:
    """Drop ``qa_runs`` and all QA reports."""
    op.drop_index("ix_qa_runs_user_created", table_name=_TABLE)
    op.drop_index("ix_qa_runs_repo_created", table_name=_TABLE)
    op.drop_index("uq_qa_runs_event_id", table_name=_TABLE)
    op.drop_index("uq_qa_runs_dedupe_key", table_name=_TABLE)
    op.drop_table(_TABLE)
