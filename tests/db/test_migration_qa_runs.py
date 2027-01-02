"""The ``qa_runs`` migration and ORM model stay in agreement."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.db_models import SqlQaRun
from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine

_REVISION = "42a1b2c3d4e5"
_PREVIOUS = "m40a1b2c3d4e"
_TABLE = "qa_runs"


def test_migration_matches_model_and_downgrade_drops_table(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'qa.db'}"
    engine = get_or_create_engine(uri)
    inspector = sa.inspect(engine)
    table = SqlQaRun.__table__
    columns = {column["name"]: column for column in inspector.get_columns(_TABLE)}
    assert list(columns) == [column.name for column in table.columns]
    for column in table.columns:
        assert columns[column.name]["nullable"] is column.nullable, column.name
        assert columns[column.name]["default"] is None, column.name
    assert inspector.get_pk_constraint(_TABLE)["constrained_columns"] == ["workspace_id", "id"]
    indexes = {index["name"]: index for index in inspector.get_indexes(_TABLE)}
    assert {index.name: [column.name for column in index.columns] for index in table.indexes} == {
        index["name"]: index["column_names"] for index in indexes.values()
    }
    assert {name for name, index in indexes.items() if index["unique"]} == {
        "uq_qa_runs_dedupe_key",
        "uq_qa_runs_event_id",
    }
    assert indexes["uq_qa_runs_dedupe_key"]["column_names"] == [
        "workspace_id",
        "user_id",
        "dedupe_key",
    ]
    assert indexes["uq_qa_runs_event_id"]["column_names"] == [
        "workspace_id",
        "user_id",
        "event_id",
    ]
    assert {"config_digest", "pr_updated_at"} <= set(columns)
    assert inspector.get_foreign_keys(_TABLE) == []

    config = _build_alembic_config(uri)
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, _PREVIOUS)
    assert _TABLE not in sa.inspect(engine).get_table_names()
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.upgrade(config, _REVISION)
    assert _TABLE in sa.inspect(engine).get_table_names()
    engine.dispose()
    clear_engine_cache()
