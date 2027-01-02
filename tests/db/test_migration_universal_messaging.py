"""Universal messaging migration (m40a1b2c3d4e): create and drop its six tables."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config, clear_engine_cache

_PARENT = "38a1b2c3d4e5"
_REVISION = "m40a1b2c3d4e"
_TABLES = {
    "messaging_channels",
    "messaging_pairings",
    "messaging_pairing_codes",
    "messaging_threads",
    "messaging_events",
    "messaging_deliveries",
}


def _upgrade(uri: str, engine: sa.Engine, revision: str) -> None:
    config = _build_alembic_config(uri)
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.upgrade(config, revision)


def _downgrade(uri: str, engine: sa.Engine, revision: str) -> None:
    config = _build_alembic_config(uri)
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, revision)


def test_universal_messaging_tables_create_and_drop(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'messaging.db'}"
    engine = sa.create_engine(uri)
    try:
        _upgrade(uri, engine, _REVISION)
        inspector = sa.inspect(engine)
        assert set(inspector.get_table_names()) >= _TABLES
        assert {
            "workspace_id",
            "owner_user_id",
            "bot_id",
            "provider",
            "external_workspace_id",
            "external_channel_id",
        } <= {column["name"] for column in inspector.get_columns("messaging_channels")}
        thread_columns = {column["name"] for column in inspector.get_columns("messaging_threads")}
        assert {"channel_id", "session_id", "session_scope"} <= thread_columns
        assert "ix_messaging_threads_session" in {
            index["name"] for index in inspector.get_indexes("messaging_threads")
        }
        delivery_columns = {
            column["name"] for column in inspector.get_columns("messaging_deliveries")
        }
        assert "pairing_id" in delivery_columns
        indexes = {index["name"] for index in inspector.get_indexes("messaging_deliveries")}
        assert "ix_messaging_deliveries_due" in indexes
        assert "ix_messaging_deliveries_provider_message" in indexes

        _downgrade(uri, engine, _PARENT)
        remaining = set(sa.inspect(engine).get_table_names())
        assert not (_TABLES & remaining)
        assert {"monitors", "monitor_observations", "monitor_events"} <= remaining
    finally:
        engine.dispose()
        clear_engine_cache()
