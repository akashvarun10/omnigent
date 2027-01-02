"""Per-bot plugin hub connections stored in workspace preferences.

Connections record only host reference names (``env:`` / ``keychain:``), never
secret values, and are keyed to one bot so another bot cannot claim them.
"""

from __future__ import annotations

import time
from typing import Any

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import LargeBinary, select, type_coerce
from sqlalchemy.orm import Session

from omnigent.db.account_authority import require_active_account
from omnigent.db.db_models import SqlPreference, current_workspace_id
from omnigent.db.preference_rows import insert_preference_row_if_missing, upsert_preference_row
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)
from omnigent.server.auth import RESERVED_USER_LOCAL

_PREFIX = "plugin_hub.v1.bot."
_LOCK_KEY = "plugin_hub.v1.lock"
_MAX_CONNECTIONS = 64


class BotPluginConnection(BaseModel):
    """One plugin connection belonging to a bot."""

    connection_id: str = Field(pattern=r"^pc_[0-9a-f]{16,64}$")
    plugin_id: str
    harness: str
    host_id: str
    auth_ref: str | None = None
    enabled_for_bot: bool = True
    installed_version: str | None = None
    created_at: int
    updated_at: int


def _pref_user_id(user_id: str | None) -> str:
    return RESERVED_USER_LOCAL if user_id is None else user_id


def _key(bot_id: str) -> str:
    return f"{_PREFIX}{bot_id}"


class PluginHubStore:
    """Read and write per-bot plugin connections."""

    def __init__(self, storage_location: str) -> None:
        self._engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.plugin_hub_store"
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.plugin_hub_store", immediate=True
        )

    def _decode(self, raw: bytes | str | memoryview | None) -> list[BotPluginConnection]:
        if raw is None:
            return []
        import json

        from omnigent.db.compression import decode

        try:
            parsed = json.loads(decode(raw, max_decoded_bytes=128 * 1024) or "[]")
        except Exception:  # noqa: BLE001 — corrupt preference rows read as empty
            return []
        if not isinstance(parsed, list):
            return []
        connections: list[BotPluginConnection] = []
        for item in parsed:
            try:
                connections.append(BotPluginConnection.model_validate(item))
            except ValidationError:
                continue
        return connections

    def list_connections(self, user_id: str | None, bot_id: str) -> list[BotPluginConnection]:
        pref_uid = _pref_user_id(user_id)
        with self._session("list_bot_plugin_connections") as session:
            raw = session.scalar(
                select(type_coerce(SqlPreference.value, LargeBinary)).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == pref_uid,
                    SqlPreference.key == _key(bot_id),
                )
            )
        return self._decode(raw)

    def upsert_connection(
        self, user_id: str | None, bot_id: str, connection: BotPluginConnection
    ) -> list[BotPluginConnection]:
        pref_uid = _pref_user_id(user_id)
        now = int(time.time())
        connection = connection.model_copy(update={"updated_at": now})

        def write(session: Session) -> list[BotPluginConnection]:
            require_active_account(session, user_id)
            insert_preference_row_if_missing(session, user_id=pref_uid, key=_LOCK_KEY, value="{}")
            session.get(
                SqlPreference,
                (current_workspace_id(), pref_uid, _LOCK_KEY),
                with_for_update=True,
            )
            raw = session.scalar(
                select(type_coerce(SqlPreference.value, LargeBinary)).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == pref_uid,
                    SqlPreference.key == _key(bot_id),
                )
            )
            connections = self._decode(raw)
            updated: list[BotPluginConnection] = []
            replaced = False
            for existing in connections:
                if (
                    existing.plugin_id == connection.plugin_id
                    and existing.harness == connection.harness
                    and existing.host_id == connection.host_id
                ):
                    updated.append(connection)
                    replaced = True
                else:
                    updated.append(existing)
            if not replaced:
                if len(updated) >= _MAX_CONNECTIONS:
                    raise ValueError("Too many plugin connections for this bot")
                updated.append(connection)
            import json

            upsert_preference_row(
                session,
                user_id=pref_uid,
                key=_key(bot_id),
                value=json.dumps([item.model_dump() for item in updated]),
            )
            return updated

        return run_write_transaction(
            self._session_immediate, "upsert_bot_plugin_connection", write
        )

    def set_enabled(
        self,
        user_id: str | None,
        bot_id: str,
        *,
        plugin_id: str,
        harness: str,
        host_id: str,
        enabled: bool,
    ) -> BotPluginConnection | None:
        connections = self.list_connections(user_id, bot_id)
        match = next(
            (
                item
                for item in connections
                if item.plugin_id == plugin_id
                and item.harness == harness
                and item.host_id == host_id
            ),
            None,
        )
        if match is None:
            return None
        updated = match.model_copy(
            update={"enabled_for_bot": enabled, "updated_at": int(time.time())}
        )
        self.upsert_connection(user_id, bot_id, updated)
        return updated


def open_plugin_hub_store(conversation_store: object) -> PluginHubStore | None:
    """Build the plugin hub store when the conversation store exposes a DB URI."""
    location: Any = getattr(conversation_store, "storage_location", None)
    if not isinstance(location, str) or not location:
        return None
    return PluginHubStore(location)
