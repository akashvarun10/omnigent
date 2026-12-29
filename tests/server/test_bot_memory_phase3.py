"""Tests for Phase 3 Bots memory: non-blocking turn hooks and offline /dream consolidation."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.entities import FunctionCallData, MessageData, NewConversationItem
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.bot_memory_hooks import BotMemorySessionHooks
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.bot_store import (
    PRIMARY_BOT_ID,
    BotStore,
    clear_bot_store_cache,
)
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store import BOT_ID_LABEL_KEY, BOT_NO_MEMORY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.conftest import ControllableMockClient, _app_client

_OWNER = "alice@example.com"
_OWNER_HEADERS = {"X-Forwarded-Email": _OWNER}


def _make_auth_app(db_uri: str, tmp_path: Path) -> tuple[FastAPI, dict[str, Any]]:
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    conv_store = SqlAlchemyConversationStore(db_uri)
    agent_store = SqlAlchemyAgentStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    comment_store = SqlAlchemyCommentStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    project_store = SqlAlchemyProjectStore(db_uri)
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    app = create_app(
        agent_store=agent_store,
        file_store=file_store,
        conversation_store=conv_store,
        artifact_store=artifact_store,
        comment_store=comment_store,
        permission_store=perm_store,
        project_store=project_store,
        agent_cache=agent_cache,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
    )
    return app, {
        "conv_store": conv_store,
        "agent_store": agent_store,
        "perm_store": perm_store,
        "bot_store": BotStore(db_uri),
    }


@pytest_asyncio.fixture()
async def phase3_env(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    mock_llm: ControllableMockClient,
) -> AsyncIterator[tuple[httpx.AsyncClient, dict[str, Any]]]:
    clear_bot_store_cache(db_uri)
    app, stores = _make_auth_app(db_uri, tmp_path)
    async with _app_client(app, mock_llm, tmp_path) as client:
        async with app.router.lifespan_context(app):
            yield client, stores
    clear_bot_store_cache(db_uri)


def _append_user_message(conv_store: SqlAlchemyConversationStore, sid: str, text: str) -> None:
    conv_store.append(
        sid,
        [
            NewConversationItem(
                type="message",
                response_id="resp_test",
                data=MessageData(role="user", content=[{"type": "input_text", "text": text}]),
            )
        ],
    )


def _append_tool_call(
    conv_store: SqlAlchemyConversationStore, sid: str, name: str, idx: int
) -> None:
    conv_store.append(
        sid,
        [
            NewConversationItem(
                type="function_call",
                response_id="resp_test",
                data=FunctionCallData(
                    call_id=f"call_{idx}",
                    name=name,
                    arguments="{}",
                    agent="claude-sdk",
                ),
            )
        ],
    )


@pytest.mark.asyncio
async def test_hooks_skip_regular_and_no_memory_sessions(
    phase3_env: tuple[httpx.AsyncClient, dict[str, Any]],
) -> None:
    client, stores = phase3_env
    conv_store: SqlAlchemyConversationStore = stores["conv_store"]
    perm_store: SqlAlchemyPermissionStore = stores["perm_store"]
    bot_store: BotStore = stores["bot_store"]

    # Ensure primary bot exists.
    resp = await client.get("/v1/bots", headers=_OWNER_HEADERS)
    assert resp.status_code == 200

    hooks = BotMemorySessionHooks(
        bot_store=bot_store,
        conversation_store=conv_store,
        permission_store=perm_store,
    )

    # 1. Regular (non-bot) session -> fast-return, zero writes.
    regular = conv_store.create_conversation(title="Regular chat")
    perm_store.grant(_OWNER, regular.id, LEVEL_OWNER)
    _append_user_message(
        conv_store, regular.id, "Always prefer concise pytest diffs when reviewing code."
    )
    assert hooks.capture_turn_end(
        regular.id, _OWNER, conv_store, before_position=0, last_item_id=None
    ) is None
    hooks.stored_turn_end(regular, _OWNER, "completed", conv_store)
    assert bot_store.list_memory_readonly(_OWNER, PRIMARY_BOT_ID) == []

    # 2. Bot session with no_memory=1 -> fast-return, zero writes.
    private_bot_sess = conv_store.create_conversation(
        title="Private bot chat",
        labels={BOT_ID_LABEL_KEY: PRIMARY_BOT_ID, BOT_NO_MEMORY_LABEL_KEY: "1"},
    )
    perm_store.grant(_OWNER, private_bot_sess.id, LEVEL_OWNER)
    _append_user_message(
        conv_store, private_bot_sess.id, "Always use uv run pytest for backend tests."
    )
    assert hooks.capture_turn_end(
        private_bot_sess.id, _OWNER, conv_store, before_position=0, last_item_id=None
    ) is None
    hooks.stored_turn_end(private_bot_sess, _OWNER, "completed", conv_store)
    assert bot_store.list_memory_readonly(_OWNER, PRIMARY_BOT_ID) == []


@pytest.mark.asyncio
async def test_hooks_capture_salient_note_and_stage_playbook_after_5_tools(
    phase3_env: tuple[httpx.AsyncClient, dict[str, Any]],
) -> None:
    client, stores = phase3_env
    conv_store: SqlAlchemyConversationStore = stores["conv_store"]
    perm_store: SqlAlchemyPermissionStore = stores["perm_store"]
    bot_store: BotStore = stores["bot_store"]

    resp = await client.get("/v1/bots", headers=_OWNER_HEADERS)
    assert resp.status_code == 200

    hooks = BotMemorySessionHooks(
        bot_store=bot_store,
        conversation_store=conv_store,
        permission_store=perm_store,
    )

    bot_sess = conv_store.create_conversation(
        title="Release pipeline",
        labels={BOT_ID_LABEL_KEY: PRIMARY_BOT_ID},
    )
    perm_store.grant(_OWNER, bot_sess.id, LEVEL_OWNER)
    _append_user_message(
        conv_store,
        bot_sess.id,
        "From now on, always verify ruff and vitest before merging PRs to main.",
    )
    for idx, tool in enumerate(
        ["read_file", "edit_file", "run_ruff", "run_pytest", "run_vitest"]
    ):
        _append_tool_call(conv_store, bot_sess.id, tool, idx)

    captured = hooks.capture_turn_end(
        bot_sess.id, _OWNER, conv_store, before_position=0, last_item_id=None
    )
    assert captured is not None
    hooks.stored_turn_end(captured, _OWNER, "completed", conv_store)

    entries = {e.path: e for e in bot_store.list_memory_readonly(_OWNER, PRIMARY_BOT_ID)}
    assert "topics/captured-notes.md" in entries
    note = entries["topics/captured-notes.md"]
    assert note.kind == "working"
    assert note.source_kind == "capture"
    assert "always verify ruff and vitest" in note.content.lower()

    playbooks = [e for e in entries.values() if e.path.startswith("playbooks/workflow-")]
    assert len(playbooks) == 1
    assert playbooks[0].kind == "playbook"
    assert playbooks[0].status == "staged"
    assert "## When to Use" in playbooks[0].content
    assert "## Verification" in playbooks[0].content


@pytest.mark.asyncio
async def test_dream_consolidates_verifies_prunes_and_undoes(
    phase3_env: tuple[httpx.AsyncClient, dict[str, Any]],
) -> None:
    client, stores = phase3_env
    conv_store: SqlAlchemyConversationStore = stores["conv_store"]
    perm_store: SqlAlchemyPermissionStore = stores["perm_store"]
    bot_store: BotStore = stores["bot_store"]

    # Ensure primary bot & patch dream_enabled toggle.
    resp = await client.get("/v1/bots", headers=_OWNER_HEADERS)
    assert resp.status_code == 200
    patch_resp = await client.patch(
        f"/v1/bots/{PRIMARY_BOT_ID}",
        headers=_OWNER_HEADERS,
        json={"dream_enabled": False},
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["dream_enabled"] is False
    patch_resp2 = await client.patch(
        f"/v1/bots/{PRIMARY_BOT_ID}",
        headers=_OWNER_HEADERS,
        json={"dream_enabled": True},
    )
    assert patch_resp2.status_code == 200
    assert patch_resp2.json()["dream_enabled"] is True

    # Attach a bot session with a contradiction transcript line.
    bot_sess = conv_store.create_conversation(
        title="Migration update",
        labels={BOT_ID_LABEL_KEY: PRIMARY_BOT_ID},
    )
    perm_store.grant(_OWNER, bot_sess.id, LEVEL_OWNER)
    _append_user_message(
        conv_store,
        bot_sess.id,
        "We switched away from webpack bundler and no longer use legacy webpack plugins.",
    )
    bot_store.update_bot(_OWNER, PRIMARY_BOT_ID, home_session_id=bot_sess.id)

    # Seed: (a) working capture, (b) active topic contradicted by transcript,
    # (c) expired unpinned note, (d) expired pinned note (must be spared).
    bot_store.put_memory(
        _OWNER,
        PRIMARY_BOT_ID,
        "topics/captured-notes.md",
        "- Always run offline uv pytest before tagging a release.",
        "Captured turn notes",
        kind="working",
        status="active",
        source_kind="capture",
    )
    bot_store.put_memory(
        _OWNER,
        PRIMARY_BOT_ID,
        "topics/build-tooling.md",
        "Frontend builds rely on legacy webpack bundler plugins for production bundles.",
        "Build notes",
        kind="topic",
        status="active",
    )
    past_ts = int(time.time()) - 3600
    bot_store.put_memory(
        _OWNER,
        PRIMARY_BOT_ID,
        "topics/expired-temp.md",
        "Temporary canary flag enabled for 24h.",
        "Temp rollout note",
        kind="topic",
        status="active",
        expires_at=past_ts,
        pinned=False,
    )
    bot_store.put_memory(
        _OWNER,
        PRIMARY_BOT_ID,
        "topics/pinned-rule.md",
        "Never push directly to upstream omnigent-ai/omnigent.",
        "Pinned invariant",
        kind="topic",
        status="active",
        expires_at=past_ts,
        pinned=True,
    )

    # Trigger offline /dream.
    dream_resp = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/dream",
        headers=_OWNER_HEADERS,
    )
    assert dream_resp.status_code == 200
    run = dream_resp.json()["run"]
    assert run["trigger"] == "manual"
    assert run["entries_changed"] >= 3
    actions = {m["action"] for m in run["mutations"]}
    assert {"corrected", "folded", "pruned"}.issubset(actions)

    after_map = {e.path: e for e in bot_store.list_memory_readonly(_OWNER, PRIMARY_BOT_ID)}
    assert "topics/consolidated.md" in after_map
    assert "offline uv pytest" in after_map["topics/consolidated.md"].content
    assert after_map["topics/captured-notes.md"].status == "archived"
    assert "[Dream check:" in after_map["topics/build-tooling.md"].content
    assert after_map["topics/expired-temp.md"].status == "archived"
    assert after_map["topics/pinned-rule.md"].status == "active"

    # List dream runs.
    runs_resp = await client.get(
        f"/v1/bots/{PRIMARY_BOT_ID}/dream-runs",
        headers=_OWNER_HEADERS,
    )
    assert runs_resp.status_code == 200
    runs = runs_resp.json()["runs"]
    assert len(runs) == 1
    assert runs[0]["id"] == run["id"]
    assert runs[0]["undone_at"] is None

    # 1-click Undo restores entries byte-identically and stamps undone_at.
    undo_resp = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/dream-runs/{run['id']}/undo",
        headers=_OWNER_HEADERS,
    )
    assert undo_resp.status_code == 200
    undone = undo_resp.json()["run"]
    assert undone["undone_at"] is not None

    restored_map = {e.path: e for e in bot_store.list_memory_readonly(_OWNER, PRIMARY_BOT_ID)}
    assert restored_map["topics/captured-notes.md"].status == "active"
    assert "[Dream check:" not in restored_map["topics/build-tooling.md"].content
    assert restored_map["topics/expired-temp.md"].status == "active"
    assert "topics/consolidated.md" not in restored_map
