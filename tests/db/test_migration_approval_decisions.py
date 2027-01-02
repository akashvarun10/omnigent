"""Tests for the approval_decisions migration."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config, clear_engine_cache

_REVISION = "4f7c2a9d1e6b"
_PREVIOUS = "3fd1939f09ed"


def _migrate(uri: str, engine: sa.Engine, revision: str, *, down: bool = False) -> None:
    config = _build_alembic_config(uri)
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        (command.downgrade if down else command.upgrade)(config, revision)


def test_upgrade_creates_table_and_downgrade_drops_it(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'approvals.db'}"
    engine = sa.create_engine(uri)

    _migrate(uri, engine, _REVISION)
    inspector = sa.inspect(engine)
    assert "approval_decisions" in inspector.get_table_names()
    assert inspector.get_pk_constraint("approval_decisions")["constrained_columns"] == [
        "workspace_id",
        "id",
    ]
    assert inspector.get_foreign_keys("approval_decisions") == []
    assert [column["name"] for column in inspector.get_columns("approval_decisions")] == [
        "workspace_id",
        "id",
        "session_id",
        "elicitation_id",
        "payload_digest",
        "decision",
        "actor",
        "comment",
        "required_approver",
        "risk",
        "target",
        "execution_status",
        "execution_result",
        "created_at",
        "updated_at",
    ]
    indexes = {
        index["name"]: (index["column_names"], bool(index["unique"]))
        for index in inspector.get_indexes("approval_decisions")
    }
    assert indexes == {
        "ix_approval_decisions_session_elicitation": (
            ["workspace_id", "session_id", "elicitation_id", "created_at"],
            False,
        ),
        "ix_approval_decisions_actor_created": (
            ["workspace_id", "actor", "created_at"],
            False,
        ),
    }
    unique = {
        constraint["name"]: constraint["column_names"]
        for constraint in inspector.get_unique_constraints("approval_decisions")
    }
    assert unique["uq_approval_decisions_action_digest"] == [
        "workspace_id",
        "session_id",
        "elicitation_id",
        "payload_digest",
    ]
    assert all(column["default"] is None for column in inspector.get_columns("approval_decisions"))

    _migrate(uri, engine, _PREVIOUS, down=True)
    assert "approval_decisions" not in sa.inspect(engine).get_table_names()

    engine.dispose()
    clear_engine_cache()
