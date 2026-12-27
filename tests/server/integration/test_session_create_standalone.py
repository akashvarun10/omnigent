"""Server integration tests for standalone orchestrated session creation."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastapi import FastAPI

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runner.tool_dispatch import execute_tool
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.managed_hosts import parse_sandbox_config
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import CREATED_BY_SESSION_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.integration.test_sessions_attribution import _bind_runner
from tests.server.integration.test_sessions_harness_override import _stub_late_runner_bind
from tests.server.integration.test_sessions_permissions import _create_session_as

pytestmark = pytest.mark.asyncio


@pytest.fixture
def nested_orchestration_env(monkeypatch):
    """Enable sibling_sessions (nested agents) and agent orchestration."""
    monkeypatch.setenv("OMNIGENT_FEATURES", "sibling_sessions")
    monkeypatch.setenv("OMNIGENT_AGENT_ORCHESTRATION", "1")


@pytest.fixture
def auth_app(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    nested_orchestration_env: None,
) -> FastAPI:
    """An auth-enabled app with projects, managed sandboxes, and nested agents."""
    from omnigent.server.auth import UnifiedAuthProvider

    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        project_store=SqlAlchemyProjectStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header"),
        host_store=HostStore(db_uri),
        sandbox_config=parse_sandbox_config(
            {
                "provider": "modal",
                "server_url": "https://managed-test.example.com",
                "modal": {"image": "docker.io/test/omnigent-host:latest"},
            }
        ),
    )


async def _project(auth_client, name: str) -> str:
    response = await auth_client.post("/v1/projects", json={"name": name, "config": {}})
    assert response.status_code == 200, response.text
    return response.json()["id"]


async def _file(auth_client, db_uri: str, session_id: str, project_id: str) -> None:
    response = await auth_client.patch(
        f"/v1/sessions/{session_id}", json={"project_id": project_id}
    )
    assert response.status_code == 200, response.text
    conv = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conv is not None
    assert conv.project_id == project_id


async def _spawn_managed(
    auth_client,
    auth_app,
    db_uri: str,
    monkeypatch,
    source: dict,
    *,
    tool_args: dict | None = None,
) -> dict:
    from omnigent.server.routes.sessions import routes_core

    auth_client.headers.update(_bind_runner(db_uri, source["id"]))
    _stub_late_runner_bind(monkeypatch)
    launched = asyncio.Event()

    async def launch(**_kwargs):
        launched.set()

    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    try:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps(
                    {
                        "agent_id": source["agent_id"],
                        "placement": "managed",
                        "message": "Go",
                        **(tool_args or {}),
                    }
                ),
                server_client=auth_client,
                conversation_id=source["id"],
            )
        )
        assert "error" not in result, result
        await asyncio.wait_for(launched.wait(), timeout=2)
    finally:
        await auth_app.state.startup_inputs.shutdown()
    return result


async def test_standalone_creates_top_level_project_session_without_family(
    auth_client,
    auth_app,
    db_uri: str,
    monkeypatch,
    nested_orchestration_env,
) -> None:
    auth_client.headers["X-Forwarded-Email"] = "alice"
    source = await _create_session_as(auth_client, "", "alice")
    # Give the orchestrator a title so omnigent.orchestrator_title is also stamped.
    renamed = await auth_client.patch(
        f"/v1/sessions/{source['id']}", json={"title": "Release Orchestrator"}
    )
    assert renamed.status_code == 200, renamed.text
    project_id = await _project(auth_client, "Kanban Project")
    await _file(auth_client, db_uri, source["id"], project_id)

    result = await _spawn_managed(
        auth_client,
        auth_app,
        db_uri,
        monkeypatch,
        source,
        tool_args={"standalone": True, "role": "coder", "title": "Implement login"},
    )

    assert result["family"] is None
    assert result["project_id"] == project_id
    assert result["standalone"] is True
    assert result["role"] == "coder"

    store = SqlAlchemyConversationStore(db_uri)
    worker = store.get_conversation(result["conversation_id"])
    assert worker is not None
    assert worker.parent_conversation_id is None
    assert worker.kind == "default"
    assert worker.family_id is None
    assert worker.project_id == project_id
    assert worker.labels[CREATED_BY_SESSION_LABEL_KEY] == source["id"]
    assert worker.labels["omnigent.orchestrated_by"] == source["id"]
    assert worker.labels["omnigent.role"] == "coder"
    assert worker.labels["omnigent.orchestrator_title"] == "Release Orchestrator"


async def test_default_non_standalone_preserves_nested_family_behavior(
    auth_client,
    auth_app,
    db_uri: str,
    monkeypatch,
    nested_orchestration_env,
) -> None:
    auth_client.headers["X-Forwarded-Email"] = "alice"
    source = await _create_session_as(auth_client, "", "alice")
    project_id = await _project(auth_client, "Kanban Project")
    await _file(auth_client, db_uri, source["id"], project_id)

    result = await _spawn_managed(
        auth_client,
        auth_app,
        db_uri,
        monkeypatch,
        source,
    )

    assert result["family"] is not None
    assert result["project_id"] == project_id

    store = SqlAlchemyConversationStore(db_uri)
    worker = store.get_conversation(result["conversation_id"])
    assert worker is not None
    assert worker.family_id == source["id"]
    assert worker.project_id == project_id
    assert "omnigent.orchestrated_by" not in worker.labels
    assert "omnigent.role" not in worker.labels


async def test_standalone_with_project_name_override_files_in_target_project(
    auth_client,
    auth_app,
    db_uri: str,
    monkeypatch,
    nested_orchestration_env,
) -> None:
    auth_client.headers["X-Forwarded-Email"] = "alice"
    source = await _create_session_as(auth_client, "", "alice")
    source_project = await _project(auth_client, "Source Project")
    target_project = await _project(auth_client, "Target Project")
    await _file(auth_client, db_uri, source["id"], source_project)

    result = await _spawn_managed(
        auth_client,
        auth_app,
        db_uri,
        monkeypatch,
        source,
        tool_args={"standalone": True, "role": "reviewer", "project_name": "Target Project"},
    )

    store = SqlAlchemyConversationStore(db_uri)
    worker = store.get_conversation(result["conversation_id"])
    assert worker is not None
    assert worker.family_id is None
    assert worker.project_id == target_project
    assert worker.labels["omnigent.orchestrated_by"] == source["id"]
    assert worker.labels["omnigent.role"] == "reviewer"


async def test_standalone_from_child_session_inherits_root_project_without_family(
    auth_client,
    auth_app,
    db_uri: str,
    monkeypatch,
    nested_orchestration_env,
) -> None:
    auth_client.headers["X-Forwarded-Email"] = "alice"
    root = await _create_session_as(auth_client, "", "alice")
    project_id = await _project(auth_client, "Root Project")
    await _file(auth_client, db_uri, root["id"], project_id)

    child_resp = await auth_client.post(
        "/v1/sessions",
        json={"agent_id": root["agent_id"], "parent_session_id": root["id"]},
    )
    assert child_resp.status_code == 201, child_resp.text
    child = child_resp.json()
    store = SqlAlchemyConversationStore(db_uri)
    assert store.get_conversation(child["id"]).project_id is None

    result = await _spawn_managed(
        auth_client,
        auth_app,
        db_uri,
        monkeypatch,
        child,
        tool_args={"standalone": True, "role": "coder"},
    )

    worker = store.get_conversation(result["conversation_id"])
    assert worker is not None
    assert worker.family_id is None
    assert worker.project_id == project_id
    assert worker.labels["omnigent.orchestrated_by"] == child["id"]
    assert worker.labels["omnigent.role"] == "coder"


async def test_server_rejects_standalone_with_parent_session_id(
    auth_client,
    nested_orchestration_env,
) -> None:
    auth_client.headers["X-Forwarded-Email"] = "alice"
    source = await _create_session_as(auth_client, "", "alice")
    resp = await auth_client.post(
        "/v1/sessions",
        json={
            "agent_id": source["agent_id"],
            "parent_session_id": source["id"],
            "standalone": True,
        },
    )
    assert resp.status_code == 422, resp.text


async def test_server_stamps_orchestrated_by_authoritatively_on_direct_http_standalone(
    auth_client,
    auth_app,
    db_uri: str,
    monkeypatch,
    nested_orchestration_env,
) -> None:
    from omnigent.server.routes.sessions import routes_core

    auth_client.headers["X-Forwarded-Email"] = "alice"
    source = await _create_session_as(auth_client, "", "alice")
    project_id = await _project(auth_client, "Direct HTTP Project")
    await _file(auth_client, db_uri, source["id"], project_id)
    auth_client.headers.update(_bind_runner(db_uri, source["id"]))
    _stub_late_runner_bind(monkeypatch)
    launched = asyncio.Event()

    async def launch(**_kwargs):
        launched.set()

    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    try:
        resp = await auth_client.post(
            "/v1/sessions/orchestrated",
            headers={ORCHESTRATION_SOURCE_HEADER: source["id"]},
            json={
                "agent_id": source["agent_id"],
                "host_type": "managed",
                "standalone": True,
                "labels": {"omnigent.orchestrated_by": "spoofed_id", "omnigent.role": "coder"},
            },
        )
        assert resp.status_code == 201, resp.text
        await asyncio.wait_for(launched.wait(), timeout=2)
    finally:
        await auth_app.state.startup_inputs.shutdown()

    body = resp.json()
    assert body["family"] is None
    assert body["project_id"] == project_id
    assert body["labels"]["omnigent.orchestrated_by"] == source["id"]
    assert body["labels"]["omnigent.role"] == "coder"
