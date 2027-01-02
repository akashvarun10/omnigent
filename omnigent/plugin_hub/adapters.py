"""Per-harness plugin adapters executed on the host.

Adapters only touch the host user's harness configuration, resolve credentials
through existing ``env:`` / ``keychain:`` references, and never return secret
values. Mutating operations snapshot the previous configuration and restore it on
failure or an explicit rollback.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import tempfile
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

_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SUPPORTED_ACTIONS = frozenset(
    {"list", "probe", "install", "enable", "disable", "upgrade", "rollback"}
)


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


def _hub_root() -> Path:
    configured = os.environ.get("OMNIGENT_CONFIG_HOME")
    root = Path(configured).expanduser() if configured else Path.home() / ".omnigent"
    return root / "plugin-hub"


def _state_path() -> Path:
    return _hub_root() / "state.json"


def _read_state() -> dict[str, Any]:
    try:
        raw = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"connections": {}, "bindings": {}}
    if not isinstance(raw, dict):
        return {"connections": {}, "bindings": {}}
    connections = raw.get("connections") if isinstance(raw.get("connections"), dict) else {}
    bindings = raw.get("bindings") if isinstance(raw.get("bindings"), dict) else {}
    return {"connections": connections, "bindings": bindings}


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", text=True)
    temp_path = Path(temporary)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)


def _write_state(state: dict[str, Any]) -> None:
    _atomic_write(_state_path(), json.dumps(state, indent=2, sort_keys=True) + "\n")


def _write_json(path: Path, value: object) -> None:
    _atomic_write(path, json.dumps(value, indent=2, sort_keys=True) + "\n")


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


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
    state: dict[str, Any], *, bot_id: str, harness: str, plugin_id: str
) -> dict[str, Any] | None:
    binding = state["bindings"].get(_binding_key(bot_id, harness, plugin_id))
    if not isinstance(binding, dict):
        return None
    connection_id = binding.get("connection_id")
    connection = state["connections"].get(connection_id)
    return connection if isinstance(connection, dict) else None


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


def _backup_dir(harness: str, plugin_id: str, bot_id: str) -> Path:
    for part in (harness, plugin_id, bot_id):
        if not _SAFE_COMPONENT.fullmatch(part):
            raise ValueError("Invalid plugin backup coordinate")
    return _hub_root() / "backups" / harness / plugin_id / bot_id


@dataclass
class _Backup:
    directory: Path
    files: dict[str, str | None]
    target_dir: Path | None
    had_target_dir: bool
    previous_version: str | None = None


def _copy_tree(source: Path, target: Path) -> None:
    shutil.copytree(source, target, dirs_exist_ok=True)


def _snapshot_backup(
    *,
    harness: str,
    plugin_id: str,
    bot_id: str,
    config_paths: tuple[Path, ...],
    target_dir: Path | None,
    previous_version: str | None = None,
) -> _Backup:
    directory = _backup_dir(harness, plugin_id, bot_id)
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir(parents=True, exist_ok=True)
    files: dict[str, str | None] = {}
    for path in config_paths:
        try:
            files[str(path)] = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            files[str(path)] = None
    had_target = bool(target_dir and target_dir.is_dir())
    if target_dir is not None and had_target:
        _copy_tree(target_dir, directory / "plugin")
    backup = _Backup(
        directory=directory,
        files=files,
        target_dir=target_dir,
        had_target_dir=had_target,
        previous_version=previous_version,
    )
    _write_json(
        directory / "backup.json",
        {
            "files": files,
            "target_dir": str(target_dir) if target_dir else None,
            "had_target_dir": had_target,
            "previous_version": previous_version,
        },
    )
    return backup


def _restore_backup(backup: _Backup) -> None:
    if backup.target_dir is not None:
        if backup.target_dir.exists():
            shutil.rmtree(backup.target_dir)
        if backup.had_target_dir:
            _copy_tree(backup.directory / "plugin", backup.target_dir)
    for raw_path, content in backup.files.items():
        path = Path(raw_path)
        if content is None:
            path.unlink(missing_ok=True)
        else:
            _atomic_write(path, content)


def _load_backup(harness: str, plugin_id: str, bot_id: str) -> _Backup | None:
    directory = _backup_dir(harness, plugin_id, bot_id)
    meta = _read_json(directory / "backup.json")
    if not meta:
        return None
    target = meta.get("target_dir")
    files = meta.get("files") if isinstance(meta.get("files"), dict) else {}
    return _Backup(
        directory=directory,
        files={str(k): v if isinstance(v, str) else None for k, v in files.items()},
        target_dir=Path(target) if isinstance(target, str) and target else None,
        had_target_dir=bool(meta.get("had_target_dir")),
        previous_version=meta.get("previous_version")
        if isinstance(meta.get("previous_version"), str)
        else None,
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

    def _config_paths(self, item: PluginCatalogItem) -> tuple[Path, ...]:
        raise NotImplementedError

    def _target_dir(self, item: PluginCatalogItem) -> Path:
        raise NotImplementedError

    def _installed_version(self, item: PluginCatalogItem) -> str | None:  # noqa: ARG002
        return None

    def _register_installed(self, item: PluginCatalogItem, target: Path, *, enabled: bool) -> None:
        raise NotImplementedError

    def _set_enabled(self, item: PluginCatalogItem, enabled: bool) -> None:
        raise NotImplementedError

    def _remove_installed(self, item: PluginCatalogItem) -> None:
        raise NotImplementedError

    def _enabled(self, item: PluginCatalogItem) -> bool:
        return self._installed_version(item) is not None

    def discover(self) -> list[dict[str, object]]:
        from omnigent.host.plugins import discover_runtime_plugins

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
        state = _read_state()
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
        enabled = self._enabled(item)
        missing = _missing_binaries(item, self.harness)
        ref, auth, secrets = _resolve_auth(item, auth_ref)
        diagnostics: list[str] = []
        del secrets
        base: dict[str, object] = {
            "status": "ready",
            "installed": installed,
            "installed_version": installed_version,
            "enabled": enabled,
            "binary_ok": not missing,
            "missing_binaries": missing,
            "auth": auth,
            "checked_at": int(time.time()),
            "diagnostics": diagnostics,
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
        if not enabled:
            return {
                **base,
                "status": "disabled",
                "error": "Plugin is installed but disabled for this runtime.",
                "remedy": "Enable the plugin for this bot.",
            }
        return base

    def probe(self, item, *, bot_id, connection_id, auth_ref) -> dict[str, object]:
        try:
            health = self._probe_health(
                item, bot_id=bot_id, connection_id=connection_id, auth_ref=auth_ref
            )
        except Exception as exc:  # noqa: BLE001 — probe faults become a failed state
            return {
                "status": "failed",
                "error": redact_diagnostics(type(exc).__name__),
                "remedy": "Check the host log and retry the capability check.",
                "diagnostics": [],
            }
        return health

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
        state = _read_state()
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

    def _with_backup(
        self,
        item: PluginCatalogItem,
        *,
        bot_id: str,
        connection_id: str,
        auth_ref: str | None,
        mutate: Any,
        previous_version: str | None = None,
    ) -> dict[str, object]:
        target = self._target_dir(item)
        backup = _snapshot_backup(
            harness=self.harness,
            plugin_id=item.id,
            bot_id=bot_id,
            config_paths=self._config_paths(item),
            target_dir=target,
            previous_version=previous_version,
        )
        secrets: tuple[str, ...] = ()
        if auth_ref:
            try:
                secrets = (resolve_secret(auth_ref),)
            except Exception:  # noqa: BLE001 — only used to redact diagnostics
                secrets = ()
        try:
            mutate()
        except Exception as exc:  # noqa: BLE001 — restore backup on any mutation fault
            _restore_backup(backup)
            return {
                "status": "failed",
                "error": _safe_error(exc, secrets),
                "remedy": "The previous plugin configuration was restored.",
                "rolled_back": True,
            }
        state = _read_state()
        _record_connection(
            state,
            bot_id=bot_id,
            harness=self.harness,
            plugin_id=item.id,
            connection_id=connection_id,
            auth_ref=auth_ref,
            enabled=True,
        )
        _write_state(state)
        health = self.probe(item, bot_id=bot_id, connection_id=connection_id, auth_ref=auth_ref)
        return {
            "status": "ok",
            "plugin": self._plugin_metadata(item, installed=True, enabled=True),
            "health": health,
            "previous_version": previous_version,
        }

    def install(self, item, *, bot_id, connection_id, auth_ref) -> dict[str, object]:
        state = _read_state()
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
                    enabled=self._enabled(item),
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
        installed_before = self._installed_version(item) is not None
        if installed_before:
            # The plugin exists on the host; attach a bot-scoped connection without
            # rewriting the runtime configuration.
            state = _read_state()
            conflict = _check_connection(state, connection_id=connection_id, bot_id=bot_id)
            if conflict:
                return {"status": "forbidden", "error": conflict}
            _record_connection(
                state,
                bot_id=bot_id,
                harness=self.harness,
                plugin_id=item.id,
                connection_id=connection_id,
                auth_ref=ref,
                enabled=True,
            )
            _write_state(state)
            health = self.probe(item, bot_id=bot_id, connection_id=connection_id, auth_ref=ref)
            return {
                "status": "already_installed",
                "plugin": self._plugin_metadata(item, installed=True, enabled=self._enabled(item)),
                "health": health,
                "connection_id": connection_id,
            }
        result = self._with_backup(
            item,
            bot_id=bot_id,
            connection_id=connection_id,
            auth_ref=ref,
            mutate=lambda: self._install_files(item),
            previous_version=None,
        )
        if result["status"] == "ok":
            result["connection_id"] = connection_id
        return result

    def _install_files(self, item: PluginCatalogItem) -> None:
        bundle = item.bundle_path()
        if bundle is None or not bundle.is_dir():
            raise FileNotFoundError("bundled plugin source is missing")
        target = self._target_dir(item)
        if target.exists():
            shutil.rmtree(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        staging = target.parent / f".{target.name}.staging-{os.getpid()}"
        if staging.exists():
            shutil.rmtree(staging)
        _copy_tree(bundle, staging)
        try:
            os.replace(staging, target)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        self._register_installed(item, target, enabled=True)

    def enable(self, item, *, bot_id, connection_id) -> dict[str, object]:
        state = _read_state()
        conflict = _check_connection(state, connection_id=connection_id, bot_id=bot_id)
        if conflict:
            return {"status": "forbidden", "error": conflict}
        if self._installed_version(item) is None:
            return {
                "status": "failed",
                "error": "Plugin is not installed on this host.",
                "remedy": "Install the plugin first.",
            }
        backup = _snapshot_backup(
            harness=self.harness,
            plugin_id=item.id,
            bot_id=bot_id,
            config_paths=self._config_paths(item),
            target_dir=None,
        )
        try:
            self._set_enabled(item, True)
        except Exception as exc:  # noqa: BLE001 — restore backup on any config fault
            _restore_backup(backup)
            return {
                "status": "failed",
                "error": _safe_error(exc),
                "remedy": "The previous plugin configuration was restored.",
                "rolled_back": True,
            }
        if connection_id and connection_id in state["connections"]:
            state["connections"][connection_id]["enabled"] = True
            _write_state(state)
        return {
            "status": "ok",
            "plugin": self._plugin_metadata(item, installed=True, enabled=True),
        }

    def disable(self, item, *, bot_id, connection_id) -> dict[str, object]:
        state = _read_state()
        conflict = _check_connection(state, connection_id=connection_id, bot_id=bot_id)
        if conflict:
            return {"status": "forbidden", "error": conflict}
        if self._installed_version(item) is None:
            return {
                "status": "failed",
                "error": "Plugin is not installed on this host.",
                "remedy": "Install the plugin first.",
            }
        backup = _snapshot_backup(
            harness=self.harness,
            plugin_id=item.id,
            bot_id=bot_id,
            config_paths=self._config_paths(item),
            target_dir=None,
        )
        try:
            self._set_enabled(item, False)
        except Exception as exc:  # noqa: BLE001 — restore backup on any config fault
            _restore_backup(backup)
            return {
                "status": "failed",
                "error": _safe_error(exc),
                "remedy": "The previous plugin configuration was restored.",
                "rolled_back": True,
            }
        if connection_id and connection_id in state["connections"]:
            state["connections"][connection_id]["enabled"] = False
            _write_state(state)
        return {
            "status": "ok",
            "plugin": self._plugin_metadata(item, installed=True, enabled=False),
        }

    def upgrade(self, item, *, bot_id, connection_id) -> dict[str, object]:
        ref, failure = self._mutation_preflight(
            item,
            bot_id=bot_id,
            connection_id=connection_id,
            auth_ref=None,
            require_installed=True,
        )
        if failure is not None:
            return failure
        previous_version = self._installed_version(item)
        result = self._with_backup(
            item,
            bot_id=bot_id,
            connection_id=connection_id or "",
            auth_ref=ref,
            mutate=lambda: self._upgrade_files(item),
            previous_version=previous_version,
        )
        if result["status"] == "ok":
            result["upgraded_from"] = previous_version
            result["version"] = item.version
        return result

    def _upgrade_files(self, item: PluginCatalogItem) -> None:
        old_target = self._target_dir(item)
        bundle = item.bundle_path()
        if bundle is None or not bundle.is_dir():
            raise FileNotFoundError("bundled plugin source is missing")
        new_target = old_target
        if old_target.exists():
            shutil.rmtree(old_target)
        new_target.parent.mkdir(parents=True, exist_ok=True)
        staging = new_target.parent / f".{new_target.name}.upgrade-{os.getpid()}"
        if staging.exists():
            shutil.rmtree(staging)
        _copy_tree(bundle, staging)
        try:
            os.replace(staging, new_target)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        self._register_installed(item, new_target, enabled=True)

    def rollback(self, item, *, bot_id, connection_id) -> dict[str, object]:
        state = _read_state()
        conflict = _check_connection(state, connection_id=connection_id, bot_id=bot_id)
        if conflict:
            return {"status": "forbidden", "error": conflict}
        backup = _load_backup(self.harness, item.id, bot_id)
        if backup is None:
            return {
                "status": "failed",
                "error": "No previous plugin configuration is available to roll back.",
                "remedy": "Install or upgrade the plugin on this host first.",
            }
        try:
            _restore_backup(backup)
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

    def _key(self, item: PluginCatalogItem) -> str:
        return f"{item.name}@{item.marketplace}"

    def _installed_path(self) -> Path:
        return self._claude_dir() / "plugins" / "installed_plugins.json"

    def _settings_path(self) -> Path:
        return self._claude_dir() / "settings.json"

    def _config_paths(self, item: PluginCatalogItem) -> tuple[Path, ...]:
        del item
        return (self._installed_path(), self._settings_path())

    def _target_dir(self, item: PluginCatalogItem) -> Path:
        return self._claude_dir() / "plugins" / "cache" / item.marketplace / item.name

    def _installed_records(self) -> dict[str, Any]:
        data = _read_json(self._installed_path())
        plugins = data.get("plugins")
        if not isinstance(plugins, dict):
            return {}
        return plugins

    def _installed_version(self, item: PluginCatalogItem) -> str | None:
        entries = self._installed_records().get(self._key(item))
        if not isinstance(entries, list):
            return None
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
            root = (self._claude_dir() / "plugins").resolve()
            if not resolved.is_relative_to(root) or not resolved.is_dir():
                continue
            manifest = _read_json(resolved / ".claude-plugin" / "plugin.json")
            version = manifest.get("version") or entry.get("version")
            return version if isinstance(version, str) else item.version
        return None

    def _enabled(self, item: PluginCatalogItem) -> bool:
        settings = _read_json(self._settings_path())
        enabled = settings.get("enabledPlugins")
        return isinstance(enabled, dict) and enabled.get(self._key(item)) is True

    def _register_installed(self, item: PluginCatalogItem, target: Path, *, enabled: bool) -> None:
        data = _read_json(self._installed_path())
        plugins = data.get("plugins") if isinstance(data.get("plugins"), dict) else {}
        plugins[self._key(item)] = [
            {
                "installPath": str(target),
                "version": item.version,
                "scope": "user",
            }
        ]
        data["plugins"] = plugins
        _write_json(self._installed_path(), data)
        self._set_enabled(item, enabled)

    def _set_enabled(self, item: PluginCatalogItem, enabled: bool) -> None:
        settings = _read_json(self._settings_path())
        plugins = settings.get("enabledPlugins")
        if not isinstance(plugins, dict):
            plugins = {}
        plugins[self._key(item)] = bool(enabled)
        settings["enabledPlugins"] = plugins
        _write_json(self._settings_path(), settings)

    def _remove_installed(self, item: PluginCatalogItem) -> None:
        data = _read_json(self._installed_path())
        plugins = data.get("plugins") if isinstance(data.get("plugins"), dict) else {}
        plugins.pop(self._key(item), None)
        data["plugins"] = plugins
        _write_json(self._installed_path(), data)
        self._set_enabled(item, False)


class PiPluginAdapter(_BaseHarnessAdapter):
    harness = "pi"

    def _agent_dir(self) -> Path:
        return _default_pi_agent_dir()

    def _settings_path(self) -> Path:
        return self._agent_dir() / "settings.json"

    def _config_paths(self, item: PluginCatalogItem) -> tuple[Path, ...]:
        del item
        return (self._settings_path(),)

    def _target_dir(self, item: PluginCatalogItem) -> Path:
        return self._agent_dir() / "plugins" / item.name

    def _package_entries(self) -> list[object]:
        settings = _read_json(self._settings_path())
        packages = settings.get("packages")
        return list(packages) if isinstance(packages, list) else []

    def _entry_source(self, entry: object) -> str | None:
        if isinstance(entry, str):
            return entry
        if isinstance(entry, dict) and isinstance(entry.get("source"), str):
            return entry["source"]
        return None

    def _installed_source(self, item: PluginCatalogItem) -> Path | None:
        for entry in self._package_entries():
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
            manifest = _read_json(resolved / "package.json")
            omnigent = manifest.get("omnigent")
            plugin_id = omnigent.get("pluginId") if isinstance(omnigent, dict) else None
            if plugin_id == item.id or manifest.get("name") == f"@omnigent/{item.name}":
                target = self._target_dir(item).resolve()
                if resolved == target:
                    return resolved
        return None

    def _installed_version(self, item: PluginCatalogItem) -> str | None:
        source = self._installed_source(item)
        if source is None:
            return None
        manifest = _read_json(source / "package.json")
        version = manifest.get("version")
        return version if isinstance(version, str) else item.version

    def _enabled(self, item: PluginCatalogItem) -> bool:
        return self._installed_source(item) is not None

    def _register_installed(self, item: PluginCatalogItem, target: Path, *, enabled: bool) -> None:  # noqa: ARG002
        settings = _read_json(self._settings_path())
        entries = self._package_entries()
        entries = [entry for entry in entries if self._entry_source(entry) != str(target)]
        if enabled:
            entries.append(str(target))
        settings["packages"] = entries
        _write_json(self._settings_path(), settings)

    def _set_enabled(self, item: PluginCatalogItem, enabled: bool) -> None:
        target = self._installed_source(item)
        if target is None:
            # Resolve the expected target from the package manifest location.
            target = self._target_dir(item)
        settings = _read_json(self._settings_path())
        current = self._package_entries()
        filtered = [
            entry
            for entry in current
            if self._entry_source(entry) not in {str(target), str(target.resolve())}
        ]
        if enabled:
            filtered.append(str(target))
        settings["packages"] = filtered
        _write_json(self._settings_path(), settings)

    def _remove_installed(self, item: PluginCatalogItem) -> None:
        source = self._installed_source(item)
        settings = _read_json(self._settings_path())
        current = self._package_entries()
        filtered = current
        if source is not None:
            filtered = [
                entry
                for entry in current
                if self._entry_source(entry) not in {str(source), str(source.resolve())}
            ]
        settings["packages"] = filtered
        _write_json(self._settings_path(), settings)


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


def _safe_item(item: PluginCatalogItem, harness: str) -> dict[str, object]:
    return {
        "id": item.id,
        "name": item.name,
        "version": item.version,
        "source": item.source,
        "harness": harness,
        "supported": item.supports(harness),
    }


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
        state = _read_state()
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
            "installed": adapter.discover(),
            "connections": connections,
            "supported_operations": sorted(adapter.supported_operations),
        }
    if not plugin_id:
        return {"status": "failed", "error": "plugin_id is required."}
    item = catalog_item(plugin_id)
    if item is None:
        return {"status": "failed", "error": f"Unknown plugin {plugin_id!r}."}
    if action == "probe":
        health = adapter.probe(
            item,
            bot_id=bot_id,
            connection_id=connection_id,
            auth_ref=auth_ref,
        )
        return {"status": health.get("status", "failed"), "health": health}
    if not bot_id or not connection_id:
        return {"status": "failed", "error": "bot_id and connection_id are required."}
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
    result.setdefault("operation", action)
    return result
