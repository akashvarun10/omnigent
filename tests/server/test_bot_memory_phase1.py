"""Tests for Phase 1 Bots memory: surgical patch, FTS5 recall, pre-flush, and no_memory lock."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.entities import MessageData, NewConversationItem
from omnigent.runner.bots import execute_bot_memory_patch, execute_bot_recall
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.bot_store import PRIMARY_BOT_ID, BotStore, clear_bot_store_cache
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store import BOT_NO_MEMORY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.conftest import ControllableMockClient, _app_client
from tests.server.helpers import create_test_agent

_OWNER = "alice@example.com"
_STRANGER = "eve@example.com"
_OWNER_HEADERS = {"X-Forwarded-Email": _OWNER}
_STRANGER_HEADERS = {"X-Forwarded-Email": _STRANGER}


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
    return app, {
        "conv_store": conv_store,
        "agent_store": agent_store,
        "perm_store": perm_store,
        "project_store": project_store,
        "agent_cache": agent_cache,
    }


@pytest_asyncio.fixture()
async def phase1_env(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    mock_llm: ControllableMockClient,
) -> AsyncIterator[tuple[httpx.AsyncClient, dict[str, Any], BotStore]]:
    clear_bot_store_cache(db_uri)
    app, stores = _make_auth_app(db_uri, tmp_path)
    async with _app_client(app, mock_llm, tmp_path) as client:
        async with app.router.lifespan_context(app):
            bot_store: BotStore = app.state.bot_store
            stores["app"] = app
            yield client, stores, bot_store
    clear_bot_store_cache(db_uri)


def _append_msg(
    conv_store: SqlAlchemyConversationStore,
    session_id: str,
    role: str,
    text: str,
) -> None:
    kwargs: dict[str, Any] = {
        "role": role,
        "content": [{"type": "input_text" if role == "user" else "output_text", "text": text}],
    }
    if role == "assistant":
        kwargs["agent"] = "claude-sdk"
    conv_store.append(
        session_id,
        [
            NewConversationItem(
                type="message",
                response_id=f"resp_{uuid.uuid4().hex[:8]}",
                data=MessageData(**kwargs),
            )
        ],
    )


@pytest.mark.asyncio
async def test_phase1_surgical_patch_and_runner_tools(
    phase1_env: tuple[httpx.AsyncClient, dict[str, Any], BotStore],
) -> None:
    client, _stores, _bot_store = phase1_env
    await client.get("/v1/bots", headers=_OWNER_HEADERS)

    # Core add, replace, ambiguity error, remove
    add_res = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/memory/patch",
        headers=_OWNER_HEADERS,
        json={"target": "core", "action": "add", "content": "Always run pytest before merging"},
    )
    assert add_res.status_code == 200, add_res.text
    assert add_res.json()["entries"] == ["Always run pytest before merging"]

    add2 = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/memory/patch",
        headers=_OWNER_HEADERS,
        json={"target": "core", "action": "add", "content": "Always run ruff before pushing"},
    )
    assert add2.status_code == 200

    # Ambiguous substring rejected
    ambig = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/memory/patch",
        headers=_OWNER_HEADERS,
        json={
            "target": "core",
            "action": "replace",
            "old_text": "Always run",
            "content": "Changed",
        },
    )
    assert ambig.status_code == 400
    assert "matched 2 entries" in ambig.text

    # Unique substring replaces cleanly
    rep = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/memory/patch",
        headers=_OWNER_HEADERS,
        json={
            "target": "core",
            "action": "replace",
            "old_text": "pytest before merging",
            "content": "Run pytest and vitest before merging",
        },
    )
    assert rep.status_code == 200, rep.text
    assert "Run pytest and vitest before merging" in rep.json()["entries"]

    # Shared profile patch & write guard rejection
    bad_prof = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/memory/patch",
        headers=_OWNER_HEADERS,
        json={
            "target": "user_profile",
            "action": "add",
            "content": "secret ghp_1234567890abcdefghij1234",
        },
    )
    assert bad_prof.status_code == 400
    assert "ghp_" not in bad_prof.text

    prof = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/memory/patch",
        headers=_OWNER_HEADERS,
        json={"target": "user_profile", "action": "add", "content": "Prefer concise diffs"},
    )
    assert prof.status_code == 200
    assert prof.json()["entries"] == ["Prefer concise diffs"]

    # Topic surgical add / replace / remove
    t_add = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/memory/patch",
        headers=_OWNER_HEADERS,
        json={
            "target": "topic",
            "action": "add",
            "path": "topics/deploy.md",
            "description": "Deploy steps",
            "content": "Step 1: build web UI\nStep 2: deploy Cloud Run",
        },
    )
    assert t_add.status_code == 200, t_add.text
    t_rep = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/memory/patch",
        headers=_OWNER_HEADERS,
        json={
            "target": "topic",
            "action": "replace",
            "path": "topics/deploy.md",
            "old_text": "deploy Cloud Run",
            "content": "merge PR to akashvarun10/omnigent:main",
        },
    )
    assert t_rep.status_code == 200
    assert "akashvarun10/omnigent:main" in t_rep.json()["entry"]["content"]

    t_rm = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/memory/patch",
        headers=_OWNER_HEADERS,
        json={"target": "topic", "action": "remove", "path": "topics/deploy.md"},
    )
    assert t_rm.status_code == 200
    assert t_rm.json()["deleted"] is True

    # Runner tool validation when client is None
    err_patch = json.loads(
        await execute_bot_memory_patch(
            {"bot_id": PRIMARY_BOT_ID, "target": "core", "action": "add", "content": "hi"},
            None,
            None,
        )
    )
    assert "requires server access" in err_patch["error"]
    err_recall = json.loads(
        await execute_bot_recall({"bot_id": PRIMARY_BOT_ID, "query": "hi"}, None, None)
    )
    assert "requires server access" in err_recall["error"]


@pytest.mark.asyncio
async def test_phase1_scoped_fts5_recall_no_memory_and_preflush(
    phase1_env: tuple[httpx.AsyncClient, dict[str, Any], BotStore],
) -> None:
    client, stores, bot_store = phase1_env
    conv_store: SqlAlchemyConversationStore = stores["conv_store"]
    perm_store: SqlAlchemyPermissionStore = stores["perm_store"]
    project_store: SqlAlchemyProjectStore = stores["project_store"]

    claude_agent = await create_test_agent(
        client,
        name="claude-sdk",
        user=_OWNER,
        executor={"type": "omnigent", "config": {"harness": "claude-sdk"}},
    )
    codex_agent = await create_test_agent(
        client,
        name="codex-native",
        user=_OWNER,
        executor={"type": "omnigent", "config": {"harness": "codex-native"}},
    )

    await client.get("/v1/bots", headers=_OWNER_HEADERS)

    # Create Jarvis home session + specialist session + linked project session
    ensure_j = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/ensure-session",
        headers=_OWNER_HEADERS,
        json={"agent_id": claude_agent["id"]},
    )
    assert ensure_j.status_code == 201
    jarvis_sid = ensure_j.json()["session_id"]
    _append_msg(
        conv_store, jarvis_sid, "user", "We chose zephyr protocol for telemetry streaming."
    )
    _append_msg(conv_store, jarvis_sid, "assistant", "Noted: zephyr protocol is now standard.")

    spec_resp = await client.post(
        "/v1/bots",
        headers=_OWNER_HEADERS,
        json={"name": "Other Bot", "default_agent_id": claude_agent["id"]},
    )
    spec_id = spec_resp.json()["id"]
    ensure_s = await client.post(
        f"/v1/bots/{spec_id}/ensure-session",
        headers=_OWNER_HEADERS,
        json={"agent_id": claude_agent["id"]},
    )
    spec_sid = ensure_s.json()["session_id"]
    _append_msg(conv_store, spec_sid, "user", "Secret cobalt formula belongs only to Other Bot.")

    # Linked project session owned by Alice
    proj = project_store.create(
        uuid.uuid4().hex, name="Apollo", user_id=_OWNER, config={"workspace": "/tmp/apollo"}
    )
    proj_conv = conv_store.create_conversation(title="Apollo Sync", project_id=proj.id)
    perm_store.grant(_OWNER, proj_conv.id, LEVEL_OWNER)
    _append_msg(conv_store, proj_conv.id, "user", "Apollo launch uses quorum consensus.")

    await client.patch(
        f"/v1/bots/{PRIMARY_BOT_ID}",
        headers=_OWNER_HEADERS,
        json={"linked_project_ids": [proj.id]},
    )

    # Recall finds zephyr, isolates Other Bot's cobalt, and respects include_projects
    r_bot = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/recall",
        headers=_OWNER_HEADERS,
        json={"query": "zephyr protocol", "include_projects": False},
    )
    assert r_bot.status_code == 200, r_bot.text
    assert len(r_bot.json()["matches"]) >= 1
    assert all(m["scope"] == "bot" for m in r_bot.json()["matches"])

    r_isolated = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/recall",
        headers=_OWNER_HEADERS,
        json={"query": "cobalt formula", "include_projects": True},
    )
    assert r_isolated.status_code == 200
    assert r_isolated.json()["matches"] == []

    r_proj_off = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/recall",
        headers=_OWNER_HEADERS,
        json={"query": "quorum consensus", "include_projects": False},
    )
    assert r_proj_off.json()["matches"] == []

    r_proj_on = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/recall",
        headers=_OWNER_HEADERS,
        json={"query": "quorum consensus", "include_projects": True},
    )
    assert r_proj_on.status_code == 200
    assert any(m["scope"] == "project" for m in r_proj_on.json()["matches"])

    # Stranger cannot recall Alice's bot transcripts
    r_stranger = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/recall",
        headers=_STRANGER_HEADERS,
        json={"query": "zephyr protocol"},
    )
    assert r_stranger.status_code == 200
    assert r_stranger.json()["matches"] == []

    # Toggle no_memory on -> blocks switch-runtime pre-flush
    nm_on = await client.put(
        f"/v1/bots/{PRIMARY_BOT_ID}/sessions/{jarvis_sid}/no-memory",
        headers=_OWNER_HEADERS,
        json={"enabled": True},
    )
    assert nm_on.status_code == 200
    assert nm_on.json()["no_memory"] is True
    j_conv = conv_store.get_conversation(jarvis_sid)
    assert j_conv is not None and j_conv.labels.get(BOT_NO_MEMORY_LABEL_KEY) == "1"

    app = stores["app"]
    original_dispatch = app.state.session_event_dispatch

    async def fake_dispatch(_ctx: Any, session_id: str, event_body: Any) -> dict[str, Any]:
        assert event_body.type == "message"
        prompt_text = event_body.data["content"][0]["text"]
        stable_id = event_body.data.get("stable_id")
        conv_store.append(
            session_id,
            [
                NewConversationItem(
                    type="message",
                    response_id=f"resp_{uuid.uuid4().hex[:8]}",
                    data=MessageData(
                        role="user",
                        content=[{"type": "input_text", "text": prompt_text}],
                    ),
                    stable_id=stable_id,
                )
            ],
        )
        item = conv_store.get_item(session_id, stable_id) if stable_id else None
        _append_msg(conv_store, session_id, "assistant", f"Summary: {prompt_text}")
        return {"queued": True, "item_id": item.id if item else None}

    app.state.session_event_dispatch = fake_dispatch
    try:
        sw_blocked = await client.post(
            f"/v1/bots/{PRIMARY_BOT_ID}/switch-runtime",
            headers=_OWNER_HEADERS,
            json={"agent_id": codex_agent["id"], "context_mode": "status"},
        )
        assert sw_blocked.status_code == 201, sw_blocked.text
        assert sw_blocked.json()["pre_flushed"] is False
        new_sid = sw_blocked.json()["session_id"]
        transfer_id = sw_blocked.json()["transfer_id"]
        # Old Home Chat stays active until the pending target verifies.
        home_before = (
            await client.get(f"/v1/bots/{PRIMARY_BOT_ID}", headers=_OWNER_HEADERS)
        ).json()["bot"]["home_session_id"]
        assert home_before == jarvis_sid
        verified = await client.post(
            f"/v1/bots/{PRIMARY_BOT_ID}/handoffs/{transfer_id}/verify",
            headers=_OWNER_HEADERS,
        )
        assert verified.status_code == 200, verified.text
        assert verified.json()["transfer_status"] == "promoted"

        # On the new session (no_memory off), add a turn and switch back -> pre_flushed=True.
        _append_msg(conv_store, new_sid, "user", "Remember to ship Phase 1 with FTS5 recall.")
        sw_ok = await client.post(
            f"/v1/bots/{PRIMARY_BOT_ID}/switch-runtime",
            headers=_OWNER_HEADERS,
            json={"agent_id": claude_agent["id"], "context_mode": "status"},
        )
        assert sw_ok.status_code == 201, sw_ok.text
        assert sw_ok.json()["pre_flushed"] is True
        sw_verified = await client.post(
            f"/v1/bots/{PRIMARY_BOT_ID}/handoffs/{sw_ok.json()['transfer_id']}/verify",
            headers=_OWNER_HEADERS,
        )
        assert sw_verified.status_code == 200, sw_verified.text
        assert sw_verified.json()["transfer_status"] == "promoted"
    finally:
        app.state.session_event_dispatch = original_dispatch
    mem_entries = bot_store.list_memory_readonly(_OWNER, PRIMARY_BOT_ID)
    handoff_note = next(
        (e for e in mem_entries if e.path == "topics/runtime-handoff-latest.md"),
        None,
    )
    assert handoff_note is not None
    assert "FTS5 recall" in handoff_note.content
    # New session snapshot was eagerly frozen
    assert bot_store.get_session_snapshot_readonly(_OWNER, sw_ok.json()["session_id"]) is not None
