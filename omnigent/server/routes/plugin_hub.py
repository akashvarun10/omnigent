"""Bot-scoped plugin hub catalog, install, and health routes."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import time
from dataclasses import dataclass

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from omnigent.host.frames import (
    CAP_PLUGIN_HUB,
    HostPluginHubFrame,
    HostPluginHubResultFrame,
    encode_host_frame,
)
from omnigent.plugin_hub.catalog import (
    KNOWN_RUNTIME_HARNESSES,
    PluginCatalogItem,
    catalog_item,
    catalog_items,
    normalize_plugin_harness,
    public_catalog_item,
)
from omnigent.server.auth import AuthProvider
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._host_launch import host_absent_error, resolve_host_owner
from omnigent.stores.bot_store import BotRecord, BotStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.plugin_hub_store import BotPluginConnection, PluginHubStore

_PLUGIN_HUB_TIMEOUT_S = 30.0
_HEALTH_TTL_S = 60.0
_HOST_REFERENCE_RE = re.compile(
    r"^(?:env:[A-Za-z_][A-Za-z0-9_]{0,127}|keychain:[A-Za-z0-9._-]{1,128})$"
)


class PluginInstallRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    host_id: str | None = None
    harness: str | None = None
    auth_ref: str | None = Field(default=None, max_length=256)
    connection_id: str | None = Field(default=None, max_length=64)
    confirm_permissions: bool = False


class PluginActionRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    host_id: str | None = None
    harness: str | None = None


class PluginUpgradeRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    host_id: str | None = None
    harness: str | None = None
    confirm_permissions: bool = False


@dataclass
class _HealthCacheEntry:
    conn: HostConnection
    bot_id: str
    harness: str
    plugin_id: str
    connection_id: str | None
    auth_ref: str | None
    health: dict[str, object]
    checked_at: float
    expires_at: float | None
    account_fingerprint: str


class PluginHealthCache:
    """In-memory plugin health cache invalidated by connection, harness, or expiry changes."""

    def __init__(self, *, ttl_s: float = _HEALTH_TTL_S) -> None:
        self._ttl_s = ttl_s
        self._entries: dict[tuple[str, str, str, str], _HealthCacheEntry] = {}

    def _fingerprint(self, conn: HostConnection) -> str:
        accounts = conn.hello.harness_accounts
        return json.dumps(accounts, sort_keys=True, default=str) if accounts else ""

    def _account_expired(self, conn: HostConnection, harness: str) -> bool:
        accounts = conn.hello.harness_accounts
        if not isinstance(accounts, dict):
            return False
        for key in (harness, f"{harness}-native", f"{harness}-sdk"):
            account = accounts.get(key)
            if isinstance(account, dict) and account.get("expired") is True:
                return True
        return False

    def get(
        self,
        *,
        conn: HostConnection,
        bot_id: str,
        harness: str,
        plugin_id: str,
        connection_id: str | None,
        auth_ref: str | None,
        now: float | None = None,
    ) -> dict[str, object] | None:
        key = (conn.host_id, bot_id, harness, plugin_id)
        entry = self._entries.get(key)
        if entry is None:
            return None
        current = time.time() if now is None else now
        if (
            entry.conn is not conn
            or entry.harness != harness
            or entry.connection_id != connection_id
            or entry.auth_ref != auth_ref
            or current - entry.checked_at > self._ttl_s
            or (entry.expires_at is not None and current >= entry.expires_at)
            or entry.account_fingerprint != self._fingerprint(conn)
            or self._account_expired(conn, harness)
        ):
            self._entries.pop(key, None)
            return None
        return dict(entry.health)

    def set(
        self,
        *,
        conn: HostConnection,
        bot_id: str,
        harness: str,
        plugin_id: str,
        connection_id: str | None,
        auth_ref: str | None,
        health: dict[str, object],
        checked_at: float | None = None,
    ) -> None:
        auth = health.get("auth")
        expires = auth.get("expires_at") if isinstance(auth, dict) else None
        expires_at = float(expires) if isinstance(expires, (int, float)) else None
        self._entries[(conn.host_id, bot_id, harness, plugin_id)] = _HealthCacheEntry(
            conn=conn,
            bot_id=bot_id,
            harness=harness,
            plugin_id=plugin_id,
            connection_id=connection_id,
            auth_ref=auth_ref,
            health=dict(health),
            checked_at=time.time() if checked_at is None else checked_at,
            expires_at=expires_at,
            account_fingerprint=self._fingerprint(conn),
        )

    def clear(self) -> None:
        self._entries.clear()

    def __len__(self) -> int:
        return len(self._entries)


async def request_host_plugin_hub(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    action: str,
    harness: str,
    plugin_id: str | None = None,
    bot_id: str | None = None,
    connection_id: str | None = None,
    auth_ref: str | None = None,
    timeout_s: float = _PLUGIN_HUB_TIMEOUT_S,
) -> HostPluginHubResultFrame:
    """Send one plugin hub frame and wait for its correlated result."""
    request_id = secrets.token_hex(8)
    future: asyncio.Future[HostPluginHubResultFrame] = asyncio.get_running_loop().create_future()
    host_conn.pending_plugin_hub[request_id] = future
    try:
        host_registry.send_text(
            host_conn,
            encode_host_frame(
                HostPluginHubFrame(
                    request_id=request_id,
                    action=action,
                    harness=harness,
                    plugin_id=plugin_id,
                    bot_id=bot_id,
                    connection_id=connection_id,
                    auth_ref=auth_ref,
                )
            ),
        )
        return await asyncio.wait_for(future, timeout=timeout_s)
    except ConnectionError as exc:
        raise HTTPException(
            status_code=502, detail=f"host '{host_conn.host_id}' connection lost"
        ) from exc
    except TimeoutError as exc:
        raise HTTPException(
            status_code=504,
            detail=f"host '{host_conn.host_id}' did not answer plugin request",
        ) from exc
    finally:
        host_conn.pending_plugin_hub.pop(request_id, None)


def _public_auth_ref(health: dict[str, object], binding: BotPluginConnection | None) -> str | None:
    if binding is not None and binding.auth_ref:
        return binding.auth_ref
    auth = health.get("auth")
    if isinstance(auth, dict):
        ref = auth.get("ref")
        if isinstance(ref, str):
            return ref
    return None


def _public_connection(
    item: PluginCatalogItem,
    *,
    harness: str,
    host_id: str,
    installed_rows: list[dict[str, object]],
    binding: BotPluginConnection | None,
    health: dict[str, object] | None,
    host_supported: bool,
) -> dict[str, object]:
    compatible = item.supports(harness)
    health = health or {}
    installed_on_host = bool(health.get("installed")) or any(
        row.get("name") == item.name
        and (not row.get("marketplace") or row.get("marketplace") == item.marketplace)
        for row in installed_rows
    )
    enabled_for_bot = bool(binding.enabled_for_bot) if binding is not None else False
    status: str
    remedy: str | None = None
    if not compatible:
        status = "incompatible"
        remedy = f"Use one of: {', '.join(item.supported_harnesses)}."
    elif not host_supported:
        status = "failed"
        remedy = "Update the host to manage plugins."
    else:
        host_status = health.get("status")
        if isinstance(host_status, str) and host_status:
            status = host_status
            remedy = health.get("remedy") if isinstance(health.get("remedy"), str) else None
        elif installed_on_host:
            status = "disabled"
            remedy = "Enable this plugin for this bot."
        else:
            status = "not_installed"
            remedy = "Review permissions and install the plugin."
        if status == "ready" and not enabled_for_bot and binding is not None:
            status = "disabled" if installed_on_host else status
            remedy = remedy or "Enable this plugin for this bot."
    public = public_catalog_item(item, harness=harness)
    public.update(
        {
            "compatible": compatible,
            "installed_on_host": installed_on_host,
            "installed_version": (
                binding.installed_version
                if binding is not None and binding.installed_version
                else health.get("installed_version")
            ),
            "enabled_for_bot": enabled_for_bot,
            "connection_id": binding.connection_id if binding is not None else None,
            "auth_ref": _public_auth_ref(health, binding),
            "host_id": host_id,
            "harness": harness,
            "status": status,
            "remedy": remedy,
            "health": health,
        }
    )
    return public


def _find_binding(
    connections: list[BotPluginConnection],
    *,
    plugin_id: str,
    harness: str,
    host_id: str,
) -> BotPluginConnection | None:
    return next(
        (
            connection
            for connection in connections
            if connection.plugin_id == plugin_id
            and connection.harness == harness
            and connection.host_id == host_id
        ),
        None,
    )


def _validate_auth_ref(item: PluginCatalogItem, supplied: str | None) -> str | None:
    if supplied is not None and supplied != "":
        if not _HOST_REFERENCE_RE.fullmatch(supplied):
            raise HTTPException(
                status_code=400,
                detail=(
                    "Use a host reference (env:VAR or keychain:name), not a literal credential."
                ),
            )
    if item.auth_method == "none":
        if supplied:
            raise HTTPException(
                status_code=400, detail="This plugin does not accept a credential reference."
            )
        return None
    if supplied:
        return supplied
    return item.auth_refs[0] if item.auth_refs else None


def create_plugin_hub_router(
    host_registry: HostRegistry,
    host_store: HostStore,
    bot_store: BotStore,
    plugin_hub_store: PluginHubStore,
    *,
    auth_provider: AuthProvider | None = None,
    health_cache: PluginHealthCache | None = None,
) -> APIRouter:
    """Build the bot plugin hub router, mounted under ``/v1``."""
    router = APIRouter()
    cache = health_cache if health_cache is not None else PluginHealthCache()

    async def _resolve_bot(user_id: str | None, bot_id: str) -> BotRecord:
        bot = await asyncio.to_thread(bot_store.get_bot, user_id, bot_id)
        if bot is None:
            raise HTTPException(status_code=404, detail="bot not found")
        return bot

    async def _resolve_host(
        *,
        user_id: str | None,
        bot: BotRecord,
        host_id: str | None,
        harness: str | None,
    ) -> tuple[HostConnection, str, str]:
        effective_host_id = host_id or bot.default_host_id
        if not effective_host_id:
            raise HTTPException(status_code=400, detail="Choose a host before managing plugins.")
        host = await asyncio.to_thread(
            resolve_host_owner,
            user_id=user_id,
            host_id=effective_host_id,
            host_store=host_store,
        )
        conn = host_registry.get(effective_host_id)
        if conn is None:
            raise host_absent_error(host)
        if CAP_PLUGIN_HUB not in conn.hello.capabilities:
            raise HTTPException(status_code=501, detail="Update the host to manage bot plugins.")
        normalized = normalize_plugin_harness(harness or bot.default_harness)
        if normalized is None or normalized not in KNOWN_RUNTIME_HARNESSES:
            raise HTTPException(status_code=400, detail="Choose a supported runtime.")
        return conn, normalized, host.host_id

    async def _send_action(
        *,
        conn: HostConnection,
        action: str,
        harness: str,
        plugin_id: str | None = None,
        bot_id: str | None = None,
        connection_id: str | None = None,
        auth_ref: str | None = None,
    ) -> dict[str, object]:
        response = await request_host_plugin_hub(
            host_registry=host_registry,
            host_conn=conn,
            action=action,
            harness=harness,
            plugin_id=plugin_id,
            bot_id=bot_id,
            connection_id=connection_id,
            auth_ref=auth_ref,
        )
        if response.status != "ok":
            raise HTTPException(
                status_code=502,
                detail=response.error or "host plugin operation failed",
            )
        return response.result or {}

    async def _health_for(
        *,
        conn: HostConnection,
        bot: BotRecord,
        harness: str,
        item: PluginCatalogItem,
        binding: BotPluginConnection | None,
        refresh: bool,
    ) -> dict[str, object]:
        if not item.supports(harness):
            return {
                "status": "incompatible",
                "error": f"{item.name} does not support {harness}.",
                "remedy": f"Use one of: {', '.join(item.supported_harnesses)}.",
                "checked_at": int(time.time()),
            }
        connection_id = binding.connection_id if binding is not None else None
        auth_ref = binding.auth_ref if binding is not None else None
        if not refresh:
            cached = cache.get(
                conn=conn,
                bot_id=bot.id,
                harness=harness,
                plugin_id=item.id,
                connection_id=connection_id,
                auth_ref=auth_ref,
            )
            if cached is not None:
                return cached
        result = await _send_action(
            conn=conn,
            action="probe",
            harness=harness,
            plugin_id=item.id,
            bot_id=bot.id,
            connection_id=connection_id,
            auth_ref=auth_ref,
        )
        raw_health = result.get("health")
        raw: dict[str, object] = (
            {str(key): value for key, value in raw_health.items()}
            if isinstance(raw_health, dict)
            else {str(key): value for key, value in result.items()}
        )
        health: dict[str, object] = (
            raw
            if isinstance(raw.get("status"), str)
            else {
                "status": "failed",
                "error": "Host returned an incomplete plugin health reply.",
                "remedy": "Refresh and check the host log.",
            }
        )
        cache.set(
            conn=conn,
            bot_id=bot.id,
            harness=harness,
            plugin_id=item.id,
            connection_id=connection_id,
            auth_ref=auth_ref,
            health=health,
        )
        return health

    @router.get("/bots/{bot_id}/plugins")
    async def list_bot_plugins(
        request: Request,
        bot_id: str,
        host_id: str | None = Query(default=None),
        harness: str | None = Query(default=None),
        query: str | None = Query(default=None, max_length=128),
        refresh: bool = Query(default=False),
    ) -> dict[str, object]:
        user_id = require_user(request, auth_provider)
        bot = await _resolve_bot(user_id, bot_id)
        conn, runtime, resolved_host_id = await _resolve_host(
            user_id=user_id, bot=bot, host_id=host_id, harness=harness
        )

        async def _load_for_user() -> dict[str, object]:
            list_result = await _send_action(
                conn=conn, action="list", harness=runtime, bot_id=bot.id
            )
            raw_installed = list_result.get("installed")
            installed_rows: list[dict[str, object]] = (
                [
                    {str(key): value for key, value in row.items()}
                    for row in raw_installed
                    if isinstance(row, dict)
                ]
                if isinstance(raw_installed, list)
                else []
            )
            connections = await asyncio.to_thread(
                plugin_hub_store.list_connections, user_id, bot.id
            )
            bot_connections = [
                connection
                for connection in connections
                if connection.host_id == resolved_host_id and connection.harness == runtime
            ]
            needle = (query or "").strip().casefold()
            rows: list[dict[str, object]] = []
            for item in catalog_items():
                binding = _find_binding(
                    bot_connections,
                    plugin_id=item.id,
                    harness=runtime,
                    host_id=resolved_host_id,
                )
                health = await _health_for(
                    conn=conn,
                    bot=bot,
                    harness=runtime,
                    item=item,
                    binding=binding,
                    refresh=refresh,
                )
                row = _public_connection(
                    item,
                    harness=runtime,
                    host_id=resolved_host_id,
                    installed_rows=installed_rows,
                    binding=binding,
                    health=health,
                    host_supported=True,
                )
                if needle and needle not in json.dumps(row).casefold():
                    continue
                rows.append(row)
            return {
                "bot_id": bot.id,
                "host_id": resolved_host_id,
                "harness": runtime,
                "catalog": rows,
                "installed": installed_rows,
                "connections": [connection.model_dump() for connection in bot_connections],
            }

        return await _load_for_user()

    @router.post("/bots/{bot_id}/plugins/{plugin_id}/install")
    async def install_bot_plugin(
        request: Request,
        bot_id: str,
        plugin_id: str,
        body: PluginInstallRequest,
    ) -> dict[str, object]:
        user_id = require_user(request, auth_provider)
        bot = await _resolve_bot(user_id, bot_id)
        item = catalog_item(plugin_id)
        if item is None:
            raise HTTPException(status_code=404, detail="plugin not found")
        conn, runtime, resolved_host_id = await _resolve_host(
            user_id=user_id, bot=bot, host_id=body.host_id, harness=body.harness
        )
        if not item.supports(runtime):
            raise HTTPException(
                status_code=422,
                detail=(
                    f"{item.name} does not support {runtime}; "
                    f"use one of: {', '.join(item.supported_harnesses)}."
                ),
            )
        if item.permissions and not body.confirm_permissions:
            raise HTTPException(
                status_code=400,
                detail="Review and confirm requested permissions before installing.",
            )
        auth_ref = _validate_auth_ref(item, body.auth_ref)
        connections = await asyncio.to_thread(plugin_hub_store.list_connections, user_id, bot.id)
        existing = _find_binding(
            connections, plugin_id=item.id, harness=runtime, host_id=resolved_host_id
        )
        connection_id = (
            existing.connection_id if existing is not None else f"pc_{secrets.token_hex(16)}"
        )
        if body.connection_id:
            if existing is None or body.connection_id != existing.connection_id:
                raise HTTPException(
                    status_code=403,
                    detail="That connection belongs to another bot or does not exist.",
                )
        result = await _send_action(
            conn=conn,
            action="install",
            harness=runtime,
            plugin_id=item.id,
            bot_id=bot.id,
            connection_id=connection_id,
            auth_ref=auth_ref,
        )
        status = result.get("status")
        if status not in ("ok", "already_installed"):
            code = {
                "unsupported": 501,
                "incompatible": 422,
                "needs_sign_in": 409,
                "forbidden": 403,
                "failed": 502,
            }.get(str(status), 502)
            detail = result.get("error") or "plugin installation failed"
            if isinstance(result.get("remedy"), str):
                detail = f"{detail} {result['remedy']}"
            raise HTTPException(status_code=code, detail=detail)
        plugin_meta = result.get("plugin") if isinstance(result.get("plugin"), dict) else {}
        installed_version = (
            plugin_meta.get("version")
            if isinstance(plugin_meta.get("version"), str)
            else item.version
        )
        binding = BotPluginConnection(
            connection_id=connection_id,
            plugin_id=item.id,
            harness=runtime,
            host_id=resolved_host_id,
            auth_ref=auth_ref,
            enabled_for_bot=True,
            installed_version=installed_version,
            created_at=existing.created_at if existing is not None else int(time.time()),
            updated_at=int(time.time()),
        )
        await asyncio.to_thread(plugin_hub_store.upsert_connection, user_id, bot.id, binding)
        health = result.get("health") if isinstance(result.get("health"), dict) else None
        if health is not None:
            cache.set(
                conn=conn,
                bot_id=bot.id,
                harness=runtime,
                plugin_id=item.id,
                connection_id=connection_id,
                auth_ref=auth_ref,
                health=health,
            )
        else:
            health = await _health_for(
                conn=conn,
                bot=bot,
                harness=runtime,
                item=item,
                binding=binding,
                refresh=True,
            )
        row = _public_connection(
            item,
            harness=runtime,
            host_id=resolved_host_id,
            installed_rows=[],
            binding=binding,
            health=health,
            host_supported=True,
        )
        row["operation_status"] = status
        return {"plugin": row}

    @router.post("/bots/{bot_id}/plugins/{plugin_id}/enable")
    async def enable_bot_plugin(
        request: Request,
        bot_id: str,
        plugin_id: str,
        body: PluginActionRequest,
    ) -> dict[str, object]:
        return await _set_bot_plugin_enabled(request, bot_id, plugin_id, body, True)

    @router.post("/bots/{bot_id}/plugins/{plugin_id}/disable")
    async def disable_bot_plugin(
        request: Request,
        bot_id: str,
        plugin_id: str,
        body: PluginActionRequest,
    ) -> dict[str, object]:
        return await _set_bot_plugin_enabled(request, bot_id, plugin_id, body, False)

    async def _set_bot_plugin_enabled(
        request: Request,
        bot_id: str,
        plugin_id: str,
        body: PluginActionRequest,
        enabled: bool,
    ) -> dict[str, object]:
        user_id = require_user(request, auth_provider)
        bot = await _resolve_bot(user_id, bot_id)
        item = catalog_item(plugin_id)
        if item is None:
            raise HTTPException(status_code=404, detail="plugin not found")
        conn, runtime, resolved_host_id = await _resolve_host(
            user_id=user_id, bot=bot, host_id=body.host_id, harness=body.harness
        )
        connections = await asyncio.to_thread(plugin_hub_store.list_connections, user_id, bot.id)
        binding = _find_binding(
            connections, plugin_id=item.id, harness=runtime, host_id=resolved_host_id
        )
        if binding is None:
            raise HTTPException(
                status_code=404, detail="Install the plugin for this bot before toggling it."
            )
        host_result = await _send_action(
            conn=conn,
            action="enable" if enabled else "disable",
            harness=runtime,
            plugin_id=item.id,
            bot_id=bot.id,
            connection_id=binding.connection_id,
            auth_ref=binding.auth_ref,
        )
        if host_result.get("status") != "ok":
            code = 403 if host_result.get("status") == "forbidden" else 502
            raise HTTPException(
                status_code=code,
                detail=str(host_result.get("error") or "host plugin activation failed"),
            )
        updated = await asyncio.to_thread(
            plugin_hub_store.set_enabled,
            user_id,
            bot.id,
            plugin_id=item.id,
            harness=runtime,
            host_id=resolved_host_id,
            enabled=enabled,
        )
        if updated is None:
            raise HTTPException(status_code=404, detail="Install the plugin for this bot first.")
        host_health = host_result.get("health")
        if isinstance(host_health, dict):
            health = {str(key): value for key, value in host_health.items()}
            cache.set(
                conn=conn,
                bot_id=bot.id,
                harness=runtime,
                plugin_id=item.id,
                connection_id=binding.connection_id,
                auth_ref=binding.auth_ref,
                health=health,
            )
        else:
            health = await _health_for(
                conn=conn,
                bot=bot,
                harness=runtime,
                item=item,
                binding=updated,
                refresh=True,
            )
        row = _public_connection(
            item,
            harness=runtime,
            host_id=resolved_host_id,
            installed_rows=[],
            binding=updated,
            health=health,
            host_supported=True,
        )
        return {"plugin": row}

    @router.post("/bots/{bot_id}/plugins/{plugin_id}/upgrade")
    async def upgrade_bot_plugin(
        request: Request,
        bot_id: str,
        plugin_id: str,
        body: PluginUpgradeRequest,
    ) -> dict[str, object]:
        user_id = require_user(request, auth_provider)
        bot = await _resolve_bot(user_id, bot_id)
        item = catalog_item(plugin_id)
        if item is None:
            raise HTTPException(status_code=404, detail="plugin not found")
        conn, runtime, resolved_host_id = await _resolve_host(
            user_id=user_id, bot=bot, host_id=body.host_id, harness=body.harness
        )
        if item.permissions and not body.confirm_permissions:
            raise HTTPException(
                status_code=400,
                detail="Review and confirm requested permissions before upgrading.",
            )
        connections = await asyncio.to_thread(plugin_hub_store.list_connections, user_id, bot.id)
        binding = _find_binding(
            connections, plugin_id=item.id, harness=runtime, host_id=resolved_host_id
        )
        if binding is None:
            raise HTTPException(status_code=404, detail="Install the plugin for this bot first.")
        result = await _send_action(
            conn=conn,
            action="upgrade",
            harness=runtime,
            plugin_id=item.id,
            bot_id=bot.id,
            connection_id=binding.connection_id,
            auth_ref=binding.auth_ref,
        )
        status = result.get("status")
        if status != "ok":
            code = {
                "unsupported": 501,
                "incompatible": 422,
                "needs_sign_in": 409,
                "forbidden": 403,
                "failed": 502,
            }.get(str(status), 502)
            detail = result.get("error") or "plugin upgrade failed"
            if result.get("rolled_back") is True:
                detail = f"{detail} Previous configuration was restored."
            elif isinstance(result.get("remedy"), str):
                detail = f"{detail} {result['remedy']}"
            raise HTTPException(status_code=code, detail=detail)
        plugin_meta = result.get("plugin") if isinstance(result.get("plugin"), dict) else {}
        version = plugin_meta.get("version")
        updated_binding = binding.model_copy(
            update={
                "installed_version": version if isinstance(version, str) else item.version,
                "updated_at": int(time.time()),
            }
        )
        await asyncio.to_thread(
            plugin_hub_store.upsert_connection, user_id, bot.id, updated_binding
        )
        health = result.get("health") if isinstance(result.get("health"), dict) else None
        if health is not None:
            cache.set(
                conn=conn,
                bot_id=bot.id,
                harness=runtime,
                plugin_id=item.id,
                connection_id=binding.connection_id,
                auth_ref=binding.auth_ref,
                health=health,
            )
        else:
            health = await _health_for(
                conn=conn,
                bot=bot,
                harness=runtime,
                item=item,
                binding=updated_binding,
                refresh=True,
            )
        row = _public_connection(
            item,
            harness=runtime,
            host_id=resolved_host_id,
            installed_rows=[],
            binding=updated_binding,
            health=health,
            host_supported=True,
        )
        row["previous_version"] = result.get("previous_version")
        return {"plugin": row}

    @router.post("/bots/{bot_id}/plugins/{plugin_id}/probe")
    async def probe_bot_plugin(
        request: Request,
        bot_id: str,
        plugin_id: str,
        body: PluginActionRequest,
    ) -> dict[str, object]:
        user_id = require_user(request, auth_provider)
        bot = await _resolve_bot(user_id, bot_id)
        item = catalog_item(plugin_id)
        if item is None:
            raise HTTPException(status_code=404, detail="plugin not found")
        conn, runtime, resolved_host_id = await _resolve_host(
            user_id=user_id, bot=bot, host_id=body.host_id, harness=body.harness
        )
        connections = await asyncio.to_thread(plugin_hub_store.list_connections, user_id, bot.id)
        binding = _find_binding(
            connections, plugin_id=item.id, harness=runtime, host_id=resolved_host_id
        )
        health = await _health_for(
            conn=conn,
            bot=bot,
            harness=runtime,
            item=item,
            binding=binding,
            refresh=True,
        )
        row = _public_connection(
            item,
            harness=runtime,
            host_id=resolved_host_id,
            installed_rows=[],
            binding=binding,
            health=health,
            host_supported=True,
        )
        return {"plugin": row}

    @router.post("/bots/{bot_id}/plugins/{plugin_id}/rollback")
    async def rollback_bot_plugin(
        request: Request,
        bot_id: str,
        plugin_id: str,
        body: PluginActionRequest,
    ) -> dict[str, object]:
        user_id = require_user(request, auth_provider)
        bot = await _resolve_bot(user_id, bot_id)
        item = catalog_item(plugin_id)
        if item is None:
            raise HTTPException(status_code=404, detail="plugin not found")
        conn, runtime, resolved_host_id = await _resolve_host(
            user_id=user_id, bot=bot, host_id=body.host_id, harness=body.harness
        )
        connections = await asyncio.to_thread(plugin_hub_store.list_connections, user_id, bot.id)
        binding = _find_binding(
            connections, plugin_id=item.id, harness=runtime, host_id=resolved_host_id
        )
        if binding is None:
            raise HTTPException(status_code=404, detail="Install the plugin for this bot first.")
        result = await _send_action(
            conn=conn,
            action="rollback",
            harness=runtime,
            plugin_id=item.id,
            bot_id=bot.id,
            connection_id=binding.connection_id,
            auth_ref=binding.auth_ref,
        )
        if result.get("status") != "ok":
            raise HTTPException(
                status_code=502,
                detail=str(result.get("error") or "plugin rollback failed"),
            )
        health = result.get("health") if isinstance(result.get("health"), dict) else None
        if health is not None:
            cache.set(
                conn=conn,
                bot_id=bot.id,
                harness=runtime,
                plugin_id=item.id,
                connection_id=binding.connection_id,
                auth_ref=binding.auth_ref,
                health=health,
            )
        else:
            health = await _health_for(
                conn=conn,
                bot=bot,
                harness=runtime,
                item=item,
                binding=binding,
                refresh=True,
            )
        row = _public_connection(
            item,
            harness=runtime,
            host_id=resolved_host_id,
            installed_rows=[],
            binding=binding,
            health=health,
            host_supported=True,
        )
        return {"plugin": row, "restored_version": result.get("restored_version")}

    return router
