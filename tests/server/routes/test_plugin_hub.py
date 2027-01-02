"""Bot plugin hub routes: catalog, install, duplicate, rollback, and isolation."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from omnigent.errors import OmnigentError
from omnigent.host.frames import (
    CAP_PLUGIN_HUB,
    HostHelloFrame,
    HostPluginHubFrame,
    HostPluginHubResultFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.server.routes.plugin_hub import (
    PluginHealthCache,
    create_plugin_hub_router,
)
from omnigent.stores.bot_store import BotStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.plugin_hub_store import PluginHubStore

_HOST_ID = "a828988dc0b441fb8d04dad3761773b9"
_SECRET = "synthetic-host-token-value"


class _Auth:
    def get_user_id(self, request: Request) -> str | None:
        return request.headers.get("x-test-user")


def _register(registry: HostRegistry, *capabilities: str) -> HostConnection:
    return registry.register(
        _HOST_ID,
        AsyncMock(),
        HostHelloFrame(
            version="test",
            frame_protocol_version=1,
            name="laptop",
            capabilities=list(capabilities),
        ),
        owner="owner",
    )


@dataclass
class FakeHost:
    conn: HostConnection
    probe_health: dict[str, object]
    install_status: str = "ok"
    upgrade_status: str = "ok"
    installed: bool = False
    frames: list[HostPluginHubFrame] | None = None

    def __post_init__(self) -> None:
        if self.frames is None:
            self.frames = []

    def _health(self) -> dict[str, object]:
        return {
            "status": "ready" if self.installed else "not_installed",
            "installed": self.installed,
            "installed_version": "1.0.0" if self.installed else None,
            "enabled": self.installed,
            "auth": {"state": "valid", "ref": "env:PLUGIN_HUB_TEST_TOKEN"},
            "checked_at": int(time.time()),
            **self.probe_health,
        }

    def respond(self, frame: HostPluginHubFrame) -> HostPluginHubResultFrame:
        assert self.frames is not None
        self.frames.append(frame)
        if frame.action == "list":
            installed = (
                [
                    {
                        "id": "a" * 64,
                        "name": "review-toolkit",
                        "harness": frame.harness,
                        "marketplace": "omnigent",
                        "version": "1.0.0",
                        "enabled": True,
                        "skills": [],
                        "mcp_servers": [],
                        "has_hooks": False,
                        "has_commands": True,
                    }
                ]
                if self.installed
                else []
            )
            return HostPluginHubResultFrame(
                frame.request_id,
                "ok",
                result={
                    "status": "ok",
                    "operation": "list",
                    "harness": frame.harness,
                    "installed": installed,
                    "connections": [],
                    "supported_operations": [
                        "disable",
                        "enable",
                        "install",
                        "list",
                        "probe",
                        "rollback",
                        "upgrade",
                    ],
                },
            )
        if frame.action == "probe":
            health = self._health()
            return HostPluginHubResultFrame(
                frame.request_id,
                "ok",
                result={"status": health["status"], "health": health},
            )
        if frame.action == "install":
            if self.install_status != "ok":
                return HostPluginHubResultFrame(
                    frame.request_id,
                    "ok",
                    result={
                        "status": self.install_status,
                        "error": "synthetic install failed",
                        "remedy": "retry after fixing the host",
                    },
                )
            self.installed = True
            return HostPluginHubResultFrame(
                frame.request_id,
                "ok",
                result={
                    "status": "ok",
                    "connection_id": frame.connection_id,
                    "plugin": {
                        "id": "review-toolkit",
                        "name": "review-toolkit",
                        "harness": frame.harness,
                        "version": "1.0.0",
                    },
                    "health": self._health(),
                },
            )
        if frame.action == "upgrade":
            if self.upgrade_status != "ok":
                return HostPluginHubResultFrame(
                    frame.request_id,
                    "ok",
                    result={
                        "status": "failed",
                        "error": "synthetic interrupted upgrade",
                        "rolled_back": True,
                        "remedy": "previous config restored",
                    },
                )
            return HostPluginHubResultFrame(
                frame.request_id,
                "ok",
                result={
                    "status": "ok",
                    "plugin": {"version": "1.0.0"},
                    "previous_version": "0.9.0",
                    "health": self._health(),
                },
            )
        return HostPluginHubResultFrame(frame.request_id, "ok", result={"status": "ok"})


async def _drive(
    task: asyncio.Task[httpx.Response],
    host: FakeHost,
) -> httpx.Response:
    while not task.done():
        frame_task = asyncio.ensure_future(host.conn.outbound_queue.get())
        done, _ = await asyncio.wait({task, frame_task}, return_when=asyncio.FIRST_COMPLETED)
        if frame_task in done:
            raw = frame_task.result()
            assert raw is not None
            frame = decode_host_frame(raw.data)
            assert isinstance(frame, HostPluginHubFrame)
            result = host.respond(frame)
            future = host.conn.pending_plugin_hub.get(frame.request_id)
            assert future is not None
            future.set_result(result)
        else:
            frame_task.cancel()
    return task.result()


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.fixture
def plugin_hub_app(db_uri: str):
    registry = HostRegistry()
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(_HOST_ID, "laptop", "owner")
    bots = BotStore(db_uri)
    alpha = bots.create_bot("owner", slug="alpha", name="Alpha", default_host_id=_HOST_ID)
    beta = bots.create_bot("owner", slug="beta", name="Beta", default_host_id=_HOST_ID)
    store = PluginHubStore(db_uri)
    cache = PluginHealthCache(ttl_s=30.0)
    app = FastAPI()
    app.include_router(
        create_plugin_hub_router(
            registry,
            hosts,
            bots,
            store,
            auth_provider=_Auth(),
            health_cache=cache,
        ),
        prefix="/v1",
    )

    @app.exception_handler(OmnigentError)
    async def handle_error(request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content={"detail": exc.message})

    return app, registry, bots, store, cache, {"alpha": alpha.id, "beta": beta.id}


async def test_catalog_lists_permissions_and_is_bot_scoped(plugin_hub_app) -> None:
    app, registry, _bots, _store, _cache, bot_ids = plugin_hub_app
    host = FakeHost(_register(registry, CAP_PLUGIN_HUB), {})
    async with _client(app) as client:
        task = asyncio.create_task(
            client.get(
                f"/v1/bots/{bot_ids['alpha']}/plugins",
                params={"host_id": _HOST_ID, "harness": "claude"},
                headers={"x-test-user": "owner"},
            )
        )
        response = await _drive(task, host)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["bot_id"] == bot_ids["alpha"]
    assert body["harness"] == "claude"
    item = body["catalog"][0]
    assert item["id"] == "review-toolkit"
    assert item["supported_harnesses"] == ["claude", "pi"]
    assert item["permissions"][0]["id"] == "workspace-read"
    assert item["auth"]["method"] == "host_reference"
    assert item["auth"]["scopes"] == ["review:read"]
    assert item["compatible"] is True
    assert item["installed_on_host"] is False
    assert item["enabled_for_bot"] is False
    assert host.frames and host.frames[0].action == "list"


async def test_install_requires_permissions_then_records_connection_and_duplicate(
    plugin_hub_app,
) -> None:
    app, registry, _bots, store, _cache, bot_ids = plugin_hub_app
    host = FakeHost(_register(registry, CAP_PLUGIN_HUB), {})
    async with _client(app) as client:
        unconfirmed = await client.post(
            f"/v1/bots/{bot_ids['alpha']}/plugins/review-toolkit/install",
            json={
                "host_id": _HOST_ID,
                "harness": "claude",
                "auth_ref": "env:PLUGIN_HUB_TEST_TOKEN",
            },
            headers={"x-test-user": "owner"},
        )
        assert unconfirmed.status_code == 400
        assert not host.frames

        task = asyncio.create_task(
            client.post(
                f"/v1/bots/{bot_ids['alpha']}/plugins/review-toolkit/install",
                json={
                    "host_id": _HOST_ID,
                    "harness": "claude",
                    "auth_ref": "env:PLUGIN_HUB_TEST_TOKEN",
                    "confirm_permissions": True,
                },
                headers={"x-test-user": "owner"},
            )
        )
        response = await _drive(task, host)
        assert response.status_code == 200, response.text
        body = response.json()
        item = body["plugin"]
        assert item["status"] == "ready"
        assert item["installed_on_host"] is True
        assert item["enabled_for_bot"] is True
        connection_id = item["connection_id"]
        assert connection_id.startswith("pc_")
        stored = store.list_connections("owner", bot_ids["alpha"])
        assert [entry.connection_id for entry in stored] == [connection_id]
        assert stored[0].auth_ref == "env:PLUGIN_HUB_TEST_TOKEN"
        assert _SECRET not in response.text
        install_frames = [frame for frame in host.frames if frame.action == "install"]
        assert install_frames[0].auth_ref == "env:PLUGIN_HUB_TEST_TOKEN"

        # A second identical install is idempotent and keeps the same connection id.
        host.respond = lambda frame: (  # type: ignore[method-assign]
            HostPluginHubResultFrame(
                frame.request_id,
                "ok",
                result={
                    "status": "already_installed",
                    "connection_id": frame.connection_id,
                    "plugin": {"version": "1.0.0"},
                    "health": host._health(),
                },
            )
            if frame.action == "install"
            else FakeHost.respond(host, frame)
        )
        task = asyncio.create_task(
            client.post(
                f"/v1/bots/{bot_ids['alpha']}/plugins/review-toolkit/install",
                json={
                    "host_id": _HOST_ID,
                    "harness": "claude",
                    "auth_ref": "env:PLUGIN_HUB_TEST_TOKEN",
                    "confirm_permissions": True,
                },
                headers={"x-test-user": "owner"},
            )
        )
        duplicate = await _drive(task, host)
        assert duplicate.status_code == 200
        assert duplicate.json()["plugin"]["connection_id"] == connection_id
        assert duplicate.json()["plugin"]["operation_status"] == "already_installed"
        assert len(store.list_connections("owner", bot_ids["alpha"])) == 1
        assert host.frames[-1].connection_id == connection_id


async def test_incompatible_harness_fails_before_reaching_host(plugin_hub_app) -> None:
    app, registry, _bots, _store, _cache, bot_ids = plugin_hub_app
    host = FakeHost(_register(registry, CAP_PLUGIN_HUB), {})
    async with _client(app) as client:
        response = await client.post(
            f"/v1/bots/{bot_ids['alpha']}/plugins/review-toolkit/install",
            json={
                "host_id": _HOST_ID,
                "harness": "codex",
                "auth_ref": "env:PLUGIN_HUB_TEST_TOKEN",
                "confirm_permissions": True,
            },
            headers={"x-test-user": "owner"},
        )
    assert response.status_code == 422
    assert "does not support codex" in response.json()["detail"]
    assert not host.frames
    assert not host.conn.outbound_queue.qsize()


async def test_one_bot_cannot_reuse_another_bots_connection(plugin_hub_app) -> None:
    app, registry, _bots, store, _cache, bot_ids = plugin_hub_app
    host = FakeHost(_register(registry, CAP_PLUGIN_HUB), {})
    async with _client(app) as client:
        task = asyncio.create_task(
            client.post(
                f"/v1/bots/{bot_ids['alpha']}/plugins/review-toolkit/install",
                json={
                    "host_id": _HOST_ID,
                    "harness": "claude",
                    "auth_ref": "env:PLUGIN_HUB_TEST_TOKEN",
                    "confirm_permissions": True,
                },
                headers={"x-test-user": "owner"},
            )
        )
        installed = await _drive(task, host)
        assert installed.status_code == 200
        connection_id = installed.json()["plugin"]["connection_id"]
        frames_before = len(host.frames)

        reused = await client.post(
            f"/v1/bots/{bot_ids['beta']}/plugins/review-toolkit/install",
            json={
                "host_id": _HOST_ID,
                "harness": "claude",
                "auth_ref": "env:PLUGIN_HUB_TEST_TOKEN",
                "connection_id": connection_id,
                "confirm_permissions": True,
            },
            headers={"x-test-user": "owner"},
        )
    assert reused.status_code == 403
    assert "another bot" in reused.json()["detail"]
    assert len(host.frames) == frames_before
    assert store.list_connections("owner", bot_ids["beta"]) == []
    assert [
        entry.connection_id for entry in store.list_connections("owner", bot_ids["alpha"])
    ] == [connection_id]


async def test_revoked_credential_and_interrupted_upgrade(plugin_hub_app) -> None:
    app, registry, _bots, store, cache, bot_ids = plugin_hub_app
    host = FakeHost(_register(registry, CAP_PLUGIN_HUB), {})
    async with _client(app) as client:
        task = asyncio.create_task(
            client.post(
                f"/v1/bots/{bot_ids['alpha']}/plugins/review-toolkit/install",
                json={
                    "host_id": _HOST_ID,
                    "harness": "claude",
                    "auth_ref": "env:PLUGIN_HUB_TEST_TOKEN",
                    "confirm_permissions": True,
                },
                headers={"x-test-user": "owner"},
            )
        )
        installed = await _drive(task, host)
        assert installed.status_code == 200
        version_before = store.list_connections("owner", bot_ids["alpha"])[0].installed_version

        host.upgrade_status = "failed"
        task = asyncio.create_task(
            client.post(
                f"/v1/bots/{bot_ids['alpha']}/plugins/review-toolkit/upgrade",
                json={
                    "host_id": _HOST_ID,
                    "harness": "claude",
                    "confirm_permissions": True,
                },
                headers={"x-test-user": "owner"},
            )
        )
        failed_upgrade = await _drive(task, host)
        assert failed_upgrade.status_code == 502
        assert "Previous configuration was restored" in failed_upgrade.json()["detail"]
        assert (
            store.list_connections("owner", bot_ids["alpha"])[0].installed_version
            == version_before
        )

        host.probe_health = {
            "status": "needs_sign_in",
            "auth": {"state": "missing", "ref": "env:PLUGIN_HUB_TEST_TOKEN"},
            "error": "The plugin credential reference is missing or expired.",
            "remedy": "Provide env:PLUGIN_HUB_TEST_TOKEN on the host and refresh.",
        }
        task = asyncio.create_task(
            client.post(
                f"/v1/bots/{bot_ids['alpha']}/plugins/review-toolkit/probe",
                json={"host_id": _HOST_ID, "harness": "claude"},
                headers={"x-test-user": "owner"},
            )
        )
        probe = await _drive(task, host)
        assert probe.status_code == 200
        assert probe.json()["plugin"]["status"] == "needs_sign_in"
        assert "PLUGIN_HUB_TEST_TOKEN" in probe.json()["plugin"]["remedy"]
        assert _SECRET not in probe.text
        assert len(cache) >= 1


async def test_health_cache_invalidates_on_reconnect_expiry_and_runtime(
    plugin_hub_app,
) -> None:
    _app, registry, _bots, _store, cache, bot_ids = plugin_hub_app
    bot_id = bot_ids["alpha"]
    conn = _register(registry, CAP_PLUGIN_HUB)
    future_expiry = int(time.time()) + 120
    health = {
        "status": "ready",
        "installed": True,
        "auth": {
            "state": "valid",
            "ref": "env:PLUGIN_HUB_TEST_TOKEN",
            "expires_at": future_expiry,
        },
    }
    cache.set(
        conn=conn,
        bot_id=bot_id,
        harness="claude",
        plugin_id="review-toolkit",
        connection_id="pc_" + "a" * 32,
        auth_ref="env:PLUGIN_HUB_TEST_TOKEN",
        health=health,
        checked_at=1000.0,
    )
    assert (
        cache.get(
            conn=conn,
            bot_id=bot_id,
            harness="claude",
            plugin_id="review-toolkit",
            connection_id="pc_" + "a" * 32,
            auth_ref="env:PLUGIN_HUB_TEST_TOKEN",
            now=1001.0,
        )
        is not None
    )
    # Runtime switch is a different cache key.
    assert (
        cache.get(
            conn=conn,
            bot_id=bot_id,
            harness="pi",
            plugin_id="review-toolkit",
            connection_id="pc_" + "a" * 32,
            auth_ref="env:PLUGIN_HUB_TEST_TOKEN",
            now=1001.0,
        )
        is None
    )
    # Host reconnect replaces the HostConnection object.
    reconnected = _register(registry, CAP_PLUGIN_HUB)
    assert (
        cache.get(
            conn=reconnected,
            bot_id=bot_id,
            harness="claude",
            plugin_id="review-toolkit",
            connection_id="pc_" + "a" * 32,
            auth_ref="env:PLUGIN_HUB_TEST_TOKEN",
            now=1001.0,
        )
        is None
    )
    # Credential expiry invalidates the cached health.
    cache.set(
        conn=reconnected,
        bot_id=bot_id,
        harness="claude",
        plugin_id="review-toolkit",
        connection_id="pc_" + "a" * 32,
        auth_ref="env:PLUGIN_HUB_TEST_TOKEN",
        health=health,
        checked_at=1000.0,
    )
    assert (
        cache.get(
            conn=reconnected,
            bot_id=bot_id,
            harness="claude",
            plugin_id="review-toolkit",
            connection_id="pc_" + "a" * 32,
            auth_ref="env:PLUGIN_HUB_TEST_TOKEN",
            now=future_expiry + 1,
        )
        is None
    )


def test_plugin_hub_frames_round_trip_and_drop_secrets() -> None:
    request = HostPluginHubFrame(
        "req_1",
        action="install",
        harness="claude",
        plugin_id="review-toolkit",
        bot_id="bot_alpha",
        connection_id="pc_" + "a" * 32,
        auth_ref="env:PLUGIN_HUB_TEST_TOKEN",
    )
    assert decode_host_frame(encode_host_frame(request)) == request
    result = decode_host_frame(
        json.dumps(
            {
                "kind": "host.plugin_hub_result",
                "request_id": "req_1",
                "status": "ok",
                "result": {
                    "status": "ok",
                    "auth_ref": "env:PLUGIN_HUB_TEST_TOKEN",
                    "secret": "synthetic-secret",
                    "health": {
                        "status": "ready",
                        "token": "synthetic-secret",
                        "auth": {"state": "valid", "ref": "env:X", "value": "secret"},
                    },
                },
            }
        )
    )
    assert isinstance(result, HostPluginHubResultFrame)
    assert result.result is not None
    assert "secret" not in json.dumps(result.result)
    assert "synthetic-secret" not in json.dumps(result.result)
    assert result.result["health"]["auth"]["ref"] == "env:X"


async def test_enable_disable_updates_host_bot_activation(plugin_hub_app) -> None:
    app, registry, _bots, store, _cache, bot_ids = plugin_hub_app
    host = FakeHost(_register(registry, CAP_PLUGIN_HUB), {})
    async with _client(app) as client:
        task = asyncio.create_task(
            client.post(
                f"/v1/bots/{bot_ids['alpha']}/plugins/review-toolkit/install",
                json={
                    "host_id": _HOST_ID,
                    "harness": "claude",
                    "auth_ref": "env:PLUGIN_HUB_TEST_TOKEN",
                    "confirm_permissions": True,
                },
                headers={"x-test-user": "owner"},
            )
        )
        installed = await _drive(task, host)
        assert installed.status_code == 200
        original = FakeHost.respond

        def respond_with_activation(frame: HostPluginHubFrame) -> HostPluginHubResultFrame:
            if frame.action in ("enable", "disable"):
                host.frames.append(frame)  # type: ignore[union-attr]
                enabled = frame.action == "enable"
                return HostPluginHubResultFrame(
                    frame.request_id,
                    "ok",
                    result={
                        "status": "ok",
                        "health": {
                            **host._health(),
                            "enabled": enabled,
                            "status": "ready" if enabled else "disabled",
                        },
                    },
                )
            return original(host, frame)

        host.respond = respond_with_activation  # type: ignore[method-assign]
        task = asyncio.create_task(
            client.post(
                f"/v1/bots/{bot_ids['alpha']}/plugins/review-toolkit/disable",
                json={"host_id": _HOST_ID, "harness": "claude"},
                headers={"x-test-user": "owner"},
            )
        )
        disabled = await _drive(task, host)
        assert disabled.status_code == 200, disabled.text
        assert disabled.json()["plugin"]["enabled_for_bot"] is False
        assert disabled.json()["plugin"]["status"] == "disabled"
        frame = host.frames[-1]
        assert (frame.action, frame.bot_id) == ("disable", bot_ids["alpha"])
        assert frame.connection_id == installed.json()["plugin"]["connection_id"]
        assert store.list_connections("owner", bot_ids["alpha"])[0].enabled_for_bot is False

        task = asyncio.create_task(
            client.post(
                f"/v1/bots/{bot_ids['alpha']}/plugins/review-toolkit/enable",
                json={"host_id": _HOST_ID, "harness": "claude"},
                headers={"x-test-user": "owner"},
            )
        )
        enabled = await _drive(task, host)
        assert enabled.status_code == 200, enabled.text
        assert enabled.json()["plugin"]["enabled_for_bot"] is True
        assert host.frames[-1].action == "enable"
