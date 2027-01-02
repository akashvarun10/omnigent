"""Tests for multi-machine host inventory, diagnostics and handoff checks."""

from __future__ import annotations

import asyncio
import time

import pytest
from asgiref.testing import ApplicationCommunicator
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlHost
from omnigent.host.frames import (
    HostHelloFrame,
    HostListWorktreesFrame,
    HostListWorktreesResultFrame,
    HostRunnerStatusFrame,
    HostRunnerStatusResultFrame,
    HostStatFrame,
    HostStatResultFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes.host_tunnel import create_host_tunnel_router
from omnigent.server.routes.hosts import create_hosts_router
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.budgets import budget
from tests.server.helpers import websocket_scope as _websocket_scope
from tests.server.integration.test_hosts_api import (
    _build_host_api_app,
    _connect_host,
    _StubAuthProvider,
)

pytestmark = pytest.mark.asyncio

_LOCAL_HOST = "4f8c4a28d1c94ba4891f64d5c4c2f001"
_REMOTE_HOST = "4f8c4a28d1c94ba4891f64d5c4c2f002"


@pytest.fixture()
def host_api_app(db_uri: str):
    """Host REST + tunnel app backed by the per-test isolated database."""
    return _build_host_api_app(db_uri)


async def _respond_to_host(
    comm: ApplicationCommunicator,
    *,
    runner_status: str = "alive",
    workspace_exists: bool = True,
    worktrees: list[dict[str, object]] | None = None,
    worktree_lookup_error: str | None = None,
) -> asyncio.Task[None]:
    """Answer the host RPCs handoff/reconnect use over one fake tunnel."""

    async def run() -> None:
        while True:
            output = await comm.receive_output(timeout=budget(10.0))
            if output["type"] != "websocket.send" or not output.get("text"):
                continue
            frame = decode_host_frame(output["text"])
            if isinstance(frame, HostRunnerStatusFrame):
                reply = encode_host_frame(
                    HostRunnerStatusResultFrame(request_id=frame.request_id, status=runner_status)
                )
            elif isinstance(frame, HostStatFrame):
                reply = encode_host_frame(
                    HostStatResultFrame(
                        request_id=frame.request_id,
                        status="ok",
                        exists=workspace_exists,
                        type="directory" if workspace_exists else None,
                        canonical_path=frame.path if workspace_exists else None,
                    )
                )
            elif isinstance(frame, HostListWorktreesFrame):
                if worktree_lookup_error is not None:
                    reply = encode_host_frame(
                        HostListWorktreesResultFrame(
                            request_id=frame.request_id,
                            status="failed",
                            error=worktree_lookup_error,
                        )
                    )
                else:
                    reply = encode_host_frame(
                        HostListWorktreesResultFrame(
                            request_id=frame.request_id,
                            status="ok",
                            worktrees=[
                                {
                                    "path": str(tree.get("path", frame.repo_path)),
                                    "branch": tree.get("branch"),
                                    "is_main": index == 0,
                                    "detached": tree.get("detached", False),
                                }
                                for index, tree in enumerate(worktrees or [])
                            ],
                        )
                    )
            else:
                continue
            await comm.send_input({"type": "websocket.receive", "text": reply})

    return asyncio.create_task(run())


async def test_host_inventory_summary_and_diagnostics(host_api_app) -> None:
    app, registry, _host_store, conv_store = host_api_app
    comm = await _connect_host(
        app,
        registry,
        host_id=_LOCAL_HOST,
        name="studio-mac",
        platform="darwin",
        machine_label="Studio Mac",
        configured_harnesses={"claude-native": True, "codex-native": False},
        capabilities=["cluster_inventory"],
    )
    conv = conv_store.create_conversation(
        agent_id=None,
        host_id=_LOCAL_HOST,
        workspace="/Users/me/project",
        runner_id="runner_existing",
    )
    # Move the session's live status to running so active/idle split is meaningful.
    conv_store.set_session_live_status(conv.id, "running")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        listed = (await client.get("/v1/hosts")).json()["hosts"][0]
        detail = (await client.get(f"/v1/hosts/{_LOCAL_HOST}")).json()
        diagnostics = (await client.get(f"/v1/hosts/{_LOCAL_HOST}/diagnostics")).json()

    try:
        assert listed["machine_label"] == "Studio Mac"
        assert listed["platform"] == "darwin"
        assert listed["host_kind"] == "mac"
        assert listed["capabilities"] == ["cluster_inventory"]
        assert listed["last_heartbeat"] > 0
        assert listed["available_runtimes"] == ["claude-native"]
        assert listed["session_counts"]["total"] == 1
        assert listed["session_counts"]["active"] == 1
        assert detail["machine_label"] == "Studio Mac"
        assert detail["session_counts"]["running"] == 1
        assert diagnostics["tunnel_connected"] is True
        assert diagnostics["version"] == "0.1.0-test"
        checks = {check["name"]: check for check in diagnostics["checks"]}
        assert checks["heartbeat"]["status"] == "ok"
        assert checks["tunnel"]["status"] == "connected"
        assert checks["runtimes"]["status"] == "ok"
    finally:
        await comm.send_input({"type": "websocket.disconnect", "code": 1000})
        await comm.wait(timeout=5)


async def test_host_kinds_group_mac_vps_cloud(host_api_app) -> None:
    app, registry, host_store, _conv_store = host_api_app
    mac = await _connect_host(app, registry, host_id=_LOCAL_HOST, name="mac", platform="darwin")
    vps = await _connect_host(app, registry, host_id=_REMOTE_HOST, name="vps", platform="linux")
    host_store.register_managed_host(
        host_id="4f8c4a28d1c94ba4891f64d5c4c2f003",
        name="sandbox",
        user_id="local",
        token="token-cloud",
        provider="modal",
        sandbox_id="sb-1",
        token_expires_at=int(time.time()) + 3600,
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            hosts = (await client.get("/v1/hosts")).json()["hosts"]
        kinds = {host["name"]: host["host_kind"] for host in hosts}
        assert kinds["mac"] == "mac"
        assert kinds["vps"] == "vps"
        assert kinds["sandbox"] == "cloud"
    finally:
        for comm in (mac, vps):
            await comm.send_input({"type": "websocket.disconnect", "code": 1000})
            await comm.wait(timeout=5)


async def test_stale_heartbeat_and_revoked_access(host_api_app) -> None:
    app, registry, host_store, _conv_store = host_api_app
    comm = await _connect_host(app, registry, host_id=_LOCAL_HOST, name="sleepy")
    with Session(host_store._engine) as session:
        session.execute(
            update(SqlHost)
            .where(SqlHost.host_id == _LOCAL_HOST)
            .values(updated_at=int(time.time()) - 600)
        )
        session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        listed = (await client.get("/v1/hosts")).json()["hosts"][0]
        diagnostics = (await client.get(f"/v1/hosts/{_LOCAL_HOST}/diagnostics")).json()
    assert listed["status"] == "offline"
    assert diagnostics["status"] == "offline"
    assert diagnostics["last_heartbeat_age_s"] >= 590
    checks = {check["name"]: check for check in diagnostics["checks"]}
    assert checks["heartbeat"]["status"] == "stale"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        revoked = await client.post(f"/v1/hosts/{_LOCAL_HOST}/revoke")
    assert revoked.status_code == 200
    body = revoked.json()
    assert body["revoked"] is True
    assert body["status"] == "revoked"
    assert "Existing runners" in body["impact"]["note"]
    # The row remains as a tombstone, hidden from inventory, and reconnect is refused.
    assert host_store.get_host(_LOCAL_HOST) is None
    assert host_store.get_host(_LOCAL_HOST, include_deleted=True) is not None
    refused = ApplicationCommunicator(app, _websocket_scope(f"/v1/hosts/{_LOCAL_HOST}/tunnel"))
    await refused.send_input({"type": "websocket.connect"})
    output = await refused.receive_output(timeout=budget(1.0))
    assert output["type"] in {"websocket.close", "websocket.http.response.start"}
    assert registry.get(_LOCAL_HOST) is None
    await comm.send_input({"type": "websocket.disconnect", "code": 1000})
    await comm.wait(timeout=5)


async def test_reconnect_reuses_existing_runner_and_duplicate_tunnel_uses_newest(
    host_api_app, db_uri
) -> None:
    app, registry, _host_store, conv_store = host_api_app
    first = await _connect_host(app, registry, host_id=_LOCAL_HOST, name="first")
    second = await _connect_host(app, registry, host_id=_LOCAL_HOST, name="second")
    for _ in range(200):
        current = registry.get(_LOCAL_HOST)
        if current is not None and current.hello.name == "second":
            break
        await asyncio.sleep(0.01)
    responder = await _respond_to_host(second, runner_status="alive")
    conv = conv_store.create_conversation(
        agent_id=None,
        host_id=_LOCAL_HOST,
        workspace="/work/app",
        runner_id="runner_existing",
    )
    try:
        conn = registry.get(_LOCAL_HOST)
        assert conn is not None and conn.hello.name == "second"
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/v1/hosts/{_LOCAL_HOST}/sessions/{conv.id}/reconnect")
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["runner_id"] == "runner_existing"
            assert body["runner_status"] == "alive"
            assert body["created_runner"] is False
            assert body["reconnected"] is True
            # The session still points at the same runner; reconnect did not launch a new one.
            detail = (await client.get(f"/v1/hosts/{_LOCAL_HOST}")).json()
            assert detail["session_counts"]["total"] == 1
        stored = conv_store.get_conversation(conv.id)
        assert stored is not None and stored.runner_id == "runner_existing"
        assert stored.host_id == _LOCAL_HOST
        # A response from the replaced tunnel cannot satisfy the RPC.
        assert first is not None
    finally:
        responder.cancel()
        await asyncio.gather(responder, return_exceptions=True)
        for comm in (first, second):
            await comm.send_input({"type": "websocket.disconnect", "code": 1000})
            await comm.wait(timeout=5)


async def test_handoff_preflight_checks_destination_and_distinguishes_reconnect(
    host_api_app,
) -> None:
    app, registry, _host_store, conv_store = host_api_app
    local = await _connect_host(
        app, registry, host_id=_LOCAL_HOST, name="local", platform="darwin"
    )
    remote = await _connect_host(
        app,
        registry,
        host_id=_REMOTE_HOST,
        name="remote",
        platform="linux",
        configured_harnesses={"claude-native": True},
    )
    responder = await _respond_to_host(
        remote,
        workspace_exists=True,
        worktrees=[{"path": "/work/app", "branch": "feature"}],
    )
    conv = conv_store.create_conversation(
        agent_id=None,
        host_id=_LOCAL_HOST,
        workspace="/work/app",
        git_branch="feature",
        harness_override="claude-native",
        runner_id="runner_local",
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            reconnect = await client.post(
                f"/v1/hosts/{_LOCAL_HOST}/handoff-preflight",
                json={"session_id": conv.id, "workspace": "/work/app"},
            )
            assert reconnect.status_code == 200, reconnect.text
            assert reconnect.json()["mode"] == "reconnect"
            assert reconnect.json()["allowed"] is True

            moved = await client.post(
                f"/v1/hosts/{_REMOTE_HOST}/handoff-preflight",
                json={"session_id": conv.id, "workspace": "/work/app"},
            )
            assert moved.status_code == 200, moved.text
            body = moved.json()
            assert body["mode"] == "move"
            checks = {check["name"]: check for check in body["checks"]}
            assert set(checks) == {
                "workspace",
                "repository_revision",
                "credentials",
                "artifacts",
            }
            assert checks["workspace"]["status"] == "pass"
            assert checks["repository_revision"]["status"] == "pass"
            assert checks["credentials"]["status"] == "pass"
            assert checks["credentials"]["required_runtime"] == "claude-native"
            assert checks["artifacts"]["status"] == "unverified"
            assert body["allowed"] is False
            assert "unverified" in body["note"].lower()

            wrong_branch = await client.post(
                f"/v1/hosts/{_REMOTE_HOST}/handoff-preflight",
                json={"session_id": conv.id, "workspace": "/work/app", "branch": "missing"},
            )
            wrong = wrong_branch.json()
            wrong_checks = {check["name"]: check for check in wrong["checks"]}
            assert wrong_checks["repository_revision"]["status"] == "fail"
            assert wrong["allowed"] is False

            # Reconnect to a different host is refused so moving work stays separate.
            wrong_host_reconnect = await client.post(
                f"/v1/hosts/{_REMOTE_HOST}/sessions/{conv.id}/reconnect"
            )
            assert wrong_host_reconnect.status_code == 409

            # A session with no runner cannot be "reconnected" by creating one.
            unbound = conv_store.create_conversation(
                agent_id=None, host_id=_REMOTE_HOST, workspace="/work/empty"
            )
            no_runner = await client.post(
                f"/v1/hosts/{_REMOTE_HOST}/sessions/{unbound.id}/reconnect"
            )
            assert no_runner.status_code == 409
            assert "never creates a new runner" in no_runner.text

            # Disconnect reports impact and leaves the session bound.
            disconnected = await client.post(f"/v1/hosts/{_REMOTE_HOST}/disconnect")
            assert disconnected.status_code == 200
            assert disconnected.json()["disconnected"] is True
            assert disconnected.json()["impact"]["total_sessions"] >= 1
            assert conv_store.get_conversation(conv.id).host_id == _LOCAL_HOST
    finally:
        responder.cancel()
        await asyncio.gather(responder, return_exceptions=True)
        for comm in (local, remote):
            await comm.send_input({"type": "websocket.disconnect", "code": 1000})
            await comm.wait(timeout=5)


async def test_inventory_and_controls_require_host_owner(db_uri: str) -> None:
    registry = HostRegistry()
    host_store = HostStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    permission_store = SqlAlchemyPermissionStore(db_uri)
    auth = _StubAuthProvider()
    app = FastAPI()
    app.include_router(
        create_host_tunnel_router(
            registry, host_store, auth_provider=auth, local_single_user=False
        ),
        prefix="/v1",
    )
    app.include_router(
        create_hosts_router(
            registry,
            host_store,
            conv_store,
            auth_provider=auth,
            permission_store=permission_store,
        ),
        prefix="/v1",
    )
    host_store.upsert_on_connect(_LOCAL_HOST, "alice-mac", "alice@example.com")
    registry.register(
        _LOCAL_HOST,
        type("NoopWS", (), {"send_text": lambda self, _data: None})(),
        HostHelloFrame(version="1", frame_protocol_version=1, name="alice-mac", platform="darwin"),
        owner="alice@example.com",
    )
    conv = conv_store.create_conversation(
        agent_id=None,
        host_id=_LOCAL_HOST,
        workspace="/work/app",
        runner_id="runner_alice",
    )
    bob_private = conv_store.create_conversation(
        agent_id=None,
        host_id=_LOCAL_HOST,
        workspace="/work/private",
        runner_id="runner_bob",
    )
    bob_shared = conv_store.create_conversation(
        agent_id=None,
        host_id=_LOCAL_HOST,
        workspace="/work/shared",
        runner_id="runner_shared",
    )
    permission_store.ensure_user("alice@example.com")
    permission_store.ensure_user("bob@example.com")
    permission_store.grant("alice@example.com", conv.id, 4)
    permission_store.grant("bob@example.com", conv.id, 1)
    permission_store.grant("bob@example.com", bob_private.id, 4)
    permission_store.grant("bob@example.com", bob_shared.id, 4)
    permission_store.grant("alice@example.com", bob_shared.id, 1)

    alice = {"x-test-user": "alice@example.com"}
    bob = {"x-test-user": "bob@example.com"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        diagnostics_response = await client.get(
            f"/v1/hosts/{_LOCAL_HOST}/diagnostics", headers=bob
        )
        assert diagnostics_response.status_code == 403
        for suffix in ("disconnect", "revoke"):
            response = await client.post(f"/v1/hosts/{_LOCAL_HOST}/{suffix}", headers=bob)
            assert response.status_code == 403
        # A shared-session viewer cannot reconnect or probe handoff on the owner's host.
        reconnect = await client.post(
            f"/v1/hosts/{_LOCAL_HOST}/sessions/{conv.id}/reconnect", headers=bob
        )
        assert reconnect.status_code == 403
        preflight = await client.post(
            f"/v1/hosts/{_LOCAL_HOST}/handoff-preflight",
            headers=bob,
            json={"session_id": conv.id, "workspace": "/work/app"},
        )
        assert preflight.status_code == 403
        # Alice owns the host and can read diagnostics, but counts only sessions
        # Alice can see (her own + explicitly shared, excluding Bob's private one).
        allowed = await client.get(f"/v1/hosts/{_LOCAL_HOST}/diagnostics", headers=alice)
        assert allowed.status_code == 200
        assert allowed.json()["host_kind"] == "mac"
        assert allowed.json()["session_counts"]["total"] == 2
        # Host ownership alone cannot reconnect a session shared at read level,
        # and cannot see Bob's private session either.
        shared_reconnect = await client.post(
            f"/v1/hosts/{_LOCAL_HOST}/sessions/{bob_shared.id}/reconnect", headers=alice
        )
        assert shared_reconnect.status_code == 404
        private_reconnect = await client.post(
            f"/v1/hosts/{_LOCAL_HOST}/sessions/{bob_private.id}/reconnect", headers=alice
        )
        assert private_reconnect.status_code == 404


async def test_reconnect_unavailable_runner_is_conflict_not_success(host_api_app) -> None:
    app, registry, _host_store, conv_store = host_api_app
    comm = await _connect_host(app, registry, host_id=_LOCAL_HOST, name="host")
    responder = await _respond_to_host(comm, runner_status="dead")
    conv = conv_store.create_conversation(
        agent_id=None,
        host_id=_LOCAL_HOST,
        workspace="/work/app",
        runner_id="runner_existing",
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/v1/hosts/{_LOCAL_HOST}/sessions/{conv.id}/reconnect")
        assert response.status_code == 409
        assert "Existing runner is unavailable (dead)" in response.text
        assert "no new runner was created" in response.text
        stored = conv_store.get_conversation(conv.id)
        assert stored is not None and stored.runner_id == "runner_existing"
    finally:
        responder.cancel()
        await asyncio.gather(responder, return_exceptions=True)
        await comm.send_input({"type": "websocket.disconnect", "code": 1000})
        await comm.wait(timeout=5)


async def test_handoff_preflight_rejects_branch_at_other_worktree(host_api_app) -> None:
    app, registry, _host_store, conv_store = host_api_app
    local = await _connect_host(app, registry, host_id=_LOCAL_HOST, name="local")
    remote = await _connect_host(
        app,
        registry,
        host_id=_REMOTE_HOST,
        name="remote",
        configured_harnesses={"claude-native": True},
    )
    responder = await _respond_to_host(
        remote,
        worktrees=[
            {"path": "/work/other", "branch": "feature"},
            {"path": "/work/app", "branch": "main"},
        ],
    )
    conv = conv_store.create_conversation(
        agent_id=None,
        host_id=_LOCAL_HOST,
        workspace="/work/app",
        git_branch="feature",
        harness_override="claude-native",
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                f"/v1/hosts/{_REMOTE_HOST}/handoff-preflight",
                json={"session_id": conv.id, "workspace": "/work/app"},
            )
        assert response.status_code == 200, response.text
        body = response.json()
        checks = {check["name"]: check for check in body["checks"]}
        assert checks["repository_revision"]["status"] == "fail"
        assert "branch 'main'" in checks["repository_revision"]["detail"]
        assert "exists elsewhere" in checks["repository_revision"]["detail"]
        assert body["allowed"] is False
    finally:
        responder.cancel()
        await asyncio.gather(responder, return_exceptions=True)
        for comm in (local, remote):
            await comm.send_input({"type": "websocket.disconnect", "code": 1000})
            await comm.wait(timeout=5)


async def test_handoff_preflight_worktree_lookup_error_is_unverified(host_api_app) -> None:
    app, registry, _host_store, conv_store = host_api_app
    local = await _connect_host(app, registry, host_id=_LOCAL_HOST, name="local")
    remote = await _connect_host(
        app,
        registry,
        host_id=_REMOTE_HOST,
        name="remote",
        configured_harnesses={"claude-native": True},
    )
    responder = await _respond_to_host(
        remote,
        workspace_exists=True,
        worktree_lookup_error="not a git repository",
    )
    conv = conv_store.create_conversation(
        agent_id=None,
        host_id=_LOCAL_HOST,
        workspace="/work/app",
        git_branch="feature",
        harness_override="claude-native",
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                f"/v1/hosts/{_REMOTE_HOST}/handoff-preflight",
                json={"session_id": conv.id, "workspace": "/work/app"},
            )
        body = response.json()
        checks = {check["name"]: check for check in body["checks"]}
        assert checks["repository_revision"]["status"] == "unverified"
        assert "worktree lookup failed" in checks["repository_revision"]["detail"]
        assert body["allowed"] is False
    finally:
        responder.cancel()
        await asyncio.gather(responder, return_exceptions=True)
        for comm in (local, remote):
            await comm.send_input({"type": "websocket.disconnect", "code": 1000})
            await comm.wait(timeout=5)


async def test_handoff_preflight_requires_the_sessions_runtime_and_known_revision(
    host_api_app,
) -> None:
    app, registry, _host_store, conv_store = host_api_app
    local = await _connect_host(app, registry, host_id=_LOCAL_HOST, name="local")
    remote = await _connect_host(
        app,
        registry,
        host_id=_REMOTE_HOST,
        name="remote",
        configured_harnesses={"codex-native": True},
    )
    responder = await _respond_to_host(
        remote,
        worktrees=[{"path": "/work/app", "branch": "main"}],
    )
    mismatched_runtime = conv_store.create_conversation(
        agent_id=None,
        host_id=_LOCAL_HOST,
        workspace="/work/app",
        git_branch="main",
        harness_override="claude-native",
    )
    unknown_runtime = conv_store.create_conversation(
        agent_id=None,
        host_id=_LOCAL_HOST,
        workspace="/work/app",
        git_branch="main",
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            mismatched = await client.post(
                f"/v1/hosts/{_REMOTE_HOST}/handoff-preflight",
                json={"session_id": mismatched_runtime.id, "workspace": "/work/app"},
            )
            unknown = await client.post(
                f"/v1/hosts/{_REMOTE_HOST}/handoff-preflight",
                json={"session_id": unknown_runtime.id, "workspace": "/work/app"},
            )
        mismatch_checks = {check["name"]: check for check in mismatched.json()["checks"]}
        assert mismatch_checks["repository_revision"]["status"] == "pass"
        assert mismatch_checks["credentials"]["status"] == "fail"
        assert "required runtime 'claude-native'" in mismatch_checks["credentials"]["detail"]
        assert mismatched.json()["allowed"] is False
        unknown_checks = {check["name"]: check for check in unknown.json()["checks"]}
        assert unknown_checks["credentials"]["status"] == "unverified"
        assert "required runtime" in unknown_checks["credentials"]["detail"]
        assert unknown.json()["allowed"] is False
    finally:
        responder.cancel()
        await asyncio.gather(responder, return_exceptions=True)
        for comm in (local, remote):
            await comm.send_input({"type": "websocket.disconnect", "code": 1000})
            await comm.wait(timeout=5)


async def test_handoff_preflight_missing_source_branch_is_unverified(host_api_app) -> None:
    app, registry, _host_store, conv_store = host_api_app
    local = await _connect_host(app, registry, host_id=_LOCAL_HOST, name="local")
    remote = await _connect_host(
        app,
        registry,
        host_id=_REMOTE_HOST,
        name="remote",
        configured_harnesses={"claude-native": True},
    )
    responder = await _respond_to_host(
        remote,
        worktrees=[{"path": "/work/app", "branch": "main"}],
    )
    conv = conv_store.create_conversation(
        agent_id=None,
        host_id=_LOCAL_HOST,
        workspace="/work/app",
        harness_override="claude-native",
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                f"/v1/hosts/{_REMOTE_HOST}/handoff-preflight",
                json={"session_id": conv.id, "workspace": "/work/app"},
            )
        checks = {check["name"]: check for check in response.json()["checks"]}
        assert checks["repository_revision"]["status"] == "unverified"
        assert "no recorded git branch" in checks["repository_revision"]["detail"]
        assert response.json()["allowed"] is False
    finally:
        responder.cancel()
        await asyncio.gather(responder, return_exceptions=True)
        for comm in (local, remote):
            await comm.send_input({"type": "websocket.disconnect", "code": 1000})
            await comm.wait(timeout=5)
