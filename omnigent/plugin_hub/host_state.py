"""Fail-closed host state and private config-file helpers for plugin hub."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


class PluginConfigError(ValueError):
    """An existing host configuration file is unreadable or invalid JSON."""


def hub_root() -> Path:
    configured = os.environ.get("OMNIGENT_CONFIG_HOME")
    root = Path(configured).expanduser() if configured else Path.home() / ".omnigent"
    return root / "plugin-hub"


def state_path() -> Path:
    return hub_root() / "state.json"


def backup_dir(harness: str, plugin_id: str, bot_id: str) -> Path:
    return hub_root() / "backups" / harness / plugin_id / bot_id


def empty_state() -> dict[str, Any]:
    return {"connections": {}, "bindings": {}, "installations": {}}


def read_config_json(path: Path, *, label: str | None = None) -> dict[str, Any]:
    """Read a JSON object config file; missing is empty, existing invalid fails closed."""
    name = label or path.name
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise PluginConfigError(f"{name} is unreadable; refusing to modify it.") from exc
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise PluginConfigError(f"{name} is not valid JSON; refusing to modify it.") from exc
    if not isinstance(parsed, dict) or not all(isinstance(key, str) for key in parsed):
        raise PluginConfigError(f"{name} must contain a JSON object; refusing to modify it.")
    return parsed


def read_manifest_json(path: Path) -> dict[str, Any]:
    """Best-effort read for plugin/package manifests; malformed manifests are skipped."""
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def read_state() -> dict[str, Any]:
    """Read host plugin hub state; malformed existing state fails closed."""
    raw = read_config_json(state_path(), label="plugin hub state")
    if not raw:
        return empty_state()
    connections = raw.get("connections") if isinstance(raw.get("connections"), dict) else {}
    bindings = raw.get("bindings") if isinstance(raw.get("bindings"), dict) else {}
    installations = raw.get("installations") if isinstance(raw.get("installations"), dict) else {}
    return {
        "connections": connections,
        "bindings": bindings,
        "installations": installations,
    }


def read_state_safe() -> dict[str, Any]:
    """Runtime read: unreadable/invalid host state activates nothing."""
    try:
        return read_state()
    except PluginConfigError:
        return empty_state()


def atomic_write_text(path: Path, text: str) -> None:
    """Atomically replace *path* with owner-only permissions."""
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


def write_json(path: Path, value: object) -> None:
    atomic_write_text(path, json.dumps(value, indent=2, sort_keys=True) + "\n")


def write_state(state: dict[str, Any]) -> None:
    write_json(state_path(), state)
