"""Integration tests for ``POST /v1/sessions/{source_id}/handoff``."""

from __future__ import annotations

import threading
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.entities import MessageData, NewConversationItem
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.managed_hosts import (
    managed_repo_labels,
    parse_sandbox_config,
    read_managed_repo_workspaces,
)
from omnigent.server.startup_inputs import ManagedStartupInputs
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store import (
    FORK_CARRY_HISTORY_LABEL_KEY,
    FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY,
    FORK_SOURCE_LABEL_KEY,
    HANDOFF_MODE_LABEL_KEY,
    HANDOFF_SOURCE_HARNESS_LABEL_KEY,
    HANDOFF_SOURCE_LABEL_KEY,
    ROLE_APPROVAL_REQUIRED_LABEL_KEY,
    SIDE_CHAT_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.conftest import ControllableMockClient, _app_client
from tests.server.helpers import (
    FakeSandboxLauncher,
    create_test_agent,
    install_fake_modal_launcher,
)
from tests.server.integration.test_sessions_endpoints import _create_session

pytestmark = pytest.mark.asyncio

_OWNER = "alice@example.com"
_COLLAB = "bob@example.com"
_STRANGER = "eve@example.com"


def _seed_items(db_uri: str, session_id: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    store.append(
        session_id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_1",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "Fix the OAuth token refresh bug"}],
                ),
            ),
            NewConversationItem(
                type="message",
                response_id="resp_1",
                data=MessageData(
                    role="assistant",
                    agent="claude-native",
                    content=[
                        {"type": "output_text", "text": "Found stale expiry check in auth.py."}
                    ],
                ),
            ),
            NewConversationItem(
                type="message",
                response_id="resp_2",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "Add unit tests for clock skew"}],
                ),
            ),
        ],
    )


@pytest_asyncio.fixture()
async def project_auth_client(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    mock_llm: ControllableMockClient,
) -> AsyncIterator[httpx.AsyncClient]:
    """Auth-enabled HTTP client with projects wired."""
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        comment_store=SqlAlchemyCommentStore(db_uri),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        project_store=SqlAlchemyProjectStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
    )
    async with _app_client(app, mock_llm, tmp_path) as c:
        yield c


async def test_handoff_offline_out_of_quota_source_succeeds_with_zero_provider_calls(
    client: httpx.AsyncClient,
    db_uri: str,
    mock_llm: ControllableMockClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Offline / failed / out-of-quota source hands off using stored items only."""
    source_agent = await create_test_agent(
        client,
        name="claude-src",
        executor={"type": "omnigent", "config": {"harness": "claude-native"}},
    )
    target_agent = await create_test_agent(
        client,
        name="codex-dst",
        executor={"type": "omnigent", "config": {"harness": "codex-native"}},
    )
    source_resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": source_agent["id"],
            "title": "Quota exhausted run",
            "workspace": "/tmp/repo",
        },
    )
    assert source_resp.status_code == 201, source_resp.text
    source = source_resp.json()
    _seed_items(db_uri, source["id"])

    store = SqlAlchemyConversationStore(db_uri)
    assert store.set_runner_id(source["id"], "runner_offline_123")
    store.set_session_live_status(source["id"], "failed")

    # Fail loudly if any LLM call is attempted during handoff.
    mock_llm.add_call(exception=AssertionError("LLM must not be called during handoff"))

    # Fail loudly if anything tries to contact a runner client for the source.
    from omnigent.server.routes._sessions import helpers as session_helpers

    async def _forbid_runner(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Runner client must not be contacted during handoff")

    monkeypatch.setattr(session_helpers, "_get_runner_client", _forbid_runner)

    source_before = (await client.get(f"/v1/sessions/{source['id']}")).json()
    source_items_before = (await client.get(f"/v1/sessions/{source['id']}/items")).json()["data"]

    resp = await client.post(
        f"/v1/sessions/{source['id']}/handoff",
        json={
            "agent_id": target_agent["id"],
            "mode": "status",
            "title": "Continue on Codex",
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    new_session = body["session"]

    assert new_session["id"] != source["id"]
    assert new_session["title"] == "Continue on Codex"
    assert new_session["harness"] == "codex-native"
    assert body["mode"] == "status"
    assert body["source_item_count"] == 3
    assert "Fix the OAuth token refresh bug" in body["handoff_prompt"]
    assert "Found stale expiry check in auth.py." in body["handoff_prompt"]
    assert "Add unit tests for clock skew" in body["handoff_prompt"]

    # Provenance labels set; fork labels absent; inference_snapshot not copied.
    labels = new_session["labels"]
    assert labels[HANDOFF_SOURCE_LABEL_KEY] == source["id"]
    assert labels[HANDOFF_MODE_LABEL_KEY] == "status"
    assert labels[HANDOFF_SOURCE_HARNESS_LABEL_KEY] == "claude-native"
    assert FORK_SOURCE_LABEL_KEY not in labels
    assert FORK_CARRY_HISTORY_LABEL_KEY not in labels
    assert FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY not in labels

    # Source session left untouched.
    source_after = (await client.get(f"/v1/sessions/{source['id']}")).json()
    source_items_after = (await client.get(f"/v1/sessions/{source['id']}/items")).json()["data"]
    assert source_after["title"] == "Quota exhausted run"
    assert source_after["labels"] == source_before["labels"]
    assert [i["id"] for i in source_items_after] == [i["id"] for i in source_items_before]


async def test_handoff_cross_harness_antigravity_native_and_no_inference_snapshot_copy(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """Cross-harness handoffs work with antigravity-native and never copy inference_snapshot."""
    agy_agent = await create_test_agent(
        client,
        name="agy-agent",
        executor={"type": "omnigent", "config": {"harness": "antigravity-native"}},
    )
    claude_agent = await create_test_agent(
        client,
        name="claude-agent",
        executor={"type": "omnigent", "config": {"harness": "claude-sdk"}},
    )
    pi_agent = await create_test_agent(
        client,
        name="pi-agent",
        executor={"type": "omnigent", "config": {"harness": "pi-native"}},
    )

    source = await _create_session(client, claude_agent["id"], title="SDK research")
    _seed_items(db_uri, source["id"])

    # Seed an inference_snapshot on the source metadata row directly; handoff must NOT copy it.
    import json

    from sqlalchemy import update

    from omnigent.db.db_models import SqlConversationMetadata
    from omnigent.db.utils import get_or_create_engine

    with get_or_create_engine(db_uri).begin() as conn:
        conn.execute(
            update(SqlConversationMetadata)
            .where(SqlConversationMetadata.id == source["id"])
            .values(
                inference_snapshot=json.dumps(
                    {
                        "owner_id": "local",
                        "harness": "claude-sdk",
                        "runtime_config": {"provider": "anthropic"},
                    }
                )
            )
        )

    # Antigravity has no pre-execution tool policy hook, so verified handoff fails closed.
    unsupported = await client.post(
        f"/v1/sessions/{source['id']}/handoff",
        json={"agent_id": agy_agent["id"], "mode": "transcript"},
    )
    assert unsupported.status_code == 400
    assert "not supported" in unsupported.text

    resp = await client.post(
        f"/v1/sessions/{source['id']}/handoff",
        json={"agent_id": pi_agent["id"], "mode": "transcript"},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    handed_off = body["session"]

    assert handed_off["harness"] == "pi-native"
    assert handed_off["title"] == "Handoff from SDK research"
    assert handed_off["labels"][HANDOFF_SOURCE_LABEL_KEY] == source["id"]
    assert handed_off["labels"][HANDOFF_MODE_LABEL_KEY] == "transcript"
    assert handed_off["labels"][HANDOFF_SOURCE_HARNESS_LABEL_KEY] == "claude-sdk"
    assert "User: Fix the OAuth token refresh bug" in body["handoff_prompt"]
    assert "Assistant: Found stale expiry check in auth.py." in body["handoff_prompt"]

    store = SqlAlchemyConversationStore(db_uri)
    stored_target = store.get_conversation(handed_off["id"])
    assert stored_target is not None
    assert stored_target.inference_snapshot is None

    # Reverse direction: pi-native -> claude-sdk
    resp_back = await client.post(
        f"/v1/sessions/{handed_off['id']}/handoff",
        json={"agent_id": claude_agent["id"], "mode": "status"},
    )
    assert resp_back.status_code == 201, resp_back.text
    back_body = resp_back.json()
    assert back_body["session"]["harness"] == "claude-sdk"
    assert back_body["session"]["labels"][HANDOFF_SOURCE_HARNESS_LABEL_KEY] == "pi-native"


async def test_handoff_child_and_side_chat_create_top_level_session(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """Handing off a sub-agent child or side-chat creates a top-level standalone session."""
    parent_agent = await create_test_agent(
        client,
        name="parent-agent",
        sub_agents=[{"name": "worker"}],
    )
    target_agent = await create_test_agent(
        client,
        name="target-agent",
        executor={"type": "omnigent", "config": {"harness": "codex-native"}},
    )
    parent = await _create_session(client, parent_agent["id"], title="Parent")

    child_resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": parent_agent["id"],
            "parent_session_id": parent["id"],
            "sub_agent_name": "worker",
            "title": "Worker subagent",
        },
    )
    assert child_resp.status_code == 201, child_resp.text
    child = child_resp.json()
    _seed_items(db_uri, child["id"])

    child_handoff = await client.post(
        f"/v1/sessions/{child['id']}/handoff",
        json={"agent_id": target_agent["id"], "mode": "status"},
    )
    assert child_handoff.status_code == 201, child_handoff.text
    new_from_child = child_handoff.json()["session"]
    assert new_from_child["parent_session_id"] is None
    assert new_from_child["kind"] == "default"
    assert new_from_child["root_conversation_id"] == new_from_child["id"]

    # Side-chat source
    side_resp = await client.post(
        f"/v1/sessions/{parent['id']}/fork",
        json={"side_chat": True, "title": "Side question"},
    )
    assert side_resp.status_code == 201, side_resp.text
    side_chat = side_resp.json()
    assert side_chat["labels"].get(SIDE_CHAT_LABEL_KEY) == "1"

    side_handoff = await client.post(
        f"/v1/sessions/{side_chat['id']}/handoff",
        json={"agent_id": target_agent["id"], "mode": "status"},
    )
    assert side_handoff.status_code == 201, side_handoff.text
    new_from_side = side_handoff.json()["session"]
    assert new_from_side["parent_session_id"] is None
    assert new_from_side["kind"] == "default"
    assert new_from_side["root_conversation_id"] == new_from_side["id"]
    assert SIDE_CHAT_LABEL_KEY not in new_from_side["labels"]
    assert SIDE_CHAT_SOURCE_LABEL_KEY not in new_from_side["labels"]


async def test_handoff_acl_spoof_and_project_swallow(
    project_auth_client: httpx.AsyncClient,
) -> None:
    """Enforce source READ ACL, label spoof rejection, and foreign project unfiling."""
    owner_headers = {"X-Forwarded-Email": _OWNER}
    collab_headers = {"X-Forwarded-Email": _COLLAB}
    stranger_headers = {"X-Forwarded-Email": _STRANGER}

    owner_agent = await create_test_agent(project_auth_client, name="owner-ag", user=_OWNER)
    collab_agent = await create_test_agent(project_auth_client, name="collab-ag", user=_COLLAB)

    # Owner creates a project and a session filed inside it.
    proj_resp = await project_auth_client.post(
        "/v1/projects",
        json={"name": "Owner Private Project"},
        headers=owner_headers,
    )
    assert proj_resp.status_code == 200, proj_resp.text
    project_id = proj_resp.json()["id"]

    source_resp = await project_auth_client.post(
        "/v1/sessions",
        json={
            "agent_id": owner_agent["id"],
            "project_id": project_id,
            "title": "Private source",
        },
        headers=owner_headers,
    )
    assert source_resp.status_code == 201, source_resp.text
    source = source_resp.json()

    # Unauthenticated -> 401
    unauth = await project_auth_client.post(
        f"/v1/sessions/{source['id']}/handoff",
        json={"agent_id": owner_agent["id"]},
    )
    assert unauth.status_code == 401

    # Stranger without READ -> 404
    denied = await project_auth_client.post(
        f"/v1/sessions/{source['id']}/handoff",
        json={"agent_id": collab_agent["id"]},
        headers=stranger_headers,
    )
    assert denied.status_code in (403, 404)

    # Spoofed reserved handoff labels -> 400 across handoff, create, and patch
    for reserved_key in (
        HANDOFF_SOURCE_LABEL_KEY,
        HANDOFF_MODE_LABEL_KEY,
        HANDOFF_SOURCE_HARNESS_LABEL_KEY,
    ):
        spoof_handoff = await project_auth_client.post(
            f"/v1/sessions/{source['id']}/handoff",
            json={"agent_id": owner_agent["id"], "labels": {reserved_key: "forged"}},
            headers=owner_headers,
        )
        assert spoof_handoff.status_code == 400, spoof_handoff.text

        spoof_create = await project_auth_client.post(
            "/v1/sessions",
            json={"agent_id": owner_agent["id"], "labels": {reserved_key: "forged"}},
            headers=owner_headers,
        )
        assert spoof_create.status_code == 400, spoof_create.text

        spoof_patch = await project_auth_client.patch(
            f"/v1/sessions/{source['id']}",
            json={"labels": {reserved_key: "forged"}},
            headers=owner_headers,
        )
        assert spoof_patch.status_code == 400, spoof_patch.text

    # Grant collaborator READ on source -> handoff succeeds, leaves foreign project unfiled
    grant_resp = await project_auth_client.put(
        f"/v1/sessions/{source['id']}/permissions",
        json={"user_id": _COLLAB, "level": 1},
        headers=owner_headers,
    )
    assert grant_resp.status_code == 200, grant_resp.text

    collab_handoff = await project_auth_client.post(
        f"/v1/sessions/{source['id']}/handoff",
        json={"agent_id": collab_agent["id"], "mode": "status"},
        headers=collab_headers,
    )
    assert collab_handoff.status_code == 201, collab_handoff.text
    collab_session = collab_handoff.json()["session"]
    assert collab_session["project_id"] is None
    assert collab_session["labels"][HANDOFF_SOURCE_LABEL_KEY] == source["id"]


async def test_handoff_managed_inherits_workspaces_and_sends_initial_input(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Managed handoff inherits source repos and queues prompt when send_immediately=True."""
    app.state.host_store = HostStore(db_uri)
    app.state.sandbox_config = parse_sandbox_config(
        {"server_url": "https://managed-test.example.com", "providers": [{"provider": "modal"}]}
    )
    app.state.startup_inputs = ManagedStartupInputs(
        SqlAlchemyConversationStore(db_uri), app.state.host_registry
    )
    gate = threading.Event()
    launcher = FakeSandboxLauncher(provision_gate=gate, fail_on_host_start=True)
    install_fake_modal_launcher(monkeypatch, launcher)

    agent = await create_test_agent(
        client,
        name="managed-agent",
        executor={"type": "omnigent", "config": {"harness": "claude-native"}},
    )
    repos = ["https://github.com/org/repo-one#main"]
    source = await _create_session(
        client,
        agent["id"],
        title="Managed source",
    )
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(source["id"], managed_repo_labels(repos))
    _seed_items(db_uri, source["id"])

    try:
        # send_immediately=True queues handoff_prompt as initial_input and inherits repos
        resp = await client.post(
            f"/v1/sessions/{source['id']}/handoff",
            json={
                "agent_id": agent["id"],
                "host_type": "managed",
                "mode": "status",
                "send_immediately": True,
            },
        )
        assert resp.status_code == 201, resp.text
        body = resp.json()
        session = (await client.get(f"/v1/sessions/{body['session']['id']}")).json()
        assert read_managed_repo_workspaces(session["labels"]) == repos
        assert len(session["pending_inputs"]) == 1
        assert session["pending_inputs"][0]["content"][0]["text"] == body["handoff_prompt"]

        # send_immediately=False does not queue initial_input
        resp_no_send = await client.post(
            f"/v1/sessions/{source['id']}/handoff",
            json={
                "agent_id": agent["id"],
                "host_type": "managed",
                "mode": "status",
                "workspace": None,
                "send_immediately": False,
            },
        )
        assert resp_no_send.status_code == 201, resp_no_send.text
        session_no_send = (
            await client.get(f"/v1/sessions/{resp_no_send.json()['session']['id']}")
        ).json()
        assert read_managed_repo_workspaces(session_no_send["labels"]) == []
        assert session_no_send["pending_inputs"] == []
    finally:
        gate.set()
        await app.state.startup_inputs.shutdown()


async def test_handoff_preserves_factory_approval_safety(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """Factory approval-required provenance on source enforces safe launch args on handoff."""
    safe_agent = await create_test_agent(
        client,
        name="safe-native",
        executor={"type": "omnigent", "config": {"harness": "claude-native"}},
    )
    bypass_agent = await create_test_agent(
        client,
        name="bypass-native",
        executor={
            "type": "omnigent",
            "config": {"harness": "claude-native", "permission_mode": "bypassPermissions"},
        },
    )
    source = await _create_session(client, safe_agent["id"], title="Role session")
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(source["id"], {ROLE_APPROVAL_REQUIRED_LABEL_KEY: "1"})

    # Switching to an agent whose spec skips approval must be rejected.
    bad_agent_resp = await client.post(
        f"/v1/sessions/{source['id']}/handoff",
        json={"agent_id": bypass_agent["id"]},
    )
    assert bad_agent_resp.status_code == 400, bad_agent_resp.text

    # Passing arbitrary launch args on an approval-required handoff must be rejected.
    bad_args_resp = await client.post(
        f"/v1/sessions/{source['id']}/handoff",
        json={
            "agent_id": safe_agent["id"],
            "terminal_launch_args": ["--dangerously-skip-permissions"],
        },
    )
    assert bad_args_resp.status_code == 400, bad_args_resp.text

    # Valid target preserves ROLE_APPROVAL_REQUIRED_LABEL_KEY.
    ok_resp = await client.post(
        f"/v1/sessions/{source['id']}/handoff",
        json={"agent_id": safe_agent["id"]},
    )
    assert ok_resp.status_code == 201, ok_resp.text
    assert ok_resp.json()["session"]["labels"].get(ROLE_APPROVAL_REQUIRED_LABEL_KEY) == "1"


async def test_handoff_external_rejects_host_id_and_workspace(
    client: httpx.AsyncClient,
) -> None:
    """Passing host_id or workspace with host_type='external' is rejected with 422."""
    agent = await create_test_agent(
        client,
        name="ext-agent",
        executor={"type": "omnigent", "config": {"harness": "claude-native"}},
    )
    source = await _create_session(client, agent["id"], title="Source")

    resp_host = await client.post(
        f"/v1/sessions/{source['id']}/handoff",
        json={
            "agent_id": agent["id"],
            "host_type": "external",
            "host_id": "host_123",
        },
    )
    assert resp_host.status_code == 422, resp_host.text

    resp_ws = await client.post(
        f"/v1/sessions/{source['id']}/handoff",
        json={
            "agent_id": agent["id"],
            "host_type": "external",
            "workspace": "/tmp/ws",
        },
    )
    assert resp_ws.status_code == 422, resp_ws.text
