"""Agent swarm orchestration: graph validation, lifecycle and acceptance flow."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.entities.swarm import (
    InvalidSwarmGraphError,
    SwarmNodeRun,
    SwarmNodeSpec,
    SwarmRun,
    validate_swarm_graph,
)
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.agent_swarms import BotSwarmExecutor
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.swarm_orchestration import (
    SwarmDelegationResult,
    SwarmDispatch,
    SwarmOrchestrationService,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.swarm_store import SwarmStore
from tests.server.conftest import ControllableMockClient, _app_client

ALICE = "alice@example.com"
BOB = "bob@example.com"
_ALICE = {"X-Forwarded-Email": ALICE}
_BOB = {"X-Forwarded-Email": BOB}


def _session_token(session_id: str) -> str:
    return f"tok_{session_id}"


class FakeExecutor:
    """Deterministic executor creating bound child sessions plus cancellations."""

    def __init__(
        self,
        conversation_store: SqlAlchemyConversationStore,
        permission_store: SqlAlchemyPermissionStore,
        owner: str = ALICE,
    ) -> None:
        self.conversation_store = conversation_store
        self.permission_store = permission_store
        self.owner = owner
        self.dispatches: list[SwarmDispatch] = []
        self.cancelled: list[str] = []
        self.counter = 0

    async def delegate(self, dispatch: SwarmDispatch) -> SwarmDelegationResult:
        self.dispatches.append(dispatch)
        self.counter += 1
        session = self.conversation_store.create_conversation(title=f"swarm child {self.counter}")
        self.permission_store.grant(self.owner, session.id, LEVEL_OWNER)
        self.conversation_store.replace_runner_id(
            session.id, token_bound_runner_id(_session_token(session.id))
        )
        return SwarmDelegationResult(
            session_id=session.id,
            workspace=f"/tmp/swarm-worktree-{self.counter}",
            isolated_workspace=dispatch.node.spec.writes_workspace,
            exchange_id=f"bex_{self.counter}",
        )

    async def cancel(self, dispatch: SwarmDispatch) -> None:
        self.cancelled.append(dispatch.node.id)


def _make_spec(**overrides: Any) -> SwarmNodeSpec:
    data: dict[str, Any] = {"id": "node", "role": "worker", "task": "Do the task"}
    data.update(overrides)
    return SwarmNodeSpec(**data)


def test_graph_validation_rejects_cycles_unknown_dependencies_and_depth() -> None:
    with pytest.raises(InvalidSwarmGraphError, match="cycle"):
        validate_swarm_graph(
            [
                _make_spec(id="a", depends_on=["b"]),
                _make_spec(id="b", depends_on=["a"]),
            ],
            max_delegation_depth=4,
            max_parallelism=2,
        )
    with pytest.raises(InvalidSwarmGraphError, match="unknown node"):
        validate_swarm_graph(
            [_make_spec(id="a", depends_on=["missing"])],
            max_delegation_depth=4,
            max_parallelism=2,
        )
    with pytest.raises(InvalidSwarmGraphError, match="delegation depth"):
        validate_swarm_graph(
            [
                _make_spec(id="a"),
                _make_spec(id="b", depends_on=["a"]),
                _make_spec(id="c", depends_on=["b"]),
            ],
            max_delegation_depth=1,
            max_parallelism=2,
        )
    with pytest.raises(InvalidSwarmGraphError, match="max_parallelism"):
        validate_swarm_graph([_make_spec(id="a")], max_delegation_depth=4, max_parallelism=0)
    with pytest.raises(InvalidSwarmGraphError, match="duplicate node id"):
        validate_swarm_graph(
            [_make_spec(id="a"), _make_spec(id="a")],
            max_delegation_depth=4,
            max_parallelism=2,
        )


def test_graph_validation_orders_planner_workers_reviewer() -> None:
    graph = validate_swarm_graph(
        [
            _make_spec(
                id="worker-a",
                role="worker",
                depends_on=["planner"],
                writes_workspace=True,
                expected_artifacts=["out/report.md"],
                acceptance_checks=["report explains the change"],
            ),
            _make_spec(id="planner", role="planner"),
            _make_spec(id="worker-b", role="worker", depends_on=["planner"]),
            _make_spec(
                id="reviewer",
                role="reviewer",
                depends_on=["worker-a", "worker-b"],
                acceptance_checks=["both workers verified"],
            ),
        ],
        max_delegation_depth=4,
        max_parallelism=2,
    )
    assert graph.order == ["planner", "worker-a", "worker-b", "reviewer"]
    assert graph.depths == {"planner": 0, "worker-a": 1, "worker-b": 1, "reviewer": 2}
    assert graph.max_width == 2


@pytest.fixture()
def swarm_app(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> tuple[FastAPI, FakeExecutor, dict[str, Any]]:
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    conversation_store = SqlAlchemyConversationStore(db_uri)
    agent_store = SqlAlchemyAgentStore(db_uri)
    permission_store = SqlAlchemyPermissionStore(db_uri)
    permission_store.ensure_user(ALICE, is_admin=False)
    permission_store.ensure_user(BOB, is_admin=False)
    app = create_app(
        agent_store=agent_store,
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conversation_store,
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        permission_store=permission_store,
        project_store=SqlAlchemyProjectStore(db_uri),
        host_store=HostStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
    )
    executor = FakeExecutor(conversation_store, permission_store)
    app.state.swarm_executor = executor
    return app, executor, {"conversation_store": conversation_store, "db_uri": db_uri}


@pytest_asyncio.fixture()
async def swarm_client(
    swarm_app: tuple[FastAPI, FakeExecutor, dict[str, Any]],
    mock_llm: ControllableMockClient,
    tmp_path: Path,
) -> AsyncIterator[httpx.AsyncClient]:
    app, _, _ = swarm_app
    async with _app_client(app, mock_llm, tmp_path) as client:
        yield client
    if app.state.swarm_service is not None:
        await app.state.swarm_service.shutdown()


def _graph(
    *,
    worker_a_timeout: int = 300,
    max_parallelism: int = 2,
) -> dict[str, Any]:
    return {
        "name": "feature swarm",
        "goal": "Implement and review the change",
        "max_parallelism": max_parallelism,
        "max_spend_usd": 2.0,
        "nodes": [
            {
                "id": "planner",
                "role": "planner",
                "name": "Planner",
                "task": "Plan the work",
                "expected_artifacts": ["plan.md"],
                "acceptance_checks": ["plan covers both workers"],
            },
            {
                "id": "worker-a",
                "role": "worker",
                "name": "Worker A",
                "task": "Write the implementation",
                "depends_on": ["planner"],
                "inputs": ["plan.md"],
                "writes_workspace": True,
                "expected_artifacts": ["shared.txt"],
                "acceptance_checks": ["implementation is complete"],
                "timeout_seconds": worker_a_timeout,
                "max_retries": 0,
            },
            {
                "id": "worker-b",
                "role": "worker",
                "name": "Worker B",
                "task": "Write the tests",
                "depends_on": ["planner"],
                "inputs": ["plan.md"],
                "writes_workspace": True,
                "expected_artifacts": ["shared.txt"],
                "acceptance_checks": ["tests cover the change"],
                "timeout_seconds": 900,
                "max_retries": 0,
            },
            {
                "id": "reviewer",
                "role": "reviewer",
                "name": "Reviewer",
                "task": "Review exact artifacts and criteria",
                "depends_on": ["worker-a", "worker-b"],
                "expected_artifacts": ["review.md"],
                "acceptance_checks": ["review explains acceptance checks"],
            },
        ],
    }


async def _callback(
    client: httpx.AsyncClient,
    run_id: str,
    node_id: str,
    payload: dict[str, Any],
    *,
    source_session_id: str | None = None,
    runner_token: str | None = None,
) -> httpx.Response:
    headers = dict(_ALICE)
    if source_session_id is not None:
        headers[ORCHESTRATION_SOURCE_HEADER] = source_session_id
        headers[RUNNER_TUNNEL_TOKEN_HEADER] = runner_token or _session_token(source_session_id)
    return await client.post(
        f"/v1/swarm-runs/{run_id}/nodes/{node_id}/callback",
        json=payload,
        headers=headers,
    )


@pytest.mark.asyncio
async def test_swarm_acceptance_planner_workers_reviewer_with_timeout_duplicate_conflict(
    swarm_app: tuple[FastAPI, FakeExecutor, dict[str, Any]],
    swarm_client: httpx.AsyncClient,
) -> None:
    app, executor, _ = swarm_app
    clock = [1_000]
    app.state.swarm_service._now = lambda: clock[0]

    created = await swarm_client.post("/v1/swarm-runs", json=_graph(), headers=_ALICE)
    assert created.status_code == 201, created.text
    initial = created.json()
    run_id = initial["id"]
    assert initial["status"] == "running"
    assert initial["nodes"]["planner"]["status"] == "running"
    assert initial["nodes"]["worker-a"]["status"] == "pending"
    assert len(executor.dispatches) == 1
    planner_session = initial["nodes"]["planner"]["session_id"]

    # Planner completes; both independent workers start in parallel.
    planner = await _callback(
        swarm_client,
        run_id,
        "planner",
        {
            "callback_id": "plan-1",
            "status": "completed",
            "output": "Plan is ready",
            "artifacts": [{"path": "plan.md", "content": "1. implementation\n2. tests"}],
            "spend_usd": 0.05,
            "checks": [{"check": "plan covers both workers", "passed": True}],
        },
        source_session_id=planner_session,
    )
    assert planner.status_code == 200, planner.text
    state = planner.json()["run"]
    assert state["nodes"]["worker-a"]["status"] == "running"
    assert state["nodes"]["worker-b"]["status"] == "running"
    assert len(executor.dispatches) == 3
    worker_b_session = state["nodes"]["worker-b"]["session_id"]

    # Force worker-a to time out while worker-b succeeds.
    clock[0] += 301
    ticked = await swarm_client.post(f"/v1/swarm-runs/{run_id}/tick", headers=_ALICE)
    assert ticked.status_code == 200, ticked.text
    state = ticked.json()
    assert state["nodes"]["worker-a"]["status"] == "timed_out"
    assert state["nodes"]["worker-b"]["status"] == "running"

    worker_b_payload = {
        "callback_id": "worker-b-result",
        "status": "completed",
        "output": "Worker B finished tests",
        "artifacts": [{"path": "shared.txt", "content": "from worker b"}],
        "spend_usd": 0.2,
        "checks": [{"check": "tests cover the change", "passed": True}],
    }
    done_b = await _callback(
        swarm_client,
        run_id,
        "worker-b",
        worker_b_payload,
        source_session_id=worker_b_session,
    )
    assert done_b.status_code == 200, done_b.text
    state = done_b.json()["run"]
    # Successful work is retained even though worker-a timed out.
    assert state["nodes"]["worker-b"]["status"] == "completed"
    assert state["nodes"]["worker-b"]["output"] == "Worker B finished tests"
    assert state["nodes"]["worker-b"]["artifacts"][0]["path"] == "shared.txt"
    assert state["nodes"]["reviewer"]["status"] != "completed"
    assert state["report"]["spend"]["total_usd"] == pytest.approx(0.25)

    # A duplicate callback must not double-spend or duplicate artifacts.
    duplicate = await _callback(
        swarm_client,
        run_id,
        "worker-b",
        worker_b_payload,
        source_session_id=worker_b_session,
    )
    assert duplicate.status_code == 200, duplicate.text
    assert duplicate.json()["duplicate"] is True
    duplicate_state = duplicate.json()["run"]
    assert duplicate_state["report"]["spend"]["total_usd"] == pytest.approx(0.25)
    assert len(duplicate_state["nodes"]["worker-b"]["artifacts"]) == 1

    # Retry the single failed branch; successful worker-b is retained.
    retried = await swarm_client.post(
        f"/v1/swarm-runs/{run_id}/nodes/worker-a/retry", json={}, headers=_ALICE
    )
    assert retried.status_code == 200, retried.text
    state = retried.json()
    assert state["nodes"]["worker-a"]["status"] == "running"
    assert state["nodes"]["worker-b"]["status"] == "completed"
    assert state["nodes"]["worker-b"]["output"] == "Worker B finished tests"
    worker_a_retry_session = state["nodes"]["worker-a"]["session_id"]

    # Worker-a's differing content for the same path is a file conflict.
    done_a = await _callback(
        swarm_client,
        run_id,
        "worker-a",
        {
            "callback_id": "worker-a-result",
            "status": "completed",
            "output": "Worker A finished implementation",
            "artifacts": [{"path": "shared.txt", "content": "from worker a"}],
            "spend_usd": 0.15,
            "checks": [{"check": "implementation is complete", "passed": True}],
        },
        source_session_id=worker_a_retry_session,
    )
    assert done_a.status_code == 200, done_a.text
    state = done_a.json()["run"]
    assert state["status"] == "needs_resolution"
    assert len(state["conflicts"]) == 1
    conflict = state["conflicts"][0]
    assert conflict["path"] == "shared.txt"
    assert set(conflict["node_ids"]) == {"worker-a", "worker-b"}
    reviewer_session = state["nodes"]["reviewer"]["session_id"]

    # Reviewer receives the exact artifacts and acceptance criteria.
    reviewer_dispatches = [d for d in executor.dispatches if d.node.id == "reviewer"]
    assert len(reviewer_dispatches) == 1
    review_context = reviewer_dispatches[0].review_context
    assert review_context is not None
    artifact_paths = {item["path"] for item in review_context["artifacts"]}
    assert {"plan.md", "shared.txt"} <= artifact_paths
    criteria = {item["check"] for item in review_context["acceptance_checks"]}
    assert "implementation is complete" in criteria
    assert "review explains acceptance checks" in criteria

    reviewed = await _callback(
        swarm_client,
        run_id,
        "reviewer",
        {
            "callback_id": "review-1",
            "status": "completed",
            "output": "Reviewed both worker artifacts; conflict must be resolved",
            "accepted": True,
            "uncertain": False,
            "spend_usd": 0.05,
            "checks": [{"check": "review explains acceptance checks", "passed": True}],
        },
        source_session_id=reviewer_session,
    )
    assert reviewed.status_code == 200, reviewed.text
    state = reviewed.json()["run"]
    assert state["status"] == "needs_resolution"

    # Resolve the conflict before consolidation; an agent cannot resolve it.
    conflict_body = {
        "resolution": "choose",
        "artifact_id": state["nodes"]["worker-a"]["artifacts"][0]["id"],
        "note": "implementation wins",
    }
    agent_conflict = await swarm_client.post(
        f"/v1/swarm-runs/{run_id}/conflicts/{conflict['id']}/resolve",
        json=conflict_body,
        headers={**_ALICE, ORCHESTRATION_SOURCE_HEADER: reviewer_session},
    )
    assert agent_conflict.status_code == 403
    resolved = await swarm_client.post(
        f"/v1/swarm-runs/{run_id}/conflicts/{conflict['id']}/resolve",
        json=conflict_body,
        headers=_ALICE,
    )
    assert resolved.status_code == 200, resolved.text
    final = resolved.json()
    assert final["status"] == "completed"
    assert final["conflicts"][0]["status"] == "resolved"
    report = final["report"]
    assert report["completed_nodes"] == 4
    assert report["incomplete_work"] == []
    assert report["spend"]["total_usd"] == pytest.approx(0.45)
    assert {output["node_id"] for output in report["outputs"]} == {
        "planner",
        "worker-a",
        "worker-b",
        "reviewer",
    }
    assert any(item["path"] == "shared.txt" for item in report["artifacts"])


@pytest.mark.asyncio
async def test_callback_requires_bound_child_session_source(
    swarm_app: tuple[FastAPI, FakeExecutor, dict[str, Any]],
    swarm_client: httpx.AsyncClient,
) -> None:
    app, _, _ = swarm_app
    app.state.swarm_service._now = lambda: 1_500
    created = await swarm_client.post(
        "/v1/swarm-runs",
        json={
            "goal": "Bind callbacks",
            "max_parallelism": 2,
            "nodes": [
                {"id": "worker-a", "role": "worker", "task": "Work A"},
                {"id": "worker-b", "role": "worker", "task": "Work B"},
            ],
        },
        headers=_ALICE,
    )
    assert created.status_code == 201, created.text
    state = created.json()
    run_id = state["id"]
    source_a = state["nodes"]["worker-a"]["session_id"]
    source_b = state["nodes"]["worker-b"]["session_id"]
    assert source_a and source_b and source_a != source_b
    payload = {
        "callback_id": "a-done",
        "status": "completed",
        "output": "A finished",
        "spend_usd": 0.1,
    }
    missing_source = await _callback(swarm_client, run_id, "worker-a", payload)
    assert missing_source.status_code == 403
    sibling_source = await _callback(
        swarm_client,
        run_id,
        "worker-a",
        payload,
        source_session_id=source_b,
    )
    assert sibling_source.status_code == 403
    # Worker B cannot borrow Worker A's source id with its own runner token.
    borrowed_source = await _callback(
        swarm_client,
        run_id,
        "worker-a",
        payload,
        source_session_id=source_a,
        runner_token=_session_token(source_b),
    )
    assert borrowed_source.status_code == 403
    unchanged = await swarm_client.get(f"/v1/swarm-runs/{run_id}", headers=_ALICE)
    assert unchanged.status_code == 200
    unchanged_state = unchanged.json()
    assert unchanged_state["nodes"]["worker-a"]["status"] == "running"
    assert unchanged_state["nodes"]["worker-a"]["spend_usd"] == 0

    accepted = await _callback(
        swarm_client,
        run_id,
        "worker-a",
        payload,
        source_session_id=source_a,
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["run"]["nodes"]["worker-a"]["status"] == "completed"


@pytest.mark.asyncio
async def test_cancellation_prevents_new_children_and_retains_completed_work(
    swarm_app: tuple[FastAPI, FakeExecutor, dict[str, Any]],
    swarm_client: httpx.AsyncClient,
) -> None:
    app, executor, _ = swarm_app
    app.state.swarm_service._now = lambda: 2_000
    body = {
        "name": "cancel swarm",
        "goal": "Cancel before fan-out",
        "nodes": [
            {"id": "planner", "role": "planner", "task": "Plan"},
            {
                "id": "worker",
                "role": "worker",
                "task": "Work",
                "depends_on": ["planner"],
            },
        ],
    }
    created = await swarm_client.post("/v1/swarm-runs", json=body, headers=_ALICE)
    assert created.status_code == 201, created.text
    run_id = created.json()["id"]
    assert len(executor.dispatches) == 1
    planner_session = created.json()["nodes"]["planner"]["session_id"]

    cancelled = await swarm_client.post(
        f"/v1/swarm-runs/{run_id}/cancel",
        json={"reason": "stop now"},
        headers=_ALICE,
    )
    assert cancelled.status_code == 200, cancelled.text
    state = cancelled.json()
    assert state["status"] == "cancelled"
    assert state["nodes"]["planner"]["status"] == "cancelled"
    assert state["nodes"]["worker"]["status"] == "cancelled"
    assert state["report"]["incomplete_work"]

    # Even a late planner callback or tick cannot spawn the worker child.
    await _callback(
        swarm_client,
        run_id,
        "planner",
        {"callback_id": "late-plan", "status": "completed", "output": "late"},
        source_session_id=planner_session,
    )
    ticked = await swarm_client.post(f"/v1/swarm-runs/{run_id}/tick", headers=_ALICE)
    assert ticked.status_code == 200
    assert len(executor.dispatches) == 1
    assert executor.cancelled
    assert planner_session is not None


@pytest.mark.asyncio
async def test_sensitive_node_waits_for_explicit_approval_and_permission_scope(
    swarm_app: tuple[FastAPI, FakeExecutor, dict[str, Any]],
    swarm_client: httpx.AsyncClient,
) -> None:
    app, executor, _ = swarm_app
    app.state.swarm_service._now = lambda: 3_000
    body = {
        "goal": "Deploy carefully",
        "allowed_permissions": ["read", "artifacts"],
        "nodes": [
            {
                "id": "deployer",
                "role": "worker",
                "task": "Deploy",
                "permissions": ["deploy"],
                "requires_approval": True,
            }
        ],
    }
    created = await swarm_client.post("/v1/swarm-runs", json=body, headers=_ALICE)
    assert created.status_code == 201, created.text
    # deploy is outside allowed_permissions, so it is blocked without spawning.
    state = created.json()
    assert state["nodes"]["deployer"]["status"] == "blocked"
    assert executor.dispatches == []

    body["allowed_permissions"] = ["read", "artifacts", "deploy"]
    created = await swarm_client.post("/v1/swarm-runs", json=body, headers=_ALICE)
    assert created.status_code == 201, created.text
    state = created.json()
    assert state["status"] == "waiting_for_approval"
    assert state["nodes"]["deployer"]["status"] == "waiting_for_approval"
    assert executor.dispatches == []

    agent_approval = await swarm_client.post(
        f"/v1/swarm-runs/{state['id']}/nodes/deployer/approve",
        json={"note": "agent trying to approve"},
        headers={**_ALICE, ORCHESTRATION_SOURCE_HEADER: "conv_child_agent"},
    )
    assert agent_approval.status_code == 403
    assert executor.dispatches == []

    approved = await swarm_client.post(
        f"/v1/swarm-runs/{state['id']}/nodes/deployer/approve",
        json={"note": "approved by reviewer"},
        headers=_ALICE,
    )
    assert approved.status_code == 200, approved.text
    approved_state = approved.json()
    assert approved_state["nodes"]["deployer"]["status"] == "running"
    assert approved_state["nodes"]["deployer"]["approved"] is True
    assert len(executor.dispatches) == 1


@pytest.mark.asyncio
async def test_uncertain_review_requires_resolution_and_restart_recovery(
    swarm_app: tuple[FastAPI, FakeExecutor, dict[str, Any]],
    swarm_client: httpx.AsyncClient,
) -> None:
    app, executor, stores = swarm_app
    clock = [4_000]
    app.state.swarm_service._now = lambda: clock[0]
    body = {
        "goal": "Review with uncertainty",
        "nodes": [
            {"id": "worker", "role": "worker", "task": "Work", "max_retries": 1},
            {
                "id": "reviewer",
                "role": "reviewer",
                "task": "Review",
                "depends_on": ["worker"],
                "acceptance_checks": ["change is verified"],
            },
        ],
    }
    created = await swarm_client.post("/v1/swarm-runs", json=body, headers=_ALICE)
    assert created.status_code == 201, created.text
    created_state = created.json()
    run_id = created_state["id"]
    worker_session = created_state["nodes"]["worker"]["session_id"]
    worker_done = await _callback(
        swarm_client,
        run_id,
        "worker",
        {
            "callback_id": "w-1",
            "status": "completed",
            "output": "implemented",
            "artifacts": [{"path": "change.txt", "content": "diff"}],
        },
        source_session_id=worker_session,
    )
    assert worker_done.status_code == 200, worker_done.text
    reviewer_session = worker_done.json()["run"]["nodes"]["reviewer"]["session_id"]
    reviewed = await _callback(
        swarm_client,
        run_id,
        "reviewer",
        {
            "callback_id": "r-1",
            "status": "completed",
            "output": "not sure about one criterion",
            "uncertain": True,
            "accepted": False,
            "checks": [{"check": "change is verified", "passed": False, "uncertain": True}],
        },
        source_session_id=reviewer_session,
    )
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["run"]["status"] == "needs_resolution"

    agent_resolve = await swarm_client.post(
        f"/v1/swarm-runs/{run_id}/nodes/reviewer/resolve",
        json={"accepted": True, "note": "agent trying to resolve"},
        headers={**_ALICE, ORCHESTRATION_SOURCE_HEADER: reviewer_session},
    )
    assert agent_resolve.status_code == 403

    resolved = await swarm_client.post(
        f"/v1/swarm-runs/{run_id}/nodes/reviewer/resolve",
        json={"accepted": True, "note": "human accepted the evidence"},
        headers=_ALICE,
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["status"] == "completed"

    # Restart recovery: a new service instance requeues an interrupted running node.
    recovery_body = {
        "goal": "Recover after restart",
        "nodes": [
            {"id": "worker", "role": "worker", "task": "Work", "max_retries": 1},
            {"id": "reviewer", "role": "reviewer", "task": "Review", "depends_on": ["worker"]},
        ],
    }
    created = await swarm_client.post("/v1/swarm-runs", json=recovery_body, headers=_ALICE)
    assert created.status_code == 201, created.text
    recover_run_id = created.json()["id"]
    old_service = app.state.swarm_service
    old_service._now = lambda: clock[0]
    new_service = SwarmOrchestrationService(
        SwarmStore(stores["db_uri"]),
        instance_id="restarted-instance",
        now=lambda: clock[0],
        artifact_store=app.state.swarm_service._artifact_store,
    )
    recovered = await new_service.recover_run(ALICE, recover_run_id, executor)
    assert recovered is not None
    assert recovered.nodes["worker"].attempt == 2
    assert recovered.nodes["worker"].status == "running"
    assert len(executor.dispatches) == 4
    await new_service.shutdown()


@pytest.mark.asyncio
async def test_run_is_owner_scoped_and_bob_cannot_read_or_cancel(
    swarm_client: httpx.AsyncClient,
) -> None:
    created = await swarm_client.post(
        "/v1/swarm-runs",
        json={
            "goal": "Private run",
            "nodes": [{"id": "planner", "role": "planner", "task": "Plan"}],
        },
        headers=_ALICE,
    )
    assert created.status_code == 201, created.text
    run_id = created.json()["id"]
    hidden = await swarm_client.get(f"/v1/swarm-runs/{run_id}", headers=_BOB)
    assert hidden.status_code == 404
    cancel = await swarm_client.post(f"/v1/swarm-runs/{run_id}/cancel", json={}, headers=_BOB)
    assert cancel.status_code == 404
    listed = await swarm_client.get("/v1/swarm-runs", headers=_BOB)
    assert listed.status_code == 200
    assert listed.json()["runs"] == []


@pytest.mark.asyncio
async def test_spend_cap_blocks_new_children_and_keeps_incomplete_work(
    swarm_app: tuple[FastAPI, FakeExecutor, dict[str, Any]],
    swarm_client: httpx.AsyncClient,
) -> None:
    app, executor, _ = swarm_app
    app.state.swarm_service._now = lambda: 5_000
    created = await swarm_client.post(
        "/v1/swarm-runs",
        json={
            "goal": "Cap spend",
            "max_spend_usd": 0.1,
            "nodes": [
                {"id": "planner", "role": "planner", "task": "Plan"},
                {
                    "id": "worker",
                    "role": "worker",
                    "task": "Work",
                    "depends_on": ["planner"],
                },
            ],
        },
        headers=_ALICE,
    )
    assert created.status_code == 201, created.text
    created_state = created.json()
    run_id = created_state["id"]
    planner_session = created_state["nodes"]["planner"]["session_id"]
    completed = await _callback(
        swarm_client,
        run_id,
        "planner",
        {
            "callback_id": "over-budget",
            "status": "completed",
            "output": "done",
            "spend_usd": 0.2,
        },
        source_session_id=planner_session,
    )
    assert completed.status_code == 200, completed.text
    state = completed.json()["run"]
    assert state["nodes"]["worker"]["status"] == "blocked"
    assert len(executor.dispatches) == 1
    report = state["report"]
    assert report["spend"]["cap_exceeded"] is True
    assert report["spend"]["total_usd"] == pytest.approx(0.2)
    assert any(item["node_id"] == "worker" for item in report["incomplete_work"])
    assert state["status"] in ("needs_resolution", "partially_completed", "failed")


@pytest.mark.asyncio
async def test_cancel_propagates_to_child_swarm_runs(
    swarm_app: tuple[FastAPI, FakeExecutor, dict[str, Any]],
    swarm_client: httpx.AsyncClient,
) -> None:
    app, executor, _ = swarm_app
    app.state.swarm_service._now = lambda: 6_000
    parent = await swarm_client.post(
        "/v1/swarm-runs",
        json={
            "goal": "Parent",
            "nodes": [{"id": "planner", "role": "planner", "task": "Plan"}],
        },
        headers=_ALICE,
    )
    assert parent.status_code == 201, parent.text
    parent_id = parent.json()["id"]
    child = await swarm_client.post(
        "/v1/swarm-runs",
        json={
            "goal": "Child",
            "parent_run_id": parent_id,
            "delegation_depth": 1,
            "nodes": [{"id": "worker", "role": "worker", "task": "Work"}],
        },
        headers=_ALICE,
    )
    assert child.status_code == 201, child.text
    child_id = child.json()["id"]
    assert len(executor.dispatches) == 2

    cancelled = await swarm_client.post(
        f"/v1/swarm-runs/{parent_id}/cancel", json={}, headers=_ALICE
    )
    assert cancelled.status_code == 200, cancelled.text
    child_state = await swarm_client.get(f"/v1/swarm-runs/{child_id}", headers=_ALICE)
    assert child_state.status_code == 200
    assert child_state.json()["status"] == "cancelled"
    assert child_state.json()["nodes"]["worker"]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_workflow_ownership_checked_when_starting_swarm_run(
    swarm_client: httpx.AsyncClient,
) -> None:
    saved = await swarm_client.post(
        "/v1/workflows",
        json={"name": "Swarm workflow", "description": "Run a swarm.", "steps": []},
        headers=_ALICE,
    )
    assert saved.status_code == 200, saved.text
    workflow_id = saved.json()["id"]
    body = {
        "goal": "Use workflow",
        "workflow_id": workflow_id,
        "nodes": [{"id": "planner", "role": "planner", "task": "Plan"}],
    }
    allowed = await swarm_client.post("/v1/swarm-runs", json=body, headers=_ALICE)
    assert allowed.status_code == 201, allowed.text
    assert allowed.json()["workflow_id"] == workflow_id
    denied = await swarm_client.post("/v1/swarm-runs", json=body, headers=_BOB)
    assert denied.status_code == 404


@pytest.mark.asyncio
async def test_default_executor_isolates_write_workspaces_and_fails_closed() -> None:
    captured_bodies: list[Any] = []

    async def session_create(
        request: Any,
        user_id: str | None,
        body: Any,
        *,
        extra_labels: dict[str, str],
        bot_policies: tuple[Any, ...],
        allow_agent_caller: bool,
    ) -> Any:
        captured_bodies.append((body, extra_labels))
        return SimpleNamespace(id="conv_isolated", workspace="/tmp/repo-worktree")

    async def session_dispatch(ctx: Any, session_id: str, event: Any) -> dict[str, Any]:
        return {"queued": True}

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                session_create=session_create, session_event_dispatch=session_dispatch
            )
        ),
        headers={},
    )
    bot = SimpleNamespace(
        id="bot_worker",
        slug="worker",
        name="Worker",
        default_agent_id="agent_1",
        default_host_id="host_ext",
        default_host_type="external",
        default_workspace="/repo",
        default_model=None,
        default_reasoning_effort=None,
        default_sandbox_provider=None,
        default_host_type_="external",
        mcp_registry_services=[],
        linked_project_ids=[],
        session_policies=[],
        max_hop_depth=2,
        home_session_id=None,
    )
    bot_store = SimpleNamespace(
        get_bot=lambda uid, bid: bot,
        list_bots=lambda uid: [bot],
        record_exchange=lambda uid, exchange: exchange,
    )
    agent_store = SimpleNamespace(list=lambda limit: SimpleNamespace(data=[]))
    executor = BotSwarmExecutor(
        request=request,
        user_id=ALICE,
        conversation_store=SimpleNamespace(get_conversation=lambda sid: None),
        bot_store=bot_store,
        agent_store=agent_store,
    )
    spec = _make_spec(
        id="worker",
        writes_workspace=True,
        expected_artifacts=["out.txt"],
        acceptance_checks=["out exists"],
    )
    run = SwarmRun(
        id="swm_" + "a" * 32,
        user_id=ALICE,
        goal="Isolated write",
        created_at=1,
        updated_at=1,
        node_order=["worker"],
        depths={"worker": 0},
        nodes={"worker": SwarmNodeRun(spec=spec, status="running")},
    )
    dispatch = SwarmDispatch(
        run=run,
        node=run.nodes["worker"],
        prompt="do work",
        context={},
    )
    result = await executor.delegate(dispatch)
    assert result.ok
    assert result.isolated_workspace is True
    assert captured_bodies
    body, labels = captured_bodies[0]
    assert body.git is not None
    assert labels["omnigent.swarm.node_id"] == "worker"

    run.project_id = "a" * 32
    dispatch.node.spec.host_id = "b" * 32
    dispatch.node.spec.workspace = "/selected"
    assert (await executor.delegate(dispatch)).ok
    selected = captured_bodies[-1][0]
    assert selected.project_id == run.project_id
    assert selected.workspace == "/selected"
    assert selected.host_id == "b" * 32
    assert selected.git is not None
    run.project_id = None
    dispatch.node.spec.host_id = None
    dispatch.node.spec.workspace = None

    # Without a host/workspace a write task fails closed instead of sharing a checkout.
    bot.default_host_id = None
    bot.default_workspace = None
    failed = await executor.delegate(dispatch)
    assert not failed.ok
    assert "isolated Git workspace" in (failed.error or "")

    # An unrelated bot is never used as a fallback when the role does not match.
    unrelated = SimpleNamespace(slug="jarvis", name="Jarvis")
    bot_store.list_bots = lambda uid: [unrelated]
    before = len(captured_bodies)
    assert executor._resolve_bot(run.nodes["worker"]) is None
    no_match = await executor.delegate(dispatch)
    assert not no_match.ok
    assert "not found" in (no_match.error or "")
    assert len(captured_bodies) == before

    # Substring role matches are rejected too; only exact id/slug/name match.
    substring = SimpleNamespace(slug="worker-specialist", name="Worker Specialist")
    bot_store.list_bots = lambda uid: [substring]
    assert executor._resolve_bot(run.nodes["worker"]) is None


async def test_swarm_project_scope_and_target(
    swarm_client: httpx.AsyncClient, swarm_app: tuple[FastAPI, FakeExecutor, dict[str, Any]]
) -> None:
    project = SqlAlchemyProjectStore(swarm_app[2]["db_uri"]).create(
        "c" * 32, "Demo", ALICE, config={"host_id": "d" * 32, "workspace": "/repo"}
    )
    body = {**_graph(), "project_id": project.id}
    other = await swarm_client.post("/v1/swarm-runs", json=body, headers=_BOB)
    assert other.status_code == 404
    created = await swarm_client.post("/v1/swarm-runs", json=body, headers=_ALICE)
    assert created.status_code == 201, created.text
    saved = await swarm_client.get("/v1/swarm-runs/" + created.json()["id"], headers=_ALICE)
    assert saved.json()["project_id"] == project.id
    for node in saved.json()["nodes"].values():
        assert node["spec"]["workspace"] == "/repo"
        assert node["spec"]["host_id"] == "d" * 32
    body["nodes"][1]["workspace"] = "/other"
    assert (
        await swarm_client.post("/v1/swarm-runs", json=body, headers=_ALICE)
    ).status_code == 400
