"""Installed Claude plugin metadata; configuration and executable contents stay local."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from omnigent.host.mcp_inventory import _servers_in, _summary
from omnigent.spec.parser import _discover_skills
from omnigent.spec.skill_sources import (
    _enabled_plugin_keys,
    _plugin_asset_id,
    _plugin_install_paths,
    _read_json,
    skill_source_context_from_env,
)
from omnigent.spec.types import SkillSpec

MAX_PLUGINS = 128
MAX_PLUGIN_ITEMS = 128
MAX_PLUGIN_NAME = 256
MAX_PLUGIN_DESCRIPTION = 1000


def _text(value: object, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    return "".join(c if c.isprintable() else " " for c in value).strip()[:limit]


def _plugin_skills(key: str, directory: Path) -> list[tuple[str, SkillSpec]]:
    return [
        (_plugin_asset_id(key, "skill", skill.skill_dir.relative_to(directory).as_posix()), skill)
        for skill in _discover_skills(directory / "skills", skipped=[])[:MAX_PLUGIN_ITEMS]
        if skill.skill_dir is not None
    ]


def discover_plugins() -> list[dict[str, object]]:
    """List installed plugins using the same user scope as the MCP inventory."""
    ctx = replace(
        skill_source_context_from_env(roots=(), harness="claude-native"),
        is_native=True,
    )
    enabled = _enabled_plugin_keys(ctx)
    plugins: list[dict[str, object]] = []
    for key, directory in _plugin_install_paths(ctx).items():
        name, _, marketplace = key.partition("@")
        if not name or not directory.is_dir():
            continue
        manifest = _read_json(directory / ".claude-plugin" / "plugin.json") or {}
        servers = dict(_servers_in(manifest))
        servers.update(_servers_in(_read_json(directory / ".mcp.json")))
        skills = _plugin_skills(key, directory)
        server_names = [
            server
            for server, config in servers.items()
            if _summary(server, config, "claude") is not None
        ][:MAX_PLUGIN_ITEMS]
        plugins.append(
            {
                "id": _plugin_asset_id(key, "plugin"),
                "harness": "claude",
                "name": _text(name, MAX_PLUGIN_NAME),
                "marketplace": _text(marketplace, MAX_PLUGIN_NAME),
                "version": _text(manifest.get("version"), MAX_PLUGIN_NAME),
                "description": _text(manifest.get("description"), MAX_PLUGIN_DESCRIPTION),
                "enabled": key in enabled,
                "skills": [_text(skill.name, MAX_PLUGIN_NAME) for _, skill in skills],
                "skill_entries": [
                    {"id": source_id, "name": _text(skill.name, MAX_PLUGIN_NAME)}
                    for source_id, skill in skills
                ],
                "mcp_servers": [_text(server, MAX_PLUGIN_NAME) for server in server_names],
                "mcp_entries": [
                    {
                        "id": _plugin_asset_id(key, "mcp", server),
                        "name": _text(server, MAX_PLUGIN_NAME),
                    }
                    for server in server_names
                ],
                "has_hooks": (directory / "hooks").is_dir() or bool(manifest.get("hooks")),
                "has_commands": (directory / "commands").is_dir()
                or bool(manifest.get("commands")),
            }
        )
        if len(plugins) >= MAX_PLUGINS:
            break
    return plugins


def discover_runtime_plugins(harness: str) -> list[dict[str, object]]:
    """Read host configuration only. Never execute plugin commands or return their settings."""
    import json
    import subprocess
    import tomllib

    rows: list[dict[str, object]] = []

    def add(name: object, enabled: bool, market: object = "", version: object = None) -> None:
        label = _text(name, MAX_PLUGIN_NAME)
        if not label or len(rows) >= MAX_PLUGINS:
            return
        source = _text(market, MAX_PLUGIN_NAME) or ""
        rows.append(
            {
                "id": _plugin_asset_id(f"{harness}:{label}@{source}", "plugin"),
                "name": label,
                "harness": harness,
                "enabled": enabled,
                "marketplace": source,
                "version": _text(version, MAX_PLUGIN_NAME),
                "skills": [],
                "mcp_servers": [],
                "has_hooks": False,
                "has_commands": False,
            }
        )

    if harness == "claude":
        return discover_plugins()
    if harness == "codex":
        from omnigent.inner.codex_executor import _codex_home_config_source_from_env

        path = _codex_home_config_source_from_env() / "config.toml"
        if path.is_file():
            plugins = tomllib.loads(path.read_text(encoding="utf-8")).get("plugins", {})
            for key, config in plugins.items():
                name, _, market = key.partition("@")
                if isinstance(config, dict) and isinstance(config.get("enabled"), bool):
                    add(name, config["enabled"], market)
    elif harness == "pi":
        import os

        agent_dir = (
            Path(os.environ["PI_CODING_AGENT_DIR"]).expanduser()
            if os.environ.get("PI_CODING_AGENT_DIR")
            else Path.home() / ".pi" / "agent"
        )
        settings = _read_json(agent_dir / "settings.json") or {}
        packages = settings.get("packages")
        for entry in packages if isinstance(packages, list) else []:
            source = entry.get("source") if isinstance(entry, dict) else entry
            if not isinstance(source, str) or not source:
                continue
            root = Path(source).expanduser()
            if not root.is_absolute():
                root = agent_dir / root
            manifest = _read_json(root / "package.json") or {}
            omnigent = manifest.get("omnigent")
            plugin_id = omnigent.get("pluginId") if isinstance(omnigent, dict) else None
            name = plugin_id if isinstance(plugin_id, str) and plugin_id else manifest.get("name")
            if isinstance(name, str) and name.startswith("@") and "/" in name:
                name = name.split("/", 1)[1]
            add(name, True, "omnigent", manifest.get("version"))
    elif harness == "antigravity":
        root = Path.home() / ".gemini" / "config" / "plugins"
        for directory in sorted(root.iterdir()) if root.is_dir() else []:
            enabled = (directory / "plugin.json").is_file()
            manifest = _read_json(
                directory / ("plugin.json" if enabled else "plugin.json.disabled")
            )
            if manifest is not None:
                add(directory.name, enabled, version=manifest.get("version"))
    elif harness == "hermes":
        from omnigent.harnesses.hermes_native.main import resolve_hermes_executable

        output = subprocess.run(
            [resolve_hermes_executable(), "plugins", "list", "--json"],
            check=True,
            capture_output=True,
            text=True,
            timeout=8,
            stdin=subprocess.DEVNULL,
        )
        items = json.loads(output.stdout)
        if not isinstance(items, list):
            raise ValueError("Invalid Hermes plugin inventory")
        for item in items:
            if isinstance(item, dict) and item.get("status") in ("enabled", "disabled"):
                add(item.get("name"), item["status"] == "enabled", version=item.get("version"))
    else:
        raise ValueError("Unsupported plugin runtime")
    return rows


def marketplace_plugins(harness: str, query: str) -> list[dict[str, object]]:
    """Search cached marketplace manifests without fetching or executing packages."""
    import re

    if harness == "claude":
        ctx = skill_source_context_from_env(roots=(), harness="claude-native")
        base = ctx.claude_config_dir or ctx.home / ".claude"
        catalogs = [(base / "plugins" / "marketplaces", ".claude-plugin/marketplace.json")]
    elif harness == "codex":
        from omnigent.inner.codex_executor import _codex_home_config_source_from_env

        base = _codex_home_config_source_from_env() / ".tmp"
        catalogs = [
            (base / key, ".agents/plugins/marketplace.json")
            for key in ("marketplaces", "bundled-marketplaces")
        ]
    else:
        raise ValueError("Runtime does not expose a local marketplace")
    safe = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}")
    rows: dict[str, dict[str, object]] = {}
    for root, manifest in catalogs:
        if not root.is_dir():
            continue
        for directory in sorted(root.iterdir())[:MAX_PLUGINS]:
            path = directory / manifest
            if not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
                continue
            if path.stat().st_size > 4_000_000:
                continue
            data = _read_json(path) or {}
            market = data.get("name")
            entries = data.get("plugins")
            if (
                not isinstance(market, str)
                or not safe.fullmatch(market)
                or not isinstance(entries, list)
            ):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                name = entry.get("name")
                if not isinstance(name, str) or not safe.fullmatch(name):
                    continue
                policy = entry.get("policy")
                if isinstance(policy, dict) and policy.get("installation") in (
                    "NOT_AVAILABLE",
                    "DISABLED",
                ):
                    continue
                key = f"{name}@{market}"
                if query.casefold() not in key.casefold():
                    continue
                rows[key] = {
                    "id": _plugin_asset_id(key, "plugin"),
                    "name": name,
                    "marketplace": market,
                    "harness": harness,
                    "description": _text(entry.get("description"), MAX_PLUGIN_DESCRIPTION),
                    "enabled": False,
                    "skills": [],
                    "mcp_servers": [],
                    "has_hooks": False,
                    "has_commands": False,
                }
                if len(rows) >= MAX_PLUGINS:
                    return list(rows.values())
    return list(rows.values())
