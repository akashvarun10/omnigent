"""Launch-boundary tests proving plugins activate per bot for Claude Code and Pi."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from omnigent.entities.session_resources import SessionResourceView
from omnigent.harnesses.claude_native import bridge as claude_bridge
from omnigent.harnesses.claude_native import diagnostics as claude_diagnostics
from omnigent.harnesses.claude_native.bridge import bridge_dir_for_bridge_id
from omnigent.inner.datamodel import TerminalEnvSpec
from omnigent.plugin_hub.adapters import execute_plugin_action
from omnigent.plugin_hub.runtime import BOT_ID_LABEL_KEY
from omnigent.runner.native import orchestration
from omnigent.runner.native.orchestration import (
    _auto_create_pi_terminal,
    _PiNativeLaunchConfig,
)
from omnigent.runner.session_init_protocol import (
    SESSION_INIT_PROTOCOL_VERSION,
    RunnerSessionInitEnvelope,
    RunnerSessionInitSnapshot,
)
from tests.runner.helpers import NullServerClient

_BOT_A = "bot_alpha"
_BOT_B = "bot_beta"
_CONN_A = "pc_" + "a" * 32
_CONN_B = "pc_" + "b" * 32
_SECRET = "synthetic-plugin-secret"


def _fake_binary(bin_dir: Path, name: str) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    path = bin_dir / name
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


@pytest.fixture
def host_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    bin_dir = tmp_path / "bin"
    _fake_binary(bin_dir, "claude")
    _fake_binary(bin_dir, "pi")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    claude_dir = tmp_path / "claude"
    pi_dir = tmp_path / "pi-global"
    config_home = tmp_path / "omnigent"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_dir))
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))
    monkeypatch.setenv("PLUGIN_HUB_TEST_TOKEN", _SECRET)
    return {"bin": bin_dir, "claude": claude_dir, "pi": pi_dir, "config": config_home}


def _install(harness: str, *, bot_id: str = _BOT_A, connection_id: str = _CONN_A):
    return execute_plugin_action(
        action="install",
        harness=harness,
        plugin_id="review-toolkit",
        bot_id=bot_id,
        connection_id=connection_id,
        auth_ref="env:PLUGIN_HUB_TEST_TOKEN",
    )


def _session_init(session_id: str, workspace: Path, bot_id: str):
    return RunnerSessionInitEnvelope(
        protocol_version=SESSION_INIT_PROTOCOL_VERSION,
        server_version="test",
        session_id=session_id,
        agent_id="agent",
        snapshot=RunnerSessionInitSnapshot(
            created_at=0,
            updated_at=0,
            workspace=str(workspace),
            labels={BOT_ID_LABEL_KEY: bot_id},
        ),
    )


def _claude_settings_for_launch(
    monkeypatch: pytest.MonkeyPatch,
    *,
    session_id: str,
    workspace: Path,
    bot_id: str,
) -> dict[str, Any]:
    observed: dict[str, Any] = {}

    class Registry:
        terminal_registry = None

        def client_surface(self, _session_id: str) -> str:
            return "cli"

        async def launch_required_terminal(self, *, spec, prepare_terminal=None, **kwargs: object):
            del spec, prepare_terminal, kwargs
            settings_path = bridge_dir_for_bridge_id(session_id) / "claude-settings.json"
            observed.update(json.loads(settings_path.read_text(encoding="utf-8")))
            raise RuntimeError("stop after capturing settings")

    monkeypatch.setattr("omnigent.inference_config.load_runtime_inference_config", dict)
    monkeypatch.setattr("omnigent.config.load_effective_config", dict)
    monkeypatch.setattr(orchestration, "resolve_cli_binary", lambda _: None)
    monkeypatch.setattr(claude_diagnostics, "ClaudeDebugLogFollower", lambda _: Mock())
    with pytest.raises(RuntimeError, match="stop after capturing settings"):
        asyncio.run(
            orchestration._auto_create_claude_terminal(
                session_id,
                Registry(),  # type: ignore[arg-type]
                lambda *_args: None,
                server_client=AsyncMock(spec=httpx.AsyncClient),
                session_init=_session_init(session_id, workspace, bot_id),
                auth_token_factory=lambda: None,
                resolve_launch_config=AsyncMock(return_value=None),
            )
        )
    return observed


def test_claude_launch_activates_plugins_only_for_opted_in_bot(
    host_env: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _install("claude")["status"] == "ok"
    bridge_root = tmp_path / "claude-bridges"
    monkeypatch.setattr(claude_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_bridge, "_BRIDGE_ROOT", bridge_root)
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    bot_a_settings = _claude_settings_for_launch(
        monkeypatch, session_id="conv_claude_a", workspace=workspace, bot_id=_BOT_A
    )
    bot_b_settings = _claude_settings_for_launch(
        monkeypatch, session_id="conv_claude_b", workspace=workspace, bot_id=_BOT_B
    )
    assert bot_a_settings["enabledPlugins"]["review-toolkit@omnigent"] is True
    assert bot_b_settings["enabledPlugins"]["review-toolkit@omnigent"] is False
    # The user's global Claude settings are not globally enabled by the hub.
    global_settings = host_env["claude"] / "settings.json"
    assert not global_settings.exists()

    assert (
        execute_plugin_action(
            action="disable",
            harness="claude",
            plugin_id="review-toolkit",
            bot_id=_BOT_A,
            connection_id=_CONN_A,
        )["status"]
        == "ok"
    )
    disabled_settings = _claude_settings_for_launch(
        monkeypatch, session_id="conv_claude_a_off", workspace=workspace, bot_id=_BOT_A
    )
    assert disabled_settings["enabledPlugins"]["review-toolkit@omnigent"] is False


def test_pi_launch_activates_plugins_only_for_opted_in_bot(
    host_env: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import omnigent.harnesses.pi_native.bridge as pi_bridge
    import omnigent.harnesses.pi_native.credentials as pi_credentials
    import omnigent.harnesses.pi_native.main as pi_main
    from omnigent.entities.session_resources import SessionResourceView
    from omnigent.runner.resource_registry import SessionResourceRegistry

    global_agent = host_env["pi"]
    global_agent.mkdir(parents=True, exist_ok=True)
    global_settings = global_agent / "settings.json"
    global_settings.write_text(json.dumps({"packages": ["/existing/package"]}), encoding="utf-8")
    (global_agent / "auth.json").write_text('{"openai":"synthetic"}', encoding="utf-8")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr(pi_bridge, "_BRIDGE_ROOT", tmp_path / "pi-bridge")
    monkeypatch.setattr(pi_main, "resolve_pi_executable", lambda: "pi")
    monkeypatch.setattr(pi_main, "pi_version", lambda _command: None)
    monkeypatch.setattr(pi_credentials, "resolve_pi_native_provider", lambda **_kwargs: None)

    assert _install("pi")["status"] == "ok"
    target = str((global_agent / "plugins" / "review-toolkit").resolve())
    captured: dict[str, object] = {}

    class Registry(SessionResourceRegistry):
        terminal_registry = None

        async def launch_required_terminal(
            self,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: TerminalEnvSpec,
            *,
            cwd_override: str | None = None,
            sandbox_override: str | None = None,
            parent_os_env: Any = None,
            resource_role: str | None = None,
            prepare_terminal: Any = None,
        ) -> SessionResourceView:
            captured[session_id] = spec
            del terminal_name, session_key, cwd_override, sandbox_override
            del parent_os_env, resource_role, prepare_terminal
            return SessionResourceView(
                id=f"terminal_{session_id}",
                type="terminal",
                session_id=session_id,
                name="pi:main",
                metadata={"terminal_name": "pi", "session_key": "main", "running": True},
            )

    def launch_config(session_id: str, bot_id: str):
        async def provider(**_kwargs: object) -> _PiNativeLaunchConfig:
            return _PiNativeLaunchConfig(
                workspace=tmp_path,
                server_url="http://127.0.0.1:8000",
                terminal_launch_args=None,
                external_session_id=None,
                labels={BOT_ID_LABEL_KEY: bot_id},
            )

        return provider

    def run_launch(session_id: str, bot_id: str) -> TerminalEnvSpec:
        monkeypatch.setattr(
            "omnigent.runner.native.orchestration._pi_native_launch_config",
            launch_config(session_id, bot_id),
        )
        asyncio.run(
            _auto_create_pi_terminal(
                session_id,
                Registry(),  # type: ignore[arg-type]
                lambda _sid, _event: None,
                server_client=NullServerClient(),  # type: ignore[arg-type]
            )
        )
        return captured[session_id]  # type: ignore[return-value]

    spec_a = run_launch("conv_pi_a", _BOT_A)
    spec_b = run_launch("conv_pi_b", _BOT_B)
    assert "PI_CODING_AGENT_DIR" in spec_a.env
    assert "PI_CODING_AGENT_DIR" in spec_b.env
    settings_a = json.loads(
        (Path(spec_a.env["PI_CODING_AGENT_DIR"]) / "settings.json").read_text(encoding="utf-8")
    )
    settings_b = json.loads(
        (Path(spec_b.env["PI_CODING_AGENT_DIR"]) / "settings.json").read_text(encoding="utf-8")
    )
    assert settings_a["packages"] == ["/existing/package", target]
    assert settings_b["packages"] == ["/existing/package"]
    assert json.loads(global_settings.read_text(encoding="utf-8")) == {
        "packages": ["/existing/package"]
    }
    assert (Path(spec_a.env["PI_CODING_AGENT_DIR"]) / "auth.json").exists()
    assert (
        stat.S_IMODE((Path(spec_a.env["PI_CODING_AGENT_DIR"]) / "settings.json").stat().st_mode)
        == 0o600
    )

    assert (
        execute_plugin_action(
            action="disable",
            harness="pi",
            plugin_id="review-toolkit",
            bot_id=_BOT_A,
            connection_id=_CONN_A,
        )["status"]
        == "ok"
    )
    spec_off = run_launch("conv_pi_a_off", _BOT_A)
    settings_off = json.loads(
        (Path(spec_off.env["PI_CODING_AGENT_DIR"]) / "settings.json").read_text(encoding="utf-8")
    )
    assert settings_off["packages"] == ["/existing/package"]
