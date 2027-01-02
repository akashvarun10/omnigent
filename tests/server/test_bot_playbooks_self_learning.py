"""Tests for self-learning bot playbooks: repeated-run drafts, review, rollback, sharing."""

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

from omnigent.entities import (
    FunctionCallData,
    FunctionCallOutputData,
    MessageData,
    NewConversationItem,
)
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.runner.session_init_protocol import SESSION_INIT_PAYLOAD_KEY
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.session_instructions import with_session_instructions
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.bot_store import PRIMARY_BOT_ID, BotStore, clear_bot_store_cache
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store import BOT_ID_LABEL_KEY, BOT_NO_MEMORY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.conftest import ControllableMockClient, _app_client
from tests.server.helpers import create_test_agent

_OWNER = "alice@example.com"
_OWNER_HEADERS = {"X-Forwarded-Email": _OWNER}
_STRANGER = "bob@example.com"
_STRANGER_HEADERS = {"X-Forwarded-Email": _STRANGER}
_PRICE_GOAL = (
    "Check the price of the Acme widget for alice@example.com at /Users/alice/price-scout"
)
_PRICE_TOOLS = ["search_prices", "compare_prices", "format_price"]
_PRICE_ARGS = {
    "search_prices": {
        "email": "alice@example.com",
        "url": "https://shop.example.com/item/123456",
        "api_key": "ghp_abcdefghijklmnopqrstuvwxyz123456",
    },
    "compare_prices": {"threshold": "100"},
    "format_price": {"currency": "USD"},
}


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
        "perm_store": perm_store,
        "bot_store": BotStore(db_uri),
    }


@pytest_asyncio.fixture()
async def playbook_env(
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


def _create_bot_session(
    conv_store: SqlAlchemyConversationStore,
    perm_store: SqlAlchemyPermissionStore,
    *,
    bot_id: str = PRIMARY_BOT_ID,
    title: str = "Bot session",
    no_memory: bool = False,
):
    labels = {BOT_ID_LABEL_KEY: bot_id}
    if no_memory:
        labels[BOT_NO_MEMORY_LABEL_KEY] = "1"
    conversation = conv_store.create_conversation(title=title, labels=labels)
    perm_store.grant(_OWNER, conversation.id, LEVEL_OWNER)
    return conversation


def _append_turn(
    conv_store: SqlAlchemyConversationStore,
    session_id: str,
    *,
    goal: str,
    tools: list[str],
    args_by_tool: dict[str, dict[str, Any]] | None = None,
) -> None:
    args_by_tool = args_by_tool or {}
    response_id = f"resp_{uuid.uuid4().hex[:8]}"
    items = [
        NewConversationItem(
            type="message",
            response_id=response_id,
            data=MessageData(
                role="user",
                content=[{"type": "input_text", "text": goal}],
            ),
        )
    ]
    for index, tool in enumerate(tools):
        call_id = f"call_{uuid.uuid4().hex[:8]}_{index}"
        items.append(
            NewConversationItem(
                type="function_call",
                response_id=response_id,
                data=FunctionCallData(
                    call_id=call_id,
                    name=tool,
                    arguments=json.dumps(args_by_tool.get(tool, {})),
                    agent="claude-sdk",
                ),
            )
        )
        items.append(
            NewConversationItem(
                type="function_call_output",
                response_id=response_id,
                data=FunctionCallOutputData(call_id=call_id, output="ok"),
            )
        )
    items.append(
        NewConversationItem(
            type="message",
            response_id=response_id,
            data=MessageData(
                role="assistant",
                content=[{"type": "output_text", "text": "Completed the price check."}],
                agent="claude-sdk",
            ),
        )
    )
    conv_store.append(session_id, items)


def _memory_by_path(client_entries: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {entry["path"]: entry for entry in client_entries}


@pytest.mark.asyncio
async def test_repeated_price_checks_generate_single_redacted_draft_and_approval_enforced(
    playbook_env: tuple[httpx.AsyncClient, dict[str, Any]],
) -> None:
    client, stores = playbook_env
    conv_store: SqlAlchemyConversationStore = stores["conv_store"]
    perm_store: SqlAlchemyPermissionStore = stores["perm_store"]
    bot_store: BotStore = stores["bot_store"]

    await client.get("/v1/bots", headers=_OWNER_HEADERS)
    home = _create_bot_session(conv_store, perm_store, title="Home")
    bot_store.update_bot(_OWNER, PRIMARY_BOT_ID, home_session_id=home.id)
    for index in range(3):
        session = _create_bot_session(conv_store, perm_store, title=f"Price {index}")
        _append_turn(
            conv_store,
            session.id,
            goal=_PRICE_GOAL,
            tools=_PRICE_TOOLS,
            args_by_tool=_PRICE_ARGS,
        )

    generate = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/playbooks/generate",
        headers=_OWNER_HEADERS,
        json={"min_runs": 2},
    )
    assert generate.status_code == 200, generate.text
    result = generate.json()
    assert len(result["drafts"]) == 1
    draft = result["drafts"][0]
    assert draft["kind"] == "playbook"
    assert draft["status"] == "staged"
    assert draft["version"] == 1
    assert draft["confidence"] > 0.5
    assert draft["required_tools"] == _PRICE_TOOLS
    assert len(draft["inputs"]) >= 1
    assert len(draft["steps"]) == 3
    assert len(draft["success_criteria"]) >= 1
    assert len(draft["source_refs"]) == 3
    assert len({ref["session_id"] for ref in draft["source_refs"]}) == 3
    assert draft["content"].count("## When to Use") == 1
    serialized = json.dumps(draft)
    assert "alice@example.com" not in serialized
    assert "/Users/alice" not in serialized
    assert "ghp_" not in serialized
    assert "{{email}}" in draft["content"]
    assert "{{path}}" in draft["content"]
    assert "never widen tool access" in draft["content"]

    # Re-running over the same evidence updates the same single draft.
    rerun = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/playbooks/generate",
        headers=_OWNER_HEADERS,
        json={},
    )
    assert rerun.status_code == 200, rerun.text
    assert len(rerun.json()["drafts"]) == 1
    assert rerun.json()["drafts"][0]["path"] == draft["path"]
    memory_resp = await client.get(f"/v1/bots/{PRIMARY_BOT_ID}/memory", headers=_OWNER_HEADERS)
    playbooks = [entry for entry in memory_resp.json()["entries"] if entry["kind"] == "playbook"]
    assert len(playbooks) == 1

    # A staged draft is unavailable in the prompt until a human approves it.
    home_conv = conv_store.get_conversation(home.id)
    assert home_conv is not None
    before_snapshot = await with_session_instructions({SESSION_INIT_PAYLOAD_KEY: {}}, home_conv)
    before_prompt = before_snapshot[SESSION_INIT_PAYLOAD_KEY]["session_instructions"]
    assert draft["path"] not in before_prompt

    approve = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/playbooks/review",
        headers=_OWNER_HEADERS,
        json={"path": draft["path"], "decision": "approve"},
    )
    assert approve.status_code == 200, approve.text
    approved = approve.json()
    assert approved["status"] == "active"
    assert approved["reviewed_by"] == _OWNER
    assert approved["reviewed_at"] is not None
    assert approved["version"] == 1
    assert len(approved["revisions"]) == 1
    assert approved["revisions"][0]["reviewer"] == _OWNER

    refresh = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/snapshot/refresh",
        headers=_OWNER_HEADERS,
        json={},
    )
    assert refresh.status_code == 200, refresh.text
    after_snapshot = await with_session_instructions({SESSION_INIT_PAYLOAD_KEY: {}}, home_conv)
    after_prompt = after_snapshot[SESSION_INIT_PAYLOAD_KEY]["session_instructions"]
    assert f"[playbook] {draft['path']}" in after_prompt

    # Approving a non-staged playbook is rejected instead of silently reverting.
    second_approve = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/playbooks/review",
        headers=_OWNER_HEADERS,
        json={"path": draft["path"], "decision": "approve"},
    )
    assert second_approve.status_code == 400


@pytest.mark.asyncio
async def test_no_memory_private_and_failed_turns_are_excluded(
    playbook_env: tuple[httpx.AsyncClient, dict[str, Any]],
) -> None:
    client, stores = playbook_env
    conv_store: SqlAlchemyConversationStore = stores["conv_store"]
    perm_store: SqlAlchemyPermissionStore = stores["perm_store"]
    await client.get("/v1/bots", headers=_OWNER_HEADERS)

    excluded_ids: set[str] = set()
    for index in range(2):
        private_session = _create_bot_session(
            conv_store, perm_store, title=f"Private {index}", no_memory=True
        )
        excluded_ids.add(private_session.id)
        _append_turn(conv_store, private_session.id, goal=_PRICE_GOAL, tools=_PRICE_TOOLS)
    for index in range(2):
        failed_session = _create_bot_session(conv_store, perm_store, title=f"Failed {index}")
        excluded_ids.add(failed_session.id)
        _append_turn(conv_store, failed_session.id, goal=_PRICE_GOAL, tools=_PRICE_TOOLS)
        conv_store.set_session_live_status(failed_session.id, "failed")

    excluded = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/playbooks/generate",
        headers=_OWNER_HEADERS,
        json={},
    )
    assert excluded.status_code == 200, excluded.text
    assert excluded.json()["drafts"] == []

    successful_ids: set[str] = set()
    for index in range(2):
        session = _create_bot_session(conv_store, perm_store, title=f"Success {index}")
        successful_ids.add(session.id)
        _append_turn(conv_store, session.id, goal=_PRICE_GOAL, tools=_PRICE_TOOLS)

    generated = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/playbooks/generate",
        headers=_OWNER_HEADERS,
        json={},
    )
    assert generated.status_code == 200, generated.text
    drafts = generated.json()["drafts"]
    assert len(drafts) == 1
    ref_sessions = {ref["session_id"] for ref in drafts[0]["source_refs"]}
    assert ref_sessions == successful_ids
    assert ref_sessions.isdisjoint(excluded_ids)


@pytest.mark.asyncio
async def test_versioned_diff_rollback_sharing_isolation_and_retirement(
    playbook_env: tuple[httpx.AsyncClient, dict[str, Any]],
) -> None:
    client, stores = playbook_env
    conv_store: SqlAlchemyConversationStore = stores["conv_store"]
    perm_store: SqlAlchemyPermissionStore = stores["perm_store"]

    await client.get("/v1/bots", headers=_OWNER_HEADERS)
    second_bot = await client.post(
        "/v1/bots",
        headers=_OWNER_HEADERS,
        json={"name": "Second Bot", "slug": "second-bot"},
    )
    assert second_bot.status_code == 201, second_bot.text
    second_id = second_bot.json()["id"]
    third_bot = await client.post(
        "/v1/bots",
        headers=_OWNER_HEADERS,
        json={"name": "Third Bot", "slug": "third-bot"},
    )
    assert third_bot.status_code == 201, third_bot.text
    third_id = third_bot.json()["id"]

    for index in range(2):
        session = _create_bot_session(conv_store, perm_store, title=f"Price {index}")
        _append_turn(conv_store, session.id, goal=_PRICE_GOAL, tools=_PRICE_TOOLS)
    first = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/playbooks/generate",
        headers=_OWNER_HEADERS,
        json={},
    )
    assert first.status_code == 200, first.text
    first_draft = first.json()["drafts"][0]
    v1_approve = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/playbooks/review",
        headers=_OWNER_HEADERS,
        json={"path": first_draft["path"], "decision": "approve"},
    )
    assert v1_approve.status_code == 200, v1_approve.text
    v1_content = v1_approve.json()["content"]
    approved_path = v1_approve.json()["path"]

    # Isolation: the other bots do not see the primary bot's playbook.
    second_memory = await client.get(f"/v1/bots/{second_id}/memory", headers=_OWNER_HEADERS)
    assert [e for e in second_memory.json()["entries"] if e["kind"] == "playbook"] == []
    third_memory = await client.get(f"/v1/bots/{third_id}/memory", headers=_OWNER_HEADERS)
    assert [e for e in third_memory.json()["entries"] if e["kind"] == "playbook"] == []

    # New runs with a changed tool sequence propose a versioned diff, not a duplicate.
    for index in range(2):
        session = _create_bot_session(conv_store, perm_store, title=f"Price v2 {index}")
        _append_turn(
            conv_store,
            session.id,
            goal=_PRICE_GOAL,
            tools=[*_PRICE_TOOLS, "notify_price"],
        )
    second = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/playbooks/generate",
        headers=_OWNER_HEADERS,
        json={},
    )
    assert second.status_code == 200, second.text
    v2_draft = second.json()["drafts"][0]
    assert v2_draft["status"] == "staged"
    assert v2_draft["path"] != approved_path
    assert v2_draft["target_path"] == approved_path
    assert v2_draft["version"] == 2
    assert v2_draft["base_version"] == 1
    assert "@@" in v2_draft["proposed_diff"]
    assert "notify_price" in v2_draft["proposed_diff"]

    memory_before_approve = _memory_by_path(
        (await client.get(f"/v1/bots/{PRIMARY_BOT_ID}/memory", headers=_OWNER_HEADERS)).json()[
            "entries"
        ]
    )
    assert memory_before_approve[approved_path]["status"] == "active"
    assert memory_before_approve[approved_path]["content"] == v1_content
    assert memory_before_approve[v2_draft["path"]]["status"] == "staged"

    # Staged drafts cannot be shared before approval.
    staged_share = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/playbooks/review",
        headers=_OWNER_HEADERS,
        json={
            "path": v2_draft["path"],
            "decision": "share",
            "shared_with_bot_ids": [second_id],
        },
    )
    assert staged_share.status_code == 400

    v2_approve = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/playbooks/review",
        headers=_OWNER_HEADERS,
        json={"path": v2_draft["path"], "decision": "approve"},
    )
    assert v2_approve.status_code == 200, v2_approve.text
    v2_entry = v2_approve.json()
    assert v2_entry["path"] == approved_path
    assert v2_entry["version"] == 2
    assert [revision["version"] for revision in v2_entry["revisions"]] == [1, 2]
    assert "notify_price" in v2_entry["content"]
    assert v2_entry["reviewed_by"] == _OWNER
    active_playbooks = [
        entry
        for entry in (
            await client.get(f"/v1/bots/{PRIMARY_BOT_ID}/memory", headers=_OWNER_HEADERS)
        ).json()["entries"]
        if entry["kind"] == "playbook" and entry["status"] == "active"
    ]
    assert len(active_playbooks) == 1

    # Rollback restores the previous approved revision and records the reviewer.
    rollback = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/playbooks/review",
        headers=_OWNER_HEADERS,
        json={"path": approved_path, "decision": "rollback"},
    )
    assert rollback.status_code == 200, rollback.text
    rolled = rollback.json()
    assert rolled["version"] == 1
    assert rolled["content"] == v1_content
    assert rolled["status"] == "active"
    assert rolled["reviewed_by"] == _OWNER
    assert {revision["version"] for revision in rolled["revisions"]} == {1, 2}

    # Scoped sharing exposes only the approved copy to selected bots.
    share = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/playbooks/review",
        headers=_OWNER_HEADERS,
        json={
            "path": approved_path,
            "decision": "share",
            "shared_with_bot_ids": [second_id],
        },
    )
    assert share.status_code == 200, share.text
    assert share.json()["shared_with_bot_ids"] == [second_id]
    shared_memory = _memory_by_path(
        (await client.get(f"/v1/bots/{second_id}/memory", headers=_OWNER_HEADERS)).json()[
            "entries"
        ]
    )
    shared_copy = shared_memory[approved_path]
    assert shared_copy["status"] == "active"
    assert shared_copy["shared_from_bot_id"] == PRIMARY_BOT_ID
    assert shared_copy["required_tools"] == _PRICE_TOOLS
    assert (await client.get(f"/v1/bots/{third_id}/memory", headers=_OWNER_HEADERS)).json()[
        "entries"
    ] == []
    assert (
        json.loads((await client.get(f"/v1/bots/{second_id}", headers=_OWNER_HEADERS)).text)[
            "bot"
        ]["preferred_skills"]
        == []
    )

    # Repeated failures suggest retirement without widening tool access or bot settings.
    for index in range(3):
        outcome = await client.post(
            f"/v1/bots/{PRIMARY_BOT_ID}/playbooks/outcomes",
            headers=_OWNER_HEADERS,
            json={
                "path": approved_path,
                "success": False,
                "tools_used": ["search_prices"],
                "note": f"failed attempt {index}",
            },
        )
        assert outcome.status_code == 200, outcome.text
    retired = outcome.json()
    assert retired["retirement_suggested"] is True
    assert retired["consecutive_failures"] == 3
    assert retired["failure_count"] == 3
    assert retired["required_tools"] == _PRICE_TOOLS
    assert (
        json.loads((await client.get(f"/v1/bots/{PRIMARY_BOT_ID}", headers=_OWNER_HEADERS)).text)[
            "bot"
        ]["preferred_skills"]
        == []
    )
    assert (
        json.loads((await client.get(f"/v1/bots/{second_id}", headers=_OWNER_HEADERS)).text)[
            "bot"
        ]["preferred_skills"]
        == []
    )

    # unexpected extra tools are recorded but never added to required tools.
    widened = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/playbooks/outcomes",
        headers=_OWNER_HEADERS,
        json={
            "path": approved_path,
            "success": True,
            "tools_used": [*_PRICE_TOOLS, "shell"],
        },
    )
    assert widened.status_code == 200, widened.text
    assert widened.json()["required_tools"] == _PRICE_TOOLS
    assert widened.json()["outcomes"][-1]["unexpected_tools"] == ["shell"]


@pytest.mark.asyncio
async def test_draft_edit_dismiss_and_manual_dream_suggestions(
    playbook_env: tuple[httpx.AsyncClient, dict[str, Any]],
) -> None:
    client, stores = playbook_env
    conv_store: SqlAlchemyConversationStore = stores["conv_store"]
    perm_store: SqlAlchemyPermissionStore = stores["perm_store"]
    await client.get("/v1/bots", headers=_OWNER_HEADERS)

    for index in range(2):
        session = _create_bot_session(conv_store, perm_store, title=f"Price {index}")
        _append_turn(conv_store, session.id, goal=_PRICE_GOAL, tools=_PRICE_TOOLS)
    for index in range(2):
        session = _create_bot_session(conv_store, perm_store, title=f"Invoice {index}")
        _append_turn(
            conv_store,
            session.id,
            goal="Summarize the monthly invoice for alice@example.com",
            tools=["read_invoice", "summarize_invoice"],
        )

    dream = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/dream",
        headers=_OWNER_HEADERS,
    )
    assert dream.status_code == 200, dream.text
    drafts = dream.json()["suggestions"]
    assert len(drafts) == 2
    price_draft = next(draft for draft in drafts if "price" in draft["path"])
    invoice_draft = next(draft for draft in drafts if "invoice" in draft["path"])

    edited_content = (
        "## When to Use\nEdited price check.\n\n"
        "## Procedure\n1. Search prices.\n2. Compare prices.\n3. Format result.\n\n"
        "## Pitfalls\n- Never widen tool access.\n\n"
        "## Verification\n- Price reported."
    )
    edited = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/playbooks/review",
        headers=_OWNER_HEADERS,
        json={
            "path": price_draft["path"],
            "decision": "edit",
            "content": edited_content,
            "description": "Edited price skill",
        },
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["status"] == "staged"
    assert edited.json()["content"] == edited_content
    assert edited.json()["reviewed_by"] == _OWNER

    approved = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/playbooks/review",
        headers=_OWNER_HEADERS,
        json={"path": price_draft["path"], "decision": "approve"},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["content"] == edited_content

    dismissed = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/playbooks/review",
        headers=_OWNER_HEADERS,
        json={"path": invoice_draft["path"], "decision": "dismiss"},
    )
    assert dismissed.status_code == 200, dismissed.text
    assert dismissed.json()["status"] == "archived"
    assert dismissed.json()["reviewed_by"] == _OWNER


@pytest.mark.asyncio
async def test_single_session_multiple_turns_do_not_create_draft_until_distinct_sessions(
    playbook_env: tuple[httpx.AsyncClient, dict[str, Any]],
) -> None:
    client, stores = playbook_env
    conv_store: SqlAlchemyConversationStore = stores["conv_store"]
    perm_store: SqlAlchemyPermissionStore = stores["perm_store"]
    await client.get("/v1/bots", headers=_OWNER_HEADERS)

    session_one = _create_bot_session(conv_store, perm_store, title="Repeated turns")
    _append_turn(conv_store, session_one.id, goal=_PRICE_GOAL, tools=_PRICE_TOOLS)
    _append_turn(conv_store, session_one.id, goal=_PRICE_GOAL, tools=_PRICE_TOOLS)

    first = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/playbooks/generate",
        headers=_OWNER_HEADERS,
        json={},
    )
    assert first.status_code == 200, first.text
    assert first.json()["drafts"] == []

    session_two = _create_bot_session(conv_store, perm_store, title="Second session")
    _append_turn(conv_store, session_two.id, goal=_PRICE_GOAL, tools=_PRICE_TOOLS)

    second = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/playbooks/generate",
        headers=_OWNER_HEADERS,
        json={},
    )
    assert second.status_code == 200, second.text
    drafts = second.json()["drafts"]
    assert len(drafts) == 1
    assert {ref["session_id"] for ref in drafts[0]["source_refs"]} == {
        session_one.id,
        session_two.id,
    }


@pytest.mark.asyncio
async def test_other_user_cannot_generate_list_review_share_or_record_outcomes(
    playbook_env: tuple[httpx.AsyncClient, dict[str, Any]],
) -> None:
    client, stores = playbook_env
    conv_store: SqlAlchemyConversationStore = stores["conv_store"]
    perm_store: SqlAlchemyPermissionStore = stores["perm_store"]
    await client.get("/v1/bots", headers=_OWNER_HEADERS)
    specialist = await client.post(
        "/v1/bots",
        headers=_OWNER_HEADERS,
        json={"name": "Price Specialist", "slug": "price-specialist"},
    )
    assert specialist.status_code == 201, specialist.text
    bot_id = specialist.json()["id"]
    for index in range(2):
        session = _create_bot_session(
            conv_store,
            perm_store,
            bot_id=bot_id,
            title=f"Specialist price {index}",
        )
        _append_turn(conv_store, session.id, goal=_PRICE_GOAL, tools=_PRICE_TOOLS)
    generated = await client.post(
        f"/v1/bots/{bot_id}/playbooks/generate",
        headers=_OWNER_HEADERS,
        json={},
    )
    assert generated.status_code == 200, generated.text
    draft = generated.json()["drafts"][0]

    assert (
        await client.post(
            f"/v1/bots/{bot_id}/playbooks/generate",
            headers=_STRANGER_HEADERS,
            json={},
        )
    ).status_code == 404
    assert (
        await client.get(f"/v1/bots/{bot_id}/playbooks", headers=_STRANGER_HEADERS)
    ).status_code == 404
    assert (
        await client.get(f"/v1/bots/{bot_id}/memory", headers=_STRANGER_HEADERS)
    ).status_code == 404
    assert (
        await client.post(
            f"/v1/bots/{bot_id}/playbooks/review",
            headers=_STRANGER_HEADERS,
            json={"path": draft["path"], "decision": "approve"},
        )
    ).status_code == 404
    assert (
        await client.post(
            f"/v1/bots/{bot_id}/playbooks/share",
            headers=_STRANGER_HEADERS,
            json={"path": draft["path"], "shared_with_bot_ids": []},
        )
    ).status_code == 404
    assert (
        await client.post(
            f"/v1/bots/{bot_id}/playbooks/outcomes",
            headers=_STRANGER_HEADERS,
            json={"path": draft["path"], "success": True, "tools_used": []},
        )
    ).status_code == 404

    owner_memory = await client.get(f"/v1/bots/{bot_id}/memory", headers=_OWNER_HEADERS)
    assert owner_memory.status_code == 200, owner_memory.text
    stored = _memory_by_path(owner_memory.json()["entries"])
    assert stored[draft["path"]]["status"] == "staged"


@pytest.mark.asyncio
async def test_bot_caller_cannot_review_share_rollback_or_read_staged_drafts(
    playbook_env: tuple[httpx.AsyncClient, dict[str, Any]],
) -> None:
    client, stores = playbook_env
    conv_store: SqlAlchemyConversationStore = stores["conv_store"]
    perm_store: SqlAlchemyPermissionStore = stores["perm_store"]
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
    assert ensure.status_code == 201, ensure.text
    home_sid = ensure.json()["session_id"]
    runner_token = "tok_bot_caller_secret"
    conv_store.replace_runner_id(home_sid, token_bound_runner_id(runner_token))
    bot_headers = {
        **_OWNER_HEADERS,
        ORCHESTRATION_SOURCE_HEADER: home_sid,
        RUNNER_TUNNEL_TOKEN_HEADER: runner_token,
    }

    for index in range(2):
        session = _create_bot_session(conv_store, perm_store, title=f"Price {index}")
        _append_turn(conv_store, session.id, goal=_PRICE_GOAL, tools=_PRICE_TOOLS)
    generated = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/playbooks/generate",
        headers=_OWNER_HEADERS,
        json={},
    )
    assert generated.status_code == 200, generated.text
    draft = generated.json()["drafts"][0]
    draft_path = draft["path"]

    active_path = "playbooks/active-caller-check.md"
    put_active = await client.put(
        f"/v1/bots/{PRIMARY_BOT_ID}/memory",
        headers=_OWNER_HEADERS,
        json={
            "path": active_path,
            "description": "Active workflow",
            "content": draft["content"],
            "kind": "playbook",
            "status": "active",
        },
    )
    assert put_active.status_code == 200, put_active.text

    approve = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/playbooks/review",
        headers=bot_headers,
        json={"path": draft_path, "decision": "approve"},
    )
    assert approve.status_code == 403
    share = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/playbooks/review",
        headers=bot_headers,
        json={
            "path": active_path,
            "decision": "share",
            "shared_with_bot_ids": [],
        },
    )
    assert share.status_code == 403
    rollback = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/playbooks/review",
        headers=bot_headers,
        json={"path": active_path, "decision": "rollback"},
    )
    assert rollback.status_code == 403

    bot_memory = await client.get(f"/v1/bots/{PRIMARY_BOT_ID}/memory", headers=bot_headers)
    assert bot_memory.status_code == 200, bot_memory.text
    memory_paths = {entry["path"] for entry in bot_memory.json()["entries"]}
    assert draft_path not in memory_paths
    assert active_path in memory_paths

    bot_memory_path = await client.get(
        f"/v1/bots/{PRIMARY_BOT_ID}/memory",
        headers=bot_headers,
        params={"path": draft_path},
    )
    assert bot_memory_path.status_code == 404

    bot_playbooks = await client.get(f"/v1/bots/{PRIMARY_BOT_ID}/playbooks", headers=bot_headers)
    assert bot_playbooks.status_code == 200, bot_playbooks.text
    assert bot_playbooks.json()["drafts"] == []
    assert draft_path not in {entry["path"] for entry in bot_playbooks.json()["playbooks"]}
    assert active_path in {entry["path"] for entry in bot_playbooks.json()["playbooks"]}

    owner_memory = await client.get(f"/v1/bots/{PRIMARY_BOT_ID}/memory", headers=_OWNER_HEADERS)
    stored = _memory_by_path(owner_memory.json()["entries"])
    assert stored[draft_path]["status"] == "staged"
