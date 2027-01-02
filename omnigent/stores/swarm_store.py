"""Persistent store of agent swarm runs.

Runs live in the ``preferences`` table beside bots and session metadata, keyed
by the owning user and run ID. Every write serializes on a per-user lock so a
duplicate callback, retry or tick cannot race another update; completed work is
retained when a branch fails, is retried, or the server restarts.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from typing import TypeVar

import zstandard
from pydantic import ValidationError
from sqlalchemy import LargeBinary, select, type_coerce
from sqlalchemy.orm import Session

from omnigent.db.account_authority import require_active_account
from omnigent.db.compression import decode
from omnigent.db.db_models import SqlPreference, current_workspace_id
from omnigent.db.preference_rows import insert_preference_row_if_missing, upsert_preference_row
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)
from omnigent.entities.swarm import SwarmRun
from omnigent.server.auth import RESERVED_USER_LOCAL

_logger = logging.getLogger(__name__)

SWARM_RUNS_INDEX_KEY = "swarms.v1.runs"
_SWARM_RUN_KEY_PREFIX = "swarms.v1.run."
_SWARM_LOCK_KEY = "swarms.v1.lock"
MAX_STORED_SWARM_RUNS = 100
_MAX_INDEX_DECODED_BYTES = 64 * 1024
_MAX_RUN_DECODED_BYTES = 4 * 1024 * 1024

_ResultT = TypeVar("_ResultT")


def _pref_user_id(user_id: str | None) -> str:
    return RESERVED_USER_LOCAL if user_id is None else user_id


def _run_key(run_id: str) -> str:
    return f"{_SWARM_RUN_KEY_PREFIX}{run_id}"


def _read_raw(
    session: Session,
    pref_uid: str,
    key: str,
    *,
    for_update: bool = False,
) -> bytes | str | memoryview | None:
    stmt = select(type_coerce(SqlPreference.value, LargeBinary)).where(
        SqlPreference.workspace_id == current_workspace_id(),
        SqlPreference.user_id == pref_uid,
        SqlPreference.key == key,
    )
    if for_update:
        stmt = stmt.with_for_update()
    return session.scalar(stmt)


def _lock_user(session: Session, user_id: str | None, pref_uid: str) -> None:
    require_active_account(session, user_id)
    insert_preference_row_if_missing(session, user_id=pref_uid, key=_SWARM_LOCK_KEY, value="{}")
    session.get(
        SqlPreference,
        (current_workspace_id(), pref_uid, _SWARM_LOCK_KEY),
        with_for_update=True,
    )


def _decode_text(raw: bytes | str | memoryview | None, *, max_bytes: int) -> str | None:
    if raw is None:
        return None
    try:
        return decode(raw, max_decoded_bytes=max_bytes)
    except (ValueError, TypeError, zstandard.ZstdError):
        return None


def _decode_index(raw: bytes | str | memoryview | None) -> list[str]:
    text = _decode_text(raw, max_bytes=_MAX_INDEX_DECODED_BYTES)
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, str)]


def _decode_run(raw: bytes | str | memoryview | None) -> SwarmRun | None:
    text = _decode_text(raw, max_bytes=_MAX_RUN_DECODED_BYTES)
    if text is None:
        return None
    try:
        return SwarmRun.model_validate_json(text)
    except ValidationError:
        _logger.warning("Stored swarm run is unreadable; ignoring it")
        return None


def open_swarm_store(conversation_store: object) -> SwarmStore | None:
    """Return the swarm store beside the session metadata, or ``None`` without SQL."""
    location = getattr(conversation_store, "storage_location", None)
    if not isinstance(location, str) or not location:
        return None
    try:
        return SwarmStore(location)
    except Exception:
        _logger.warning("Swarm storage is unavailable", exc_info=True)
        return None


class SwarmStore:
    """Read and write swarm runs in the ``preferences`` table."""

    def __init__(self, storage_location: str) -> None:
        """Open the store at *storage_location*, a SQLAlchemy database URI."""
        self.storage_location = storage_location
        self._engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.swarm_store"
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.swarm_store", immediate=True
        )

    def create_run(self, user_id: str | None, run: SwarmRun) -> SwarmRun:
        """Persist a new run and add it to the owner's run index."""
        pref_uid = _pref_user_id(user_id)

        def write(session: Session) -> SwarmRun:
            _lock_user(session, user_id, pref_uid)
            existing = _read_raw(session, pref_uid, _run_key(run.id), for_update=True)
            if existing is not None:
                raise ValueError(f"swarm run {run.id!r} already exists")
            now = int(time.time())
            stored = run.model_copy(
                update={
                    "user_id": pref_uid,
                    "created_at": run.created_at or now,
                    "updated_at": now,
                    "version": 1,
                }
            )
            upsert_preference_row(
                session,
                user_id=pref_uid,
                key=_run_key(stored.id),
                value=stored.model_dump_json(),
            )
            index = _decode_index(
                _read_raw(session, pref_uid, SWARM_RUNS_INDEX_KEY, for_update=True)
            )
            if stored.id in index:
                index.remove(stored.id)
            index.insert(0, stored.id)
            upsert_preference_row(
                session,
                user_id=pref_uid,
                key=SWARM_RUNS_INDEX_KEY,
                value=json.dumps(index[:MAX_STORED_SWARM_RUNS], separators=(",", ":")),
            )
            return stored

        return run_write_transaction(self._session_immediate, "create_swarm_run", write)

    def get_run(self, user_id: str | None, run_id: str) -> SwarmRun | None:
        """Return one run owned by *user_id*, or ``None``."""
        pref_uid = _pref_user_id(user_id)
        with self._session("get_swarm_run") as session:
            return _decode_run(_read_raw(session, pref_uid, _run_key(run_id)))

    def list_runs(self, user_id: str | None, *, limit: int = 50) -> list[SwarmRun]:
        """Return the owner's newest runs first."""
        pref_uid = _pref_user_id(user_id)
        clamped = max(0, min(limit, MAX_STORED_SWARM_RUNS))
        if clamped == 0:
            return []
        with self._session("list_swarm_runs") as session:
            index = _decode_index(_read_raw(session, pref_uid, SWARM_RUNS_INDEX_KEY))[:clamped]
            return [
                run
                for run_id in index
                if (run := _decode_run(_read_raw(session, pref_uid, _run_key(run_id)))) is not None
            ]

    def mutate_run(
        self,
        user_id: str | None,
        run_id: str,
        mutate: Callable[[SwarmRun], tuple[SwarmRun, _ResultT]],
    ) -> tuple[SwarmRun, _ResultT] | None:
        """Atomically update one run; ``None`` when the owner has no such run.

        :param mutate: Receives the current run and returns ``(updated_run, result)``.
            It must not perform I/O or side effects.
        """
        pref_uid = _pref_user_id(user_id)

        def write(session: Session) -> tuple[SwarmRun, _ResultT] | None:
            _lock_user(session, user_id, pref_uid)
            raw = _read_raw(session, pref_uid, _run_key(run_id), for_update=True)
            run = _decode_run(raw)
            if run is None:
                return None
            updated, result = mutate(run)
            stored = updated.model_copy(
                update={
                    "user_id": pref_uid,
                    "updated_at": int(time.time()),
                    "version": run.version + 1,
                }
            )
            upsert_preference_row(
                session,
                user_id=pref_uid,
                key=_run_key(run_id),
                value=stored.model_dump_json(),
            )
            return stored, result

        return run_write_transaction(self._session_immediate, "update_swarm_run", write)
