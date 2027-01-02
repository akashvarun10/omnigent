"""Per-harness plugin adapters executed on the host.

Adapters only touch the host user's harness configuration, resolve credentials
through existing ``env:`` / ``keychain:`` references, and never return secret
values. Mutating operations snapshot only the affected plugin slice and restore
it on failure or an explicit, conflict-checked rollback.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from omnigent.onboarding.provider_config import resolve_secret
from omnigent.plugin_hub.catalog import (
    PluginCatalogItem,
    catalog_item,
    normalize_plugin_harness,
)
from omnigent.plugin_hub.host_state import (
    PluginConfigError,
    empty_state,
    read_config_json,
    read_manifest_json,
    read_state,
    write_json,
    write_state,
)
from omnigent.plugin_hub.host_state import (
    backup_dir as _backup_dir_path,
)

_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SUPPORTED_ACTIONS = frozenset(
    {"list", "probe", "install", "enable", "disable", "upgrade", "rollback"}
)
# Host operations run in worker threads; serialize mutations so state/config
# snapshots cannot interleave across bots.
_HOST_MUTATION_LOCK = threading.RLock()


class _RollbackConflict(ValueError):
    """Current host state changed after the snapshot; refuse to overwrite it."""


def redact_diagnostics(text: str, secrets: tuple[str, ...] = ()) -> str:
    """Remove known secret values and common credential-shaped diagnostics."""
    redacted = text
    for secret in secrets:
        if secret:
            redacted = redacted.replace(secret, "[redacted]")
    redacted = re.sub(
        r"(?i)\b(?:token|secret|password|api[_-]?key)\s*[:=]\s*\S+",
        "[redacted]",
        redacted,
    )
    return redacted[:1000]


def _safe_error(exc: BaseException, secrets: tuple[str, ...] = ()) -> str:
    return redact_diagnostics(str(exc) or type(exc).__name__, secrets)


def _resolve_auth(
    item: PluginCatalogItem, auth_ref: str | None
) -> tuple[str | None, dict[str, object], tuple[str, ...]]:
    """Resolve a host reference without returning the secret value."""
    ref = auth_ref or (item.auth_refs[0] if item.auth_refs else None)
    if item.auth_method == "none":
        return ref, {"state": "not_required", "ref": None, "expires_at": None}, ()
    if not ref:
        return None, {"state": "missing", "ref": None, "expires_at": None}, ()
    secrets: list[str] = []
    try:
        value = resolve_secret(ref)
        secrets.append(value)
    except Exception:  # noqa: BLE001 — missing/revoked reference is an expected state
        return ref, {"state": "missing", "ref": ref, "expires_at": None}, ()
    if not value or not value.strip():
        return ref, {"state": "missing", "ref": ref, "expires_at": None}, tuple(secrets)
    expires_at = _jwt_expiry(value)
    now = time.time()
    if expires_at is not None and expires_at <= now:
        return ref, {"state": "revoked", "ref": ref, "expires_at": expires_at}, tuple(secrets)
    return ref, {"state": "valid", "ref": ref, "expires_at": expires_at}, tuple(secrets)


def _jwt_expiry(value: str) -> int | None:
    parts = value.split(".")
    if len(parts) != 3:
        return None
    try:
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
    except (ValueError, UnicodeError, json.JSONDecodeError):
        return None
    exp = decoded.get("exp") if isinstance(decoded, dict) else None
    return exp if isinstance(exp, int) else None


def _binary_present(binary: str) -> bool:
    return shutil.which(binary) is not None


def _required_binaries(item: PluginCatalogItem, harness: str) -> list[str]:
    return list(item.binaries_for(harness))


def _missing_binaries(item: PluginCatalogItem, harness: str) -> list[str]:
    return [binary for binary in _required_binaries(item, harness) if not _binary_present(binary)]


def _remedy_for_missing_binaries(missing: list[str], harness: str) -> str:
    binaries = ", ".join(repr(binary) for binary in missing)
    return f"Install the {harness} CLI so {binaries} is on PATH, then retry."


def _installation_key(harness: str, plugin_id: str) -> str:
    return f"{harness}:{plugin_id}"


def _binding_key(bot_id: str, harness: str, plugin_id: str) -> str:
    return f"{bot_id}:{harness}:{plugin_id}"


def _check_connection(
    state: dict[str, Any], *, connection_id: str | None, bot_id: str
) -> str | None:
    if not connection_id:
        return None
    existing = state["connections"].get(connection_id)
    if isinstance(existing, dict) and existing.get("bot_id") != bot_id:
        return "This connection belongs to another bot."
    return None


def _connection_from_state(
    state: dict[str, Any], *, bot_id: str | None, harness: str, plugin_id: str
) -> dict[str, Any] | None:
    if not bot_id:
        return None
    binding = state["bindings"].get(_binding_key(bot_id, harness, plugin_id))
    if not isinstance(binding, dict):
        return None
    connection_id = binding.get("connection_id")
    connection = state["connections"].get(connection_id)
    return connection if isinstance(connection, dict) else None


def _installation_from_state(
    state: dict[str, Any], *, harness: str, plugin_id: str
) -> dict[str, Any] | None:
    installation = state["installations"].get(_installation_key(harness, plugin_id))
    return installation if isinstance(installation, dict) else None


def _record_connection(
    state: dict[str, Any],
    *,
    bot_id: str,
    harness: str,
    plugin_id: str,
    connection_id: str,
    auth_ref: str | None,
    enabled: bool,
) -> None:
    state["connections"][connection_id] = {
        "connection_id": connection_id,
        "bot_id": bot_id,
        "harness": harness,
        "plugin_id": plugin_id,
        "auth_ref": auth_ref,
        "private": True,
        "enabled": enabled,
    }
    state["bindings"][_binding_key(bot_id, harness, plugin_id)] = {
        "connection_id": connection_id,
        "auth_ref": auth_ref,
    }


def _record_installation(
    state: dict[str, Any],
    item: PluginCatalogItem,
    *,
    harness: str,
    target: Path,
    version: str,
    key: str | None,
    global_enabled_before: bool,
) -> dict[str, object]:
    record: dict[str, object] = {
        "harness": harness,
        "plugin_id": item.id,
        "name": item.name,
        "marketplace": item.marketplace,
        "version": version,
        "target": str(target),
        "key": key,
        "global_enabled_before": bool(global_enabled_before),
    }
    state["installations"][_installation_key(harness, item.id)] = record
    return record


def _tree_digest(path: Path | None) -> str | None:
    if path is None or not path.is_dir():
        return None
    digest = hashlib.sha256()
    for file_path in sorted(path.rglob("*")):
        if not file_path.is_file() or file_path.is_symlink():
            continue
        relative = file_path.relative_to(path).as_posix()
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(file_path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _copy_tree(source: Path, target: Path) -> None:
    shutil.copytree(source, target, dirs_exist_ok=True)


@dataclass
class _OperationBackup:
    directory: Path
    harness: str
    plugin_id: str
    target_dir: Path
    had_target_dir: bool
    previous_slice: dict[str, object]
    previous_installation: dict[str, Any] | None
    previous_version: str | None
    post_slice: dict[str, object] | None = None
    post_target_digest: str | None = None
    post_installation: dict[str, Any] | None = None


def _private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o700)


def _snapshot_target(directory: Path, target: Path) -> bool:
    _private_dir(directory)
    if not target.is_dir():
        return False
    plugin_copy = directory / "plugin"
    if plugin_copy.exists():
        shutil.rmtree(plugin_copy)
    _copy_tree(target, plugin_copy)
    return True


def _backup_meta(backup: _OperationBackup) -> dict[str, object]:
    return {
        "harness": backup.harness,
        "plugin_id": backup.plugin_id,
        "target_dir": str(backup.target_dir),
        "had_target_dir": backup.had_target_dir,
        "previous_slice": backup.previous_slice,
        "previous_installation": backup.previous_installation,
        "previous_version": backup.previous_version,
        "post_slice": backup.post_slice,
        "post_target_digest": backup.post_target_digest,
        "post_installation": backup.post_installation,
    }


def _save_backup(backup: _OperationBackup) -> None:
    _private_dir(backup.directory)
    write_json(backup.directory / "backup.json", _backup_meta(backup))


def _load_backup(harness: str, plugin_id: str, bot_id: str) -> _OperationBackup | None:
    for part in (harness, plugin_id, bot_id):
        if not _SAFE_COMPONENT.fullmatch(part):
            raise PluginConfigError("Invalid plugin backup coordinate.")
    directory = _backup_dir_path(harness, plugin_id, bot_id)
    if not (directory / "backup.json").is_file():
        return None
    try:
        meta = read_config_json(directory / "backup.json", label="plugin backup")
    except PluginConfigError:
        return None
    target_raw = meta.get("target_dir")
    if not isinstance(target_raw, str) or not target_raw:
        return None
    previous_slice = meta.get("previous_slice")
    post_slice = meta.get("post_slice")
    previous_installation = meta.get("previous_installation")
    post_installation = meta.get("post_installation")
    target = Path(target_raw)
    return _OperationBackup(
        directory=directory,
        harness=harness,
        plugin_id=plugin_id,
        target_dir=target,
        had_target_dir=bool(meta.get("had_target_dir")),
        previous_slice=previous_slice if isinstance(previous_slice, dict) else {},
        previous_installation=previous_installation
        if isinstance(previous_installation, dict)
        else None,
        previous_version=meta.get("previous_version")
        if isinstance(meta.get("previous_version"), str)
        else None,
        post_slice=post_slice if isinstance(post_slice, dict) else None,
        post_target_digest=meta.get("post_target_digest")
        if isinstance(meta.get("post_target_digest"), str)
        else None,
        post_installation=post_installation if isinstance(post_installation, dict) else None,
    )


class PluginAdapter(Protocol):
    """Contract implemented by each runtime's plugin adapter."""

    harness: str
    supported_operations: frozenset[str]

    def discover(self) -> list[dict[str, object]]: ...

    def probe(
        self,
        item: PluginCatalogItem,
        *,
        bot_id: str | None,
        connection_id: str | None,
        auth_ref: str | None,
    ) -> dict[str, object]: ...

    def install(
        self,
        item: PluginCatalogItem,
        *,
        bot_id: str,
        connection_id: str,
        auth_ref: str | None,
    ) -> dict[str, object]: ...

    def enable(
        self, item: PluginCatalogItem, *, bot_id: str, connection_id: str | None
    ) -> dict[str, object]: ...

    def disable(
        self, item: PluginCatalogItem, *, bot_id: str, connection_id: str | None
    ) -> dict[str, object]: ...

    def upgrade(
        self, item: PluginCatalogItem, *, bot_id: str, connection_id: str | None
    ) -> dict[str, object]: ...

    def rollback(
        self, item: PluginCatalogItem, *, bot_id: str, connection_id: str | None
    ) -> dict[str, object]: ...


class UnsupportedPluginAdapter:
    """Runtime adapter that only exposes inventory and explicit unsupported errors."""

    supported_operations = frozenset({"list"})

    def __init__(self, harness: str) -> None:
        self.harness = harness

    def discover(self) -> list[dict[str, object]]:
        from omnigent.host.plugins import discover_runtime_plugins

        try:
            return discover_runtime_plugins(self.harness)
        except Exception:  # noqa: BLE001 — inventory failures degrade to empty
            return []

    def _unsupported(self, operation: str) -> dict[str, object]:
        return {
            "status": "unsupported",
            "error": f"Plugin {operation} is not supported for {self.harness} yet.",
            "remedy": "Install and manage this runtime's plugins with its own CLI.",
        }

    def probe(self, item, *, bot_id, connection_id, auth_ref) -> dict[str, object]:
        del item, bot_id, connection_id, auth_ref
        return self._unsupported("health checks")

    def install(self, item, *, bot_id, connection_id, auth_ref) -> dict[str, object]:
        del item, bot_id, connection_id, auth_ref
        return self._unsupported("installation")

    def enable(self, item, *, bot_id, connection_id) -> dict[str, object]:
        del item, bot_id, connection_id
        return self._unsupported("enable")

    def disable(self, item, *, bot_id, connection_id) -> dict[str, object]:
        del item, bot_id, connection_id
        return self._unsupported("disable")

    def upgrade(self, item, *, bot_id, connection_id) -> dict[str, object]:
        del item, bot_id, connection_id
        return self._unsupported("upgrade")

    def rollback(self, item, *, bot_id, connection_id) -> dict[str, object]:
        del item, bot_id, connection_id
        return self._unsupported("rollback")


class _BaseHarnessAdapter:
    """Shared credential, backup and health behavior for supported runtimes."""

    harness: str
    supported_operations = _SUPPORTED_ACTIONS

    # ── runtime hooks ────────────────────────────────────────────
    def _validate_harness_config(self) -> None:
        raise NotImplementedError

    def _validate_plugin_config(self, item: PluginCatalogItem) -> None:
        del item
        self._validate_harness_config()

    def _target_dir(self, item: PluginCatalogItem) -> Path:
        raise NotImplementedError

    def _library_key(self, item: PluginCatalogItem) -> str | None:  # noqa: ARG002
        return None

    def _installed_target(self, item: PluginCatalogItem) -> Path | None:
        raise NotImplementedError

    def _installed_version(self, item: PluginCatalogItem) -> str | None:
        target = self._installed_target(item)
        if target is None:
            return None
        manifest = read_manifest_json(target / "package.json")
        version = manifest.get("version")
        return version if isinstance(version, str) else item.version

    def _enabled(self, item: PluginCatalogItem) -> bool:
        del item
        return False

    def _capture_slice(self, item: PluginCatalogItem) -> dict[str, object]:
        del item
        return {}

    def _restore_slice(
        self,
        item: PluginCatalogItem,
        previous: dict[str, object],
        *,
        verify_current: dict[str, object] | None = None,
    ) -> None:
        del item, previous, verify_current

    def _register_installed(self, item: PluginCatalogItem, target: Path) -> None:
        raise NotImplementedError

    def _install_files(self, item: PluginCatalogItem) -> None:
        bundle = item.bundle_path()
        if bundle is None or not bundle.is_dir():
            raise FileNotFoundError("bundled plugin source is missing")
        target = self._target_dir(item)
        target.parent.mkdir(parents=True, exist_ok=True)
        staging = target.parent / f".{target.name}.staging-{os.getpid()}"
        if staging.exists():
            shutil.rmtree(staging)
        _copy_tree(bundle, staging)
        try:
            if target.exists():
                shutil.rmtree(target)
            os.replace(staging, target)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        self._register_installed(item, target)

    # ── discovery and probes ────────────────────────────────────
    def discover(self) -> list[dict[str, object]]:
        from omnigent.host.plugins import discover_runtime_plugins

        self._validate_harness_config()
        return discover_runtime_plugins(self.harness)

    def _plugin_metadata(
        self, item: PluginCatalogItem, *, installed: bool, enabled: bool
    ) -> dict[str, object]:
        bundle = item.bundle_path()
        return {
            "id": item.id,
            "name": item.name,
            "version": item.version if installed else None,
            "source": item.source,
            "marketplace": item.marketplace,
            "harness": self.harness,
            "installed": installed,
            "enabled": enabled,
            "description": item.description,
            "bundled": bool(bundle and bundle.is_dir()),
        }

    def _probe_health(
        self,
        item: PluginCatalogItem,
        *,
        bot_id: str | None,
        connection_id: str | None,
        auth_ref: str | None,
    ) -> dict[str, object]:
        self._validate_plugin_config(item)
        state = read_state()
        bound: dict[str, Any] | None = None
        if bot_id:
            conflict = _check_connection(state, connection_id=connection_id, bot_id=bot_id)
            if conflict:
                return {
                    "status": "failed",
                    "error": conflict,
                    "remedy": "Use the bot that owns this connection.",
                    "diagnostics": [],
                }
            bound = _connection_from_state(
                state, bot_id=bot_id, harness=self.harness, plugin_id=item.id
            )
            if bound is not None:
                if connection_id is None:
                    connection_id = str(bound.get("connection_id") or "") or None
                if auth_ref is None and isinstance(bound.get("auth_ref"), str):
                    auth_ref = bound.get("auth_ref")
        installed_version = self._installed_version(item)
        installed = installed_version is not None
        host_enabled = self._enabled(item)
        effective_enabled = (
            bool(bound.get("enabled", False)) if bound is not None else host_enabled
        )
        missing = _missing_binaries(item, self.harness)
        ref, auth, _secrets = _resolve_auth(item, auth_ref)
        base: dict[str, object] = {
            "status": "ready",
            "installed": installed,
            "installed_version": installed_version,
            "enabled": effective_enabled,
            "binary_ok": not missing,
            "missing_binaries": missing,
            "auth": auth,
            "checked_at": int(time.time()),
            "diagnostics": [],
        }
        if not item.supports(self.harness):
            return {
                **base,
                "status": "incompatible",
                "error": f"{item.name} does not support {self.harness}.",
                "remedy": f"Use one of: {', '.join(item.supported_harnesses)}.",
            }
        if missing:
            return {
                **base,
                "status": "failed",
                "error": f"Missing required binary: {', '.join(missing)}.",
                "remedy": _remedy_for_missing_binaries(missing, self.harness),
            }
        if auth["state"] in ("missing", "revoked"):
            return {
                **base,
                "status": "needs_sign_in",
                "error": "The plugin credential reference is missing or expired.",
                "remedy": f"Provide {ref or item.auth_refs[0]} on the host and refresh.",
            }
        if not installed:
            return {
                **base,
                "status": "not_installed",
                "error": "Plugin is not installed on this host.",
                "remedy": "Review permissions and install the plugin.",
            }
        if not effective_enabled:
            return {
                **base,
                "status": "disabled",
                "error": "Plugin is not enabled for this bot.",
                "remedy": "Enable the plugin for this bot.",
            }
        return base

    def probe(self, item, *, bot_id, connection_id, auth_ref) -> dict[str, object]:
        try:
            return self._probe_health(
                item, bot_id=bot_id, connection_id=connection_id, auth_ref=auth_ref
            )
        except PluginConfigError as exc:
            return {
                "status": "failed",
                "error": str(exc),
                "remedy": "Fix or remove the existing invalid settings file, then retry.",
                "diagnostics": [],
            }
        except Exception as exc:  # noqa: BLE001 — probe faults become a failed state
            return {
                "status": "failed",
                "error": redact_diagnostics(type(exc).__name__),
                "remedy": "Check the host log and retry the capability check.",
                "diagnostics": [],
            }

    def _mutation_preflight(
        self,
        item: PluginCatalogItem,
        *,
        bot_id: str,
        connection_id: str,
        auth_ref: str | None,
        require_installed: bool = False,
    ) -> tuple[str | None, dict[str, object] | None]:
        if not item.supports(self.harness):
            return None, {
                "status": "incompatible",
                "error": f"{item.name} does not support {self.harness}.",
                "remedy": f"Use one of: {', '.join(item.supported_harnesses)}.",
            }
        bundle = item.bundle_path()
        if bundle is None or not bundle.is_dir():
            return None, {
                "status": "failed",
                "error": "The bundled plugin files are unavailable on this host.",
                "remedy": "Update Omnigent on the host and retry.",
            }
        self._validate_plugin_config(item)
        state = read_state()
        conflict = _check_connection(state, connection_id=connection_id, bot_id=bot_id)
        if conflict:
            return None, {
                "status": "forbidden",
                "error": conflict,
                "remedy": "Use the bot that owns this connection.",
            }
        if auth_ref is None:
            bound = _connection_from_state(
                state, bot_id=bot_id, harness=self.harness, plugin_id=item.id
            )
            if bound is not None and isinstance(bound.get("auth_ref"), str):
                auth_ref = bound.get("auth_ref")
        installed = self._installed_version(item) is not None
        if require_installed and not installed:
            return None, {
                "status": "failed",
                "error": "Plugin is not installed on this host.",
                "remedy": "Install the plugin first.",
            }
        missing = _missing_binaries(item, self.harness)
        if missing:
            return None, {
                "status": "failed",
                "error": f"Missing required binary: {', '.join(missing)}.",
                "remedy": _remedy_for_missing_binaries(missing, self.harness),
            }
        ref, auth, _secrets = _resolve_auth(item, auth_ref)
        if auth["state"] in ("missing", "revoked"):
            return None, {
                "status": "needs_sign_in",
                "error": "The plugin credential reference is missing or expired.",
                "remedy": f"Provide {ref or item.auth_refs[0]} on the host and retry.",
            }
        return ref, None

    # ── backups and restoration ─────────────────────────────────
    def _snapshot_operation(
        self,
        item: PluginCatalogItem,
        *,
        bot_id: str,
        target: Path,
        previous_version: str | None,
    ) -> _OperationBackup:
        if not _SAFE_COMPONENT.fullmatch(bot_id):
            raise PluginConfigError("Invalid bot id for plugin backup.")
        state = read_state()
        directory = _backup_dir_path(self.harness, item.id, bot_id)
        if directory.exists():
            shutil.rmtree(directory)
        had_target = _snapshot_target(directory, target)
        previous_installation = _installation_from_state(
            state, harness=self.harness, plugin_id=item.id
        )
        return _OperationBackup(
            directory=directory,
            harness=self.harness,
            plugin_id=item.id,
            target_dir=target,
            had_target_dir=had_target,
            previous_slice=self._capture_slice(item),
            previous_installation=dict(previous_installation)
            if previous_installation is not None
            else None,
            previous_version=previous_version,
        )

    def _restore_target(self, backup: _OperationBackup, *, verify: bool) -> None:
        if verify:
            current_digest = _tree_digest(backup.target_dir)
            if current_digest != backup.post_target_digest:
                raise _RollbackConflict(
                    "Plugin files changed after the operation; "
                    "refusing to overwrite later changes."
                )
        if backup.target_dir.exists():
            shutil.rmtree(backup.target_dir)
        if backup.had_target_dir:
            backup.target_dir.parent.mkdir(parents=True, exist_ok=True)
            _copy_tree(backup.directory / "plugin", backup.target_dir)

    def _set_installation_state(
        self, state: dict[str, Any], item: PluginCatalogItem, installation: dict[str, Any] | None
    ) -> None:
        key = _installation_key(self.harness, item.id)
        if installation is None:
            state["installations"].pop(key, None)
        else:
            state["installations"][key] = installation

    def _restore_previous(
        self,
        item: PluginCatalogItem,
        backup: _OperationBackup,
        *,
        verify: bool,
    ) -> None:
        if verify:
            self._restore_slice(item, backup.previous_slice, verify_current=backup.post_slice)
        else:
            self._restore_slice(item, backup.previous_slice)
        self._restore_target(backup, verify=verify)
        state = read_state()
        self._set_installation_state(state, item, backup.previous_installation)
        write_state(state)

    def _record_post_backup(
        self,
        backup: _OperationBackup,
        item: PluginCatalogItem,
        installation: dict[str, object] | None,
    ) -> None:
        backup.post_slice = self._capture_slice(item)
        backup.post_target_digest = _tree_digest(backup.target_dir)
        backup.post_installation = dict(installation) if installation is not None else None
        _save_backup(backup)

    def _failure_result(
        self,
        exc: BaseException,
        *,
        secrets: tuple[str, ...] = (),
        rolled_back: bool = True,
    ) -> dict[str, object]:
        return {
            "status": "failed",
            "error": _safe_error(exc, secrets),
            "remedy": "The previous plugin configuration was restored.",
            "rolled_back": rolled_back,
        }

    # ── lifecycle operations ────────────────────────────────────
    def install(self, item, *, bot_id, connection_id, auth_ref) -> dict[str, object]:
        state = read_state()
        existing_binding = _connection_from_state(
            state, bot_id=bot_id, harness=self.harness, plugin_id=item.id
        )
        if existing_binding is not None:
            bound_id = str(existing_binding.get("connection_id") or "")
            if connection_id and bound_id and connection_id != bound_id:
                return {
                    "status": "failed",
                    "error": "This bot already has a connection for this plugin.",
                    "remedy": "Use the existing connection or disable it before reconnecting.",
                }
            health = self.probe(
                item,
                bot_id=bot_id,
                connection_id=bound_id or connection_id,
                auth_ref=auth_ref
                or (
                    existing_binding.get("auth_ref")
                    if isinstance(existing_binding.get("auth_ref"), str)
                    else None
                ),
            )
            return {
                "status": "already_installed",
                "plugin": self._plugin_metadata(
                    item,
                    installed=self._installed_version(item) is not None,
                    enabled=bool(existing_binding.get("enabled", False)),
                ),
                "health": health,
                "connection_id": bound_id or connection_id,
            }
        ref, failure = self._mutation_preflight(
            item,
            bot_id=bot_id,
            connection_id=connection_id,
            auth_ref=auth_ref,
        )
        if failure is not None:
            return failure
        assert ref is not None or item.auth_method == "none"
        target = self._target_dir(item)
        installed_before = self._installed_version(item) is not None
        global_enabled_before = self._enabled(item) if installed_before else False
        if installed_before:
            existing_target = self._installed_target(item) or target
            state = read_state()
            conflict = _check_connection(state, connection_id=connection_id, bot_id=bot_id)
            if conflict:
                return {"status": "forbidden", "error": conflict}
            installation = _record_installation(
                state,
                item,
                harness=self.harness,
                target=existing_target,
                version=self._installed_version(item) or item.version,
                key=self._library_key(item),
                global_enabled_before=global_enabled_before,
            )
            _record_connection(
                state,
                bot_id=bot_id,
                harness=self.harness,
                plugin_id=item.id,
                connection_id=connection_id,
                auth_ref=ref,
                enabled=True,
            )
            write_state(state)
            health = self.probe(item, bot_id=bot_id, connection_id=connection_id, auth_ref=ref)
            return {
                "status": "already_installed",
                "plugin": self._plugin_metadata(
                    item,
                    installed=True,
                    enabled=bool(installation.get("global_enabled_before", False)),
                ),
                "health": health,
                "connection_id": connection_id,
            }

        backup = self._snapshot_operation(
            item, bot_id=bot_id, target=target, previous_version=None
        )
        secrets: tuple[str, ...] = ()
        if ref:
            try:
                secrets = (resolve_secret(ref),)
            except Exception:  # noqa: BLE001 — only used to redact diagnostics
                secrets = ()
        try:
            self._install_files(item)
            state = read_state()
            installation = _record_installation(
                state,
                item,
                harness=self.harness,
                target=target,
                version=item.version,
                key=self._library_key(item),
                global_enabled_before=global_enabled_before,
            )
            _record_connection(
                state,
                bot_id=bot_id,
                harness=self.harness,
                plugin_id=item.id,
                connection_id=connection_id,
                auth_ref=ref,
                enabled=True,
            )
            write_state(state)
        except Exception as exc:  # noqa: BLE001 — restore backup on any mutation fault
            with contextlib.suppress(Exception):
                self._restore_previous(item, backup, verify=False)
            return self._failure_result(exc, secrets=secrets)
        self._record_post_backup(backup, item, installation)
        health = self.probe(item, bot_id=bot_id, connection_id=connection_id, auth_ref=ref)
        return {
            "status": "ok",
            "connection_id": connection_id,
            "plugin": self._plugin_metadata(item, installed=True, enabled=True),
            "health": health,
            "previous_version": None,
        }

    def enable(self, item, *, bot_id, connection_id) -> dict[str, object]:
        state = read_state()
        conflict = _check_connection(state, connection_id=connection_id, bot_id=bot_id)
        if conflict:
            return {"status": "forbidden", "error": conflict}
        self._validate_plugin_config(item)
        connection = state["connections"].get(connection_id) if connection_id else None
        if (
            not isinstance(connection, dict)
            or connection.get("bot_id") != bot_id
            or connection.get("harness") != self.harness
            or connection.get("plugin_id") != item.id
        ):
            return {
                "status": "failed",
                "error": "This bot has no connection for this plugin.",
                "remedy": "Install the plugin for this bot first.",
            }
        if self._installed_version(item) is None:
            return {
                "status": "failed",
                "error": "Plugin is not installed on this host.",
                "remedy": "Install the plugin first.",
            }
        connection["enabled"] = True
        write_state(state)
        health = self.probe(
            item,
            bot_id=bot_id,
            connection_id=connection_id,
            auth_ref=connection.get("auth_ref")
            if isinstance(connection.get("auth_ref"), str)
            else None,
        )
        return {
            "status": "ok",
            "plugin": self._plugin_metadata(item, installed=True, enabled=True),
            "health": health,
        }

    def disable(self, item, *, bot_id, connection_id) -> dict[str, object]:
        state = read_state()
        conflict = _check_connection(state, connection_id=connection_id, bot_id=bot_id)
        if conflict:
            return {"status": "forbidden", "error": conflict}
        self._validate_plugin_config(item)
        connection = state["connections"].get(connection_id) if connection_id else None
        if (
            not isinstance(connection, dict)
            or connection.get("bot_id") != bot_id
            or connection.get("harness") != self.harness
            or connection.get("plugin_id") != item.id
        ):
            return {
                "status": "failed",
                "error": "This bot has no connection for this plugin.",
                "remedy": "Install the plugin for this bot first.",
            }
        connection["enabled"] = False
        write_state(state)
        health = self.probe(
            item,
            bot_id=bot_id,
            connection_id=connection_id,
            auth_ref=connection.get("auth_ref")
            if isinstance(connection.get("auth_ref"), str)
            else None,
        )
        return {
            "status": "ok",
            "plugin": self._plugin_metadata(item, installed=True, enabled=False),
            "health": health,
        }

    def upgrade(self, item, *, bot_id, connection_id) -> dict[str, object]:
        ref, failure = self._mutation_preflight(
            item,
            bot_id=bot_id,
            connection_id=connection_id or "",
            auth_ref=None,
            require_installed=True,
        )
        if failure is not None:
            return failure
        target = self._installed_target(item) or self._target_dir(item)
        previous_version = self._installed_version(item)
        state = read_state()
        previous_installation = _installation_from_state(
            state, harness=self.harness, plugin_id=item.id
        )
        backup = self._snapshot_operation(
            item, bot_id=bot_id, target=target, previous_version=previous_version
        )
        secrets: tuple[str, ...] = ()
        if ref:
            try:
                secrets = (resolve_secret(ref),)
            except Exception:  # noqa: BLE001 — only used to redact diagnostics
                secrets = ()
        try:
            self._upgrade_files(item)
            state = read_state()
            installation = _record_installation(
                state,
                item,
                harness=self.harness,
                target=target,
                version=item.version,
                key=self._library_key(item),
                global_enabled_before=bool(
                    previous_installation.get("global_enabled_before", False)
                    if isinstance(previous_installation, dict)
                    else False
                ),
            )
            binding_connection = _connection_from_state(
                state, bot_id=bot_id, harness=self.harness, plugin_id=item.id
            )
            if binding_connection is not None and isinstance(
                binding_connection.get("auth_ref"), str
            ):
                ref = binding_connection.get("auth_ref")
            write_state(state)
        except Exception as exc:  # noqa: BLE001 — restore backup on any mutation fault
            with contextlib.suppress(Exception):
                self._restore_previous(item, backup, verify=False)
            return self._failure_result(exc, secrets=secrets)
        self._record_post_backup(backup, item, installation)
        health = self.probe(item, bot_id=bot_id, connection_id=connection_id, auth_ref=ref)
        return {
            "status": "ok",
            "plugin": self._plugin_metadata(item, installed=True, enabled=True),
            "health": health,
            "previous_version": previous_version,
            "upgraded_from": previous_version,
            "version": item.version,
        }

    def _upgrade_files(self, item: PluginCatalogItem) -> None:
        bundle = item.bundle_path()
        if bundle is None or not bundle.is_dir():
            raise FileNotFoundError("bundled plugin source is missing")
        target = self._installed_target(item) or self._target_dir(item)
        target.parent.mkdir(parents=True, exist_ok=True)
        staging = target.parent / f".{target.name}.upgrade-{os.getpid()}"
        if staging.exists():
            shutil.rmtree(staging)
        _copy_tree(bundle, staging)
        try:
            if target.exists():
                shutil.rmtree(target)
            os.replace(staging, target)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        self._register_installed(item, target)

    def rollback(self, item, *, bot_id, connection_id) -> dict[str, object]:
        state = read_state()
        conflict = _check_connection(state, connection_id=connection_id, bot_id=bot_id)
        if conflict:
            return {"status": "forbidden", "error": conflict}
        self._validate_plugin_config(item)
        other_connections = [
            connection
            for connection in state["connections"].values()
            if isinstance(connection, dict)
            and connection.get("harness") == self.harness
            and connection.get("plugin_id") == item.id
            and connection.get("bot_id") != bot_id
        ]
        if other_connections:
            return {
                "status": "failed",
                "error": "Another bot still has a connection for this plugin.",
                "remedy": "Detach the other bot before rolling back this plugin.",
            }
        backup = _load_backup(self.harness, item.id, bot_id)
        if backup is None or backup.post_slice is None:
            return {
                "status": "failed",
                "error": "No previous plugin configuration is available to roll back.",
                "remedy": "Install or upgrade the plugin on this host first.",
            }
        current_installation = _installation_from_state(
            state, harness=self.harness, plugin_id=item.id
        )
        if (
            current_installation != backup.post_installation
            or self._capture_slice(item) != backup.post_slice
            or _tree_digest(backup.target_dir) != backup.post_target_digest
        ):
            return {
                "status": "failed",
                "error": (
                    "Plugin configuration changed after the last operation; "
                    "refusing to overwrite later changes."
                ),
                "remedy": "Review the current plugin state and reinstall if needed.",
            }
        try:
            self._restore_previous(item, backup, verify=True)
        except _RollbackConflict as exc:
            return {
                "status": "failed",
                "error": str(exc),
                "remedy": "Review the current plugin state and reinstall if needed.",
            }
        except PluginConfigError as exc:
            return {
                "status": "failed",
                "error": str(exc),
                "remedy": "Fix or remove the existing invalid settings file, then retry.",
            }
        except Exception as exc:  # noqa: BLE001 — report a sanitized rollback failure
            return {
                "status": "failed",
                "error": _safe_error(exc),
                "remedy": "Check the host log and restore the configuration manually.",
            }
        health = self.probe(item, bot_id=bot_id, connection_id=connection_id, auth_ref=None)
        return {
            "status": "ok",
            "plugin": self._plugin_metadata(
                item,
                installed=self._installed_version(item) is not None,
                enabled=self._enabled(item),
            ),
            "health": health,
            "restored_version": backup.previous_version,
        }


def _default_claude_config_dir() -> Path:
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(configured).expanduser() if configured else Path.home() / ".claude"


def _default_pi_agent_dir() -> Path:
    configured = os.environ.get("PI_CODING_AGENT_DIR")
    return Path(configured).expanduser() if configured else Path.home() / ".pi" / "agent"


class ClaudePluginAdapter(_BaseHarnessAdapter):
    harness = "claude"

    def _claude_dir(self) -> Path:
        return _default_claude_config_dir()

    def _library_key(self, item: PluginCatalogItem) -> str:
        return f"{item.name}@{item.marketplace}"

    def _installed_path(self) -> Path:
        return self._claude_dir() / "plugins" / "installed_plugins.json"

    def _settings_path(self) -> Path:
        return self._claude_dir() / "settings.json"

    def _read_installed(self) -> dict[str, Any]:
        data = read_config_json(self._installed_path(), label="installed_plugins.json")
        plugins = data.get("plugins")
        if plugins is not None and not isinstance(plugins, dict):
            raise PluginConfigError(
                "installed_plugins.json has an invalid plugins section; refusing to modify it."
            )
        return data

    def _read_settings(self) -> dict[str, Any]:
        data = read_config_json(self._settings_path(), label="settings.json")
        enabled = data.get("enabledPlugins")
        if enabled is not None and not isinstance(enabled, dict):
            raise PluginConfigError(
                "settings.json has an invalid enabledPlugins section; refusing to modify it."
            )
        return data

    def _validate_harness_config(self) -> None:
        self._read_installed()
        self._read_settings()

    def _installed_records(self) -> dict[str, Any]:
        data = self._read_installed()
        plugins = data.get("plugins")
        return plugins if isinstance(plugins, dict) else {}

    def _installed_target(self, item: PluginCatalogItem) -> Path | None:
        entries = self._installed_records().get(self._library_key(item))
        if not isinstance(entries, list):
            return None
        plugins_root = (self._claude_dir() / "plugins").resolve()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            path = entry.get("installPath")
            if not isinstance(path, str) or not path:
                continue
            candidate = Path(path)
            if not candidate.is_absolute():
                candidate = self._claude_dir() / "plugins" / candidate
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if not resolved.is_relative_to(plugins_root) or not resolved.is_dir():
                continue
            return resolved
        return None

    def _installed_version(self, item: PluginCatalogItem) -> str | None:
        target = self._installed_target(item)
        if target is None:
            return None
        manifest = read_manifest_json(target / ".claude-plugin" / "plugin.json")
        version = manifest.get("version")
        if not isinstance(version, str):
            entries = self._installed_records().get(self._library_key(item))
            if isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, dict) and isinstance(entry.get("version"), str):
                        version = entry["version"]
                        break
        return version if isinstance(version, str) else item.version

    def _enabled(self, item: PluginCatalogItem) -> bool:
        settings = self._read_settings()
        enabled = settings.get("enabledPlugins")
        return isinstance(enabled, dict) and enabled.get(self._library_key(item)) is True

    def _target_dir(self, item: PluginCatalogItem) -> Path:
        return self._claude_dir() / "plugins" / "cache" / item.marketplace / item.name

    def _capture_slice(self, item: PluginCatalogItem) -> dict[str, object]:
        installed = self._read_installed()
        settings = self._read_settings()
        plugins = installed.get("plugins")
        plugins = plugins if isinstance(plugins, dict) else {}
        enabled = settings.get("enabledPlugins")
        enabled = enabled if isinstance(enabled, dict) else {}
        key = self._library_key(item)
        return {
            "installed_file_exists": self._installed_path().exists(),
            "installed_had": key in plugins,
            "installed_entry": plugins.get(key),
            "settings_file_exists": self._settings_path().exists(),
            "enabled_had": key in enabled,
            "enabled_value": enabled.get(key),
        }

    def _restore_slice(
        self,
        item: PluginCatalogItem,
        previous: dict[str, object],
        *,
        verify_current: dict[str, object] | None = None,
    ) -> None:
        if verify_current is not None:
            current_slice = self._capture_slice(item)
            if current_slice != verify_current:
                raise _RollbackConflict(
                    "Plugin configuration changed after the operation; "
                    "refusing to overwrite later changes."
                )
        key = self._library_key(item)
        current = verify_current if verify_current is not None else self._capture_slice(item)
        if current.get("installed_had") == previous.get("installed_had") and current.get(
            "installed_entry"
        ) == previous.get("installed_entry"):
            pass
        else:
            installed = self._read_installed()
            plugins = installed.get("plugins")
            plugins = dict(plugins) if isinstance(plugins, dict) else {}
            if previous.get("installed_had"):
                plugins[key] = previous.get("installed_entry")
            else:
                plugins.pop(key, None)
            if plugins or previous.get("installed_file_exists"):
                installed["plugins"] = plugins
                write_json(self._installed_path(), installed)
            else:
                self._installed_path().unlink(missing_ok=True)
        if current.get("enabled_had") == previous.get("enabled_had") and current.get(
            "enabled_value"
        ) == previous.get("enabled_value"):
            return
        settings = self._read_settings()
        enabled = settings.get("enabledPlugins")
        enabled = dict(enabled) if isinstance(enabled, dict) else {}
        if previous.get("enabled_had"):
            enabled[key] = previous.get("enabled_value")
        else:
            enabled.pop(key, None)
        if enabled or previous.get("settings_file_exists"):
            settings["enabledPlugins"] = enabled
            write_json(self._settings_path(), settings)
        elif self._settings_path().exists() and set(settings) <= {"enabledPlugins"}:
            self._settings_path().unlink(missing_ok=True)

    def _register_installed(self, item: PluginCatalogItem, target: Path) -> None:
        data = self._read_installed()
        plugins = data.get("plugins")
        plugins = dict(plugins) if isinstance(plugins, dict) else {}
        plugins[self._library_key(item)] = [
            {"installPath": str(target), "version": item.version, "scope": "user"}
        ]
        data["plugins"] = plugins
        write_json(self._installed_path(), data)


class PiPluginAdapter(_BaseHarnessAdapter):
    harness = "pi"

    def _agent_dir(self) -> Path:
        return _default_pi_agent_dir()

    def _settings_path(self) -> Path:
        return self._agent_dir() / "settings.json"

    def _read_settings(self) -> dict[str, Any]:
        data = read_config_json(self._settings_path(), label="settings.json")
        packages = data.get("packages")
        if packages is not None and not isinstance(packages, list):
            raise PluginConfigError(
                "settings.json has an invalid packages section; refusing to modify it."
            )
        return data

    def _validate_harness_config(self) -> None:
        self._read_settings()

    def _target_dir(self, item: PluginCatalogItem) -> Path:
        return self._agent_dir() / "plugins" / item.name

    def _capture_slice(self, item: PluginCatalogItem) -> dict[str, object]:
        del item
        return {"settings_file_exists": self._settings_path().exists()}

    def _restore_slice(
        self,
        item: PluginCatalogItem,
        previous: dict[str, object],
        *,
        verify_current: dict[str, object] | None = None,
    ) -> None:
        del item, previous, verify_current

    def _entry_source(self, entry: object) -> str | None:
        if isinstance(entry, str):
            return entry
        if isinstance(entry, dict) and isinstance(entry.get("source"), str):
            return entry["source"]
        return None

    def _installed_source(self, item: PluginCatalogItem) -> Path | None:
        settings = self._read_settings()
        packages = settings.get("packages")
        if not isinstance(packages, list):
            return None
        for entry in packages:
            source = self._entry_source(entry)
            if not source:
                continue
            candidate = Path(source).expanduser()
            if not candidate.is_absolute():
                candidate = self._agent_dir() / candidate
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if not resolved.is_dir():
                continue
            manifest = read_manifest_json(resolved / "package.json")
            omnigent = manifest.get("omnigent")
            plugin_id = omnigent.get("pluginId") if isinstance(omnigent, dict) else None
            if plugin_id == item.id or manifest.get("name") == f"@omnigent/{item.name}":
                return resolved
        return None

    def _installed_target(self, item: PluginCatalogItem) -> Path | None:
        try:
            state = read_state()
        except PluginConfigError:
            state = empty_state()
        installation = _installation_from_state(state, harness=self.harness, plugin_id=item.id)
        if installation is not None:
            raw_target = installation.get("target")
            if isinstance(raw_target, str) and raw_target:
                candidate = Path(raw_target)
                if candidate.is_dir():
                    return candidate
        return self._installed_source(item)

    def _installed_version(self, item: PluginCatalogItem) -> str | None:
        target = self._installed_target(item)
        if target is None:
            return None
        manifest = read_manifest_json(target / "package.json")
        version = manifest.get("version")
        return version if isinstance(version, str) else item.version

    def _enabled(self, item: PluginCatalogItem) -> bool:
        settings = self._read_settings()
        packages = settings.get("packages")
        if not isinstance(packages, list):
            return False
        installed = self._installed_target(item)
        target = self._target_dir(item).resolve()
        expected = {str(target)}
        if installed is not None:
            expected.add(str(installed.resolve()))
        for entry in packages:
            source = self._entry_source(entry)
            if source:
                try:
                    resolved = Path(source).expanduser()
                    if not resolved.is_absolute():
                        resolved = self._agent_dir() / resolved
                    if str(resolved.resolve()) in expected:
                        return True
                except OSError:
                    continue
        return False

    def _register_installed(self, item: PluginCatalogItem, target: Path) -> None:
        # Hub-installed Pi packages stay activated per bot at launch time; the
        # user's global Pi settings/packages remain untouched.
        del item, target

    def discover(self) -> list[dict[str, object]]:
        from omnigent.plugin_hub.catalog import public_catalog_item
        from omnigent.spec.skill_sources import _plugin_asset_id

        self._validate_harness_config()
        base = super().discover()
        rows: dict[str, dict[str, object]] = {
            str(row.get("name")): row for row in base if isinstance(row, dict)
        }
        try:
            state = read_state()
        except PluginConfigError:
            state = empty_state()
        for installation in state["installations"].values():
            if not isinstance(installation, dict) or installation.get("harness") != self.harness:
                continue
            target_raw = installation.get("target")
            name = installation.get("name")
            if not isinstance(target_raw, str) or not isinstance(name, str):
                continue
            target = Path(target_raw)
            manifest = read_manifest_json(target / "package.json")
            if not manifest:
                continue
            version = manifest.get("version")
            marketplace = (
                installation.get("marketplace")
                if isinstance(installation.get("marketplace"), str)
                else "omnigent"
            )
            key = f"{name}@{marketplace}"
            item = catalog_item(str(installation.get("plugin_id") or ""))
            public = public_catalog_item(item) if item is not None else {}
            rows[name] = {
                "id": _plugin_asset_id(key, "plugin"),
                "name": name,
                "harness": self.harness,
                "marketplace": marketplace,
                "version": version if isinstance(version, str) else installation.get("version"),
                "enabled": self._global_row_enabled(name, marketplace),
                "skills": [],
                "mcp_servers": [],
                "has_hooks": False,
                "has_commands": False,
                **({"description": public.get("description")} if public else {}),
            }
        return list(rows.values())

    def _global_row_enabled(self, name: str, marketplace: str) -> bool:
        settings = self._read_settings()
        packages = settings.get("packages")
        if not isinstance(packages, list):
            return False
        for entry in packages:
            source = self._entry_source(entry)
            if not source:
                continue
            candidate = Path(source).expanduser()
            if not candidate.is_absolute():
                candidate = self._agent_dir() / candidate
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            manifest = read_manifest_json(resolved / "package.json")
            omnigent = manifest.get("omnigent")
            plugin_id = omnigent.get("pluginId") if isinstance(omnigent, dict) else None
            if plugin_id == name or manifest.get("name") == f"@omnigent/{name}":
                return True
        del marketplace
        return False


_ADAPTERS: dict[str, PluginAdapter] = {
    "claude": ClaudePluginAdapter(),
    "pi": PiPluginAdapter(),
    "codex": UnsupportedPluginAdapter("codex"),
    "antigravity": UnsupportedPluginAdapter("antigravity"),
    "hermes": UnsupportedPluginAdapter("hermes"),
}


def adapter_for_harness(harness: str | None) -> PluginAdapter:
    normalized = normalize_plugin_harness(harness)
    if normalized in _ADAPTERS:
        return _ADAPTERS[normalized]
    return UnsupportedPluginAdapter(normalized or "unknown")


def execute_plugin_action(
    *,
    action: str,
    harness: str | None,
    plugin_id: str | None = None,
    bot_id: str | None = None,
    connection_id: str | None = None,
    auth_ref: str | None = None,
) -> dict[str, object]:
    """Execute one host-side plugin hub action and return an allow-listed result."""
    if action not in _SUPPORTED_ACTIONS:
        return {
            "status": "failed",
            "error": f"Unknown plugin action {action!r}.",
        }
    normalized = normalize_plugin_harness(harness)
    adapter = adapter_for_harness(normalized)
    if action == "list":
        try:
            state = read_state()
            installed = adapter.discover()
        except PluginConfigError as exc:
            return {
                "status": "failed",
                "error": str(exc),
                "remedy": "Fix or remove the existing invalid settings file, then retry.",
            }
        connections = [
            {
                "connection_id": value.get("connection_id"),
                "plugin_id": value.get("plugin_id"),
                "harness": value.get("harness"),
                "bot_id": value.get("bot_id"),
                "auth_ref": value.get("auth_ref"),
                "enabled": value.get("enabled"),
                "private": value.get("private", True),
            }
            for key, value in state["connections"].items()
            if isinstance(value, dict)
            and (bot_id is None or value.get("bot_id") == bot_id)
            and value.get("harness") == adapter.harness
            and key
        ]
        return {
            "status": "ok",
            "operation": "list",
            "harness": adapter.harness,
            "installed": installed,
            "connections": connections,
            "supported_operations": sorted(adapter.supported_operations),
        }
    if not plugin_id:
        return {"status": "failed", "error": "plugin_id is required."}
    item = catalog_item(plugin_id)
    if item is None:
        return {"status": "failed", "error": f"Unknown plugin {plugin_id!r}."}
    if action == "probe":
        try:
            health = adapter.probe(
                item,
                bot_id=bot_id,
                connection_id=connection_id,
                auth_ref=auth_ref,
            )
        except PluginConfigError as exc:
            return {
                "status": "failed",
                "error": str(exc),
                "remedy": "Fix or remove the existing invalid settings file, then retry.",
            }
        return {"status": health.get("status", "failed"), "health": health}
    if not bot_id or not connection_id:
        return {"status": "failed", "error": "bot_id and connection_id are required."}
    try:
        with _HOST_MUTATION_LOCK:
            if action == "install":
                result = adapter.install(
                    item, bot_id=bot_id, connection_id=connection_id, auth_ref=auth_ref
                )
            elif action == "enable":
                result = adapter.enable(item, bot_id=bot_id, connection_id=connection_id)
            elif action == "disable":
                result = adapter.disable(item, bot_id=bot_id, connection_id=connection_id)
            elif action == "upgrade":
                result = adapter.upgrade(item, bot_id=bot_id, connection_id=connection_id)
            else:
                result = adapter.rollback(item, bot_id=bot_id, connection_id=connection_id)
    except PluginConfigError as exc:
        return {
            "status": "failed",
            "error": str(exc),
            "remedy": "Fix or remove the existing invalid settings file, then retry.",
        }
    result.setdefault("operation", action)
    return result
