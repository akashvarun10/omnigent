"""Tests for Phase 2 Bots memory: procedural playbooks, staged approval, pin, and 1-click undo."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.runner.session_init_protocol import SESSION_INIT_PAYLOAD_KEY
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.session_instructions import with_session_instructions
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.bot_store import (
    PRIMARY_BOT_ID,
    BotMemoryEntry,
    BotRecord,
    BotStore,
    clear_bot_store_cache,
)
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.conftest import ControllableMockClient, _app_client
from tests.server.helpers import create_test_agent

_OWNER = "alice@example.com"
_OWNER_HEADERS = {"X-Forwarded-Email": _OWNER}

_VALID_PLAYBOOK = (
    "## When to Use\n"
    "Before opening any PR to akashvarun10/omnigent:main.\n\n"
    "## Procedure\n"
    "1. Run ruff and pytest on backend files.\n"
    "2. Run oxlint, vitest, and vite build on web.\n\n"
    "## Pitfalls\n"
    "- Never target upstream omnigent-ai/omnigent.\n\n"
    "## Verification\n"
    "All lint, tests, build, and 1440x900 live screenshots pass."
)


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
        agent_cache=agent_cache,
        comment_store=comment_store,
        permission_store=perm_store,
        project_store=project_store,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
    )
    return app, {"conv_store": conv_store}


@pytest_asyncio.fixture()
async def phase2_env(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    mock_llm: ControllableMockClient,
) -> AsyncIterator[tuple[httpx.AsyncClient, dict[str, Any], BotStore]]:
    clear_bot_store_cache(db_uri)
    app, stores = _make_auth_app(db_uri, tmp_path)
    async with _app_client(app, mock_llm, tmp_path) as client:
        async with app.router.lifespan_context(app):
            yield client, stores, app.state.bot_store
    clear_bot_store_cache(db_uri)


def test_legacy_v1_memory_entry_and_bot_record_defaults() -> None:
    entry = BotMemoryEntry.model_validate(
        {"path": "notes/a.md", "content": "hello", "updated_at": 1}
    )
    assert entry.kind == "topic"
    assert entry.status == "active"
    assert entry.source_kind == "bot"
    assert entry.pinned is False
    assert entry.prev_content is None

    bot = BotRecord.model_validate(
        {
            "id": "bot_legacy2",
            "slug": "legacy-two",
            "name": "Legacy",
            "created_at": 1,
            "updated_at": 2,
        }
    )
    assert bot.playbook_write_approval is True


@pytest.mark.asyncio
async def test_phase2_playbooks_template_staging_approval_pin_and_undo(
    phase2_env: tuple[httpx.AsyncClient, dict[str, Any], BotStore],
) -> None:
    client, stores, _bot_store = phase2_env
    conv_store: SqlAlchemyConversationStore = stores["conv_store"]

    agent = await create_test_agent(
        client,
        name="claude-sdk",
        user=_OWNER,
        executor={"type": "omnigent", "config": {"harness": "claude-sdk"}},
    )
    await client.get("/v1/bots", headers=_OWNER_HEADERS)

    ensure = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/ensure-session",
        headers=_OWNER_HEADERS,
        json={"agent_id": agent["id"]},
    )
    home_sid = ensure.json()["session_id"]

    # Bind runner token so bot-authored calls are recognized as source_session != None
    runner_token = "tok_phase2_runner_secret"
    conv_store.replace_runner_id(home_sid, token_bound_runner_id(runner_token))
    bot_headers = {
        **_OWNER_HEADERS,
        ORCHESTRATION_SOURCE_HEADER: home_sid,
        RUNNER_TUNNEL_TOKEN_HEADER: runner_token,
    }

    # Missing required 4-section headings rejected
    bad_pb = await client.put(
        f"/v1/bots/{PRIMARY_BOT_ID}/memory",
        headers=_OWNER_HEADERS,
        json={
            "path": "playbooks/release.md",
            "kind": "playbook",
            "content": "## When to Use\nOnly one section.",
        },
    )
    assert bad_pb.status_code == 400
    assert "missing required section heading" in bad_pb.text.lower()

    # Bot-authored playbook is auto-staged when playbook_write_approval=True
    staged_res = await client.put(
        f"/v1/bots/{PRIMARY_BOT_ID}/memory",
        headers=bot_headers,
        json={
            "path": "playbooks/pr-release.md",
            "description": "Standard PR verification workflow",
            "content": _VALID_PLAYBOOK,
        },
    )
    assert staged_res.status_code == 200, staged_res.text
    assert staged_res.json()["kind"] == "playbook"
    assert staged_res.json()["status"] == "staged"
    assert staged_res.json()["source_kind"] == "bot"

    # Staged playbook MUST NOT appear in Level-0 <bot_memory_index> before approval
    bot_conv = conv_store.get_conversation(home_sid)
    assert bot_conv is not None
    snap_before = await with_session_instructions({SESSION_INIT_PAYLOAD_KEY: {}}, bot_conv)
    prompt_before = snap_before[SESSION_INIT_PAYLOAD_KEY]["session_instructions"]
    assert "playbooks/pr-release.md" not in prompt_before

    # Human approves staged playbook -> status becomes active & snapshot marks stale
    approve = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/playbooks/review",
        headers=_OWNER_HEADERS,
        json={"path": "playbooks/pr-release.md", "decision": "approve"},
    )
    assert approve.status_code == 200, approve.text
    assert approve.json()["status"] == "active"

    detail_stale = await client.get(f"/v1/bots/{PRIMARY_BOT_ID}", headers=_OWNER_HEADERS)
    assert detail_stale.json()["snapshot"]["stale"] is True

    # Refresh snapshot -> active playbook now appears in Level-0 <bot_memory_index> with [playbook]
    await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/snapshot/refresh", headers=_OWNER_HEADERS, json={}
    )
    snap_after = await with_session_instructions({SESSION_INIT_PAYLOAD_KEY: {}}, bot_conv)
    prompt_after = snap_after[SESSION_INIT_PAYLOAD_KEY]["session_instructions"]
    assert "[playbook] playbooks/pr-release.md" in prompt_after

    # Pin entry + edit content + 1-click Undo restores previous content byte-identically
    pin_res = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/memory/pin",
        headers=_OWNER_HEADERS,
        json={"path": "playbooks/pr-release.md", "pinned": True},
    )
    assert pin_res.status_code == 200
    assert pin_res.json()["pinned"] is True

    edited_content = _VALID_PLAYBOOK + "\n- Extra check."
    edit_res = await client.put(
        f"/v1/bots/{PRIMARY_BOT_ID}/memory",
        headers=_OWNER_HEADERS,
        json={
            "path": "playbooks/pr-release.md",
            "description": "Updated",
            "content": edited_content,
        },
    )
    assert edit_res.status_code == 200
    assert edit_res.json()["prev_content"] == _VALID_PLAYBOOK

    undo_res = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/memory/undo",
        headers=_OWNER_HEADERS,
        json={"path": "playbooks/pr-release.md"},
    )
    assert undo_res.status_code == 200, undo_res.text
    assert undo_res.json()["content"] == _VALID_PLAYBOOK
