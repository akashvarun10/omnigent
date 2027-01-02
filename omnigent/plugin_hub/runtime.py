"""Per-bot plugin activation applied at the native runtime launch boundary."""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from omnigent.plugin_hub.host_state import (
    PluginConfigError,
    atomic_write_text,
    read_config_json,
    read_state_safe,
)

BOT_ID_LABEL_KEY = "omnigent.bot.id"


def _bot_id_from_labels(labels: Mapping[str, str] | None) -> str | None:
    if not isinstance(labels, Mapping):
        return None
    value = labels.get(BOT_ID_LABEL_KEY)
    return value if isinstance(value, str) and value else None


def _bound_connection(
    state: dict[str, Any], *, bot_id: str, harness: str, plugin_id: str
) -> dict[str, Any] | None:
    binding = state["bindings"].get(f"{bot_id}:{harness}:{plugin_id}")
    if not isinstance(binding, dict):
        return None
    connection_id = binding.get("connection_id")
    connection = state["connections"].get(connection_id)
    return connection if isinstance(connection, dict) else None


def _claude_plugin_overrides(
    labels: Mapping[str, str] | None,
) -> dict[str, bool]:
    bot_id = _bot_id_from_labels(labels)
    if not bot_id:
        return {}
    state = read_state_safe()
    overrides: dict[str, bool] = {}
    for installation in state["installations"].values():
        if not isinstance(installation, dict) or installation.get("harness") != "claude":
            continue
        plugin_id = installation.get("plugin_id")
        name = installation.get("name")
        marketplace = installation.get("marketplace")
        key = installation.get("key")
        if not isinstance(key, str):
            if not isinstance(name, str) or not isinstance(marketplace, str):
                continue
            key = f"{name}@{marketplace}"
        plugin_id_str = plugin_id if isinstance(plugin_id, str) else ""
        connection = _bound_connection(
            state, bot_id=bot_id, harness="claude", plugin_id=plugin_id_str
        )
        target_raw = installation.get("target")
        installed = isinstance(target_raw, str) and Path(target_raw).is_dir()
        if isinstance(connection, dict) and connection.get("bot_id") == bot_id:
            overrides[key] = bool(connection.get("enabled")) and installed
        elif installation.get("global_enabled_before") is True:
            continue
        else:
            overrides[key] = False
    return overrides


def apply_claude_bot_plugins(
    bridge_dir: Path,
    labels: Mapping[str, str] | None,
) -> None:
    """Merge per-bot ``enabledPlugins`` into one Claude session's --settings file."""
    overrides = _claude_plugin_overrides(labels)
    if not overrides:
        return
    settings_path = bridge_dir / "claude-settings.json"
    if not settings_path.is_file():
        return
    settings = read_config_json(settings_path, label="Claude invocation settings")
    enabled = settings.get("enabledPlugins")
    if enabled is not None and not isinstance(enabled, dict):
        raise PluginConfigError(
            "Claude invocation settings have an invalid enabledPlugins section."
        )
    updated = dict(enabled) if isinstance(enabled, dict) else {}
    updated.update(overrides)
    settings["enabledPlugins"] = updated
    atomic_write_text(settings_path, json.dumps(settings, separators=(",", ":")))


def _entry_source(entry: object) -> str | None:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict) and isinstance(entry.get("source"), str):
        return entry["source"]
    return None


def _resolved_entry_path(source: str, agent_dir: Path) -> str | None:
    candidate = Path(source).expanduser()
    if not candidate.is_absolute():
        candidate = agent_dir / candidate
    try:
        return str(candidate.resolve())
    except OSError:
        return None


def _pi_bot_overrides(labels: Mapping[str, str] | None) -> dict[str, bool]:
    bot_id = _bot_id_from_labels(labels)
    if not bot_id:
        return {}
    state = read_state_safe()
    overrides: dict[str, bool] = {}
    for installation in state["installations"].values():
        if not isinstance(installation, dict) or installation.get("harness") != "pi":
            continue
        plugin_id = installation.get("plugin_id")
        target_raw = installation.get("target")
        if not isinstance(plugin_id, str) or not isinstance(target_raw, str):
            continue
        try:
            target = str(Path(target_raw).resolve())
        except OSError:
            continue
        connection = _bound_connection(state, bot_id=bot_id, harness="pi", plugin_id=plugin_id)
        installed = Path(target).is_dir()
        if isinstance(connection, dict) and connection.get("bot_id") == bot_id:
            overrides[target] = bool(connection.get("enabled")) and installed
        elif installation.get("global_enabled_before") is True:
            continue
        else:
            overrides[target] = False
    return overrides


def apply_pi_bot_plugins(
    agent_dir: Path,
    labels: Mapping[str, str] | None,
) -> None:
    """Merge per-bot package activation into one managed Pi agent directory."""
    overrides = _pi_bot_overrides(labels)
    if not overrides:
        return
    settings_path = agent_dir / "settings.json"
    settings = read_config_json(settings_path, label="Pi settings")
    packages = settings.get("packages")
    if packages is not None and not isinstance(packages, list):
        raise PluginConfigError("Pi settings have an invalid packages section.")
    current = list(packages) if isinstance(packages, list) else []
    for target, enabled in overrides.items():
        filtered = [
            entry
            for entry in current
            if _entry_source(entry) is None
            or _resolved_entry_path(_entry_source(entry) or "", agent_dir) != target
        ]
        if enabled:
            filtered.append(target)
        current = filtered
    settings["packages"] = current
    with contextlib.suppress(OSError):
        os.chmod(agent_dir, 0o700)
    atomic_write_text(settings_path, json.dumps(settings, indent=2, sort_keys=True) + "\n")


def ensure_pi_bot_agent_dir(
    agent_dir: Path,
    labels: Mapping[str, str] | None,
    *,
    global_agent_dir: Path,
) -> bool:
    """Prepare the session Pi agent dir from the user root and apply bot plugins."""
    overrides = _pi_bot_overrides(labels)
    if not overrides:
        return False
    if not (agent_dir / "settings.json").is_file():
        from omnigent.inner.pi_settings import prepare_managed_pi_agent_dir

        prepare_managed_pi_agent_dir(agent_dir, global_agent_dir=global_agent_dir)
        # Own-login launches need the user's auth/model files; link anything
        # prepare_managed_pi_agent_dir doesn't already manage.
        for name in ("auth.json", "models.json", "models-store.json"):
            source = global_agent_dir / name
            target = agent_dir / name
            if source.exists() and not target.exists():
                try:
                    target.symlink_to(source)
                except OSError:
                    continue
    apply_pi_bot_plugins(agent_dir, labels)
    return True


def claude_plugin_overrides_for_tests(
    labels: Mapping[str, str] | None,
) -> dict[str, bool]:
    """Expose the computed per-bot overlay for focused runtime tests."""
    return _claude_plugin_overrides(labels)


def pi_plugin_overrides_for_tests(labels: Mapping[str, str] | None) -> dict[str, bool]:
    """Expose the computed per-bot overlay for focused runtime tests."""
    return _pi_bot_overrides(labels)


__all__ = [
    "BOT_ID_LABEL_KEY",
    "apply_claude_bot_plugins",
    "apply_pi_bot_plugins",
    "claude_plugin_overrides_for_tests",
    "ensure_pi_bot_agent_dir",
    "pi_plugin_overrides_for_tests",
]
