"""Plugin hub host adapters: install, rollback, credentials, and adapter contracts."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from omnigent.plugin_hub import adapters
from omnigent.plugin_hub.adapters import execute_plugin_action
from omnigent.plugin_hub.catalog import catalog_item

_ITEM = catalog_item("review-toolkit")
assert _ITEM is not None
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
    pi_dir = tmp_path / "pi"
    config_home = tmp_path / "omnigent"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_dir))
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))
    monkeypatch.setenv("PLUGIN_HUB_TEST_TOKEN", _SECRET)
    return {
        "bin": bin_dir,
        "claude": claude_dir,
        "pi": pi_dir,
        "config": config_home,
    }


def _install_action(harness: str, *, bot_id: str = _BOT_A, connection_id: str = _CONN_A):
    return execute_plugin_action(
        action="install",
        harness=harness,
        plugin_id="review-toolkit",
        bot_id=bot_id,
        connection_id=connection_id,
        auth_ref="env:PLUGIN_HUB_TEST_TOKEN",
    )


@pytest.mark.parametrize("harness", ["claude", "pi"])
def test_successful_install_and_read_only_probe(host_env: dict[str, Path], harness: str) -> None:
    result = _install_action(harness)
    assert result["status"] == "ok"
    health = result["health"]
    assert isinstance(health, dict)
    assert health["status"] == "ready"
    assert health["installed"] is True
    assert health["enabled"] is True
    assert health["auth"]["state"] == "valid"
    assert _SECRET not in json.dumps(result)

    config_path = host_env[harness] / "settings.json"
    before = config_path.read_text(encoding="utf-8")
    probe = execute_plugin_action(
        action="probe",
        harness=harness,
        plugin_id="review-toolkit",
        bot_id=_BOT_A,
        connection_id=_CONN_A,
        auth_ref="env:PLUGIN_HUB_TEST_TOKEN",
    )
    assert probe["status"] == "ready"
    assert config_path.read_text(encoding="utf-8") == before
    listed = execute_plugin_action(action="list", harness=harness, bot_id=_BOT_A)
    assert listed["status"] == "ok"
    assert any(
        row.get("name") == "review-toolkit" for row in listed["installed"] if isinstance(row, dict)
    )
    assert listed["connections"][0]["private"] is True


@pytest.mark.parametrize("harness", ["claude", "pi"])
def test_duplicate_install_is_idempotent(host_env: dict[str, Path], harness: str) -> None:
    first = _install_action(harness)
    assert first["status"] == "ok"
    settings_path = host_env[harness] / "settings.json"
    before = settings_path.read_text(encoding="utf-8")

    duplicate = _install_action(harness)
    assert duplicate["status"] == "already_installed"
    assert duplicate["health"]["status"] == "ready"
    assert settings_path.read_text(encoding="utf-8") == before
    state = json.loads((host_env["config"] / "plugin-hub" / "state.json").read_text())
    assert list(state["connections"]) == [_CONN_A]

    # A second bot connects to the already-installed plugin without reinstall.
    other_bot = _install_action(harness, bot_id=_BOT_B, connection_id=_CONN_B)
    assert other_bot["status"] == "already_installed"
    assert other_bot["health"]["status"] == "ready"
    assert settings_path.read_text(encoding="utf-8") == before
    state = json.loads((host_env["config"] / "plugin-hub" / "state.json").read_text())
    assert state["connections"][_CONN_B]["bot_id"] == _BOT_B


def test_missing_binary_fails_before_mutating(host_env: dict[str, Path], monkeypatch) -> None:
    (host_env["bin"] / "claude").unlink()
    monkeypatch.setenv("PATH", str(host_env["bin"]))
    result = _install_action("claude")
    assert result["status"] == "failed"
    assert "Missing required binary" in str(result["error"])
    assert "claude" in str(result["remedy"])
    assert not (host_env["claude"] / "plugins" / "installed_plugins.json").exists()
    probe = execute_plugin_action(
        action="probe",
        harness="claude",
        plugin_id="review-toolkit",
        bot_id=_BOT_A,
    )
    assert probe["status"] == "failed"
    assert probe["health"]["missing_binaries"] == ["claude"]
    assert "claude" in str(probe["health"]["remedy"])


def test_revoked_credential_reports_needs_sign_in_and_redacts(
    host_env: dict[str, Path], monkeypatch
) -> None:
    installed = _install_action("claude")
    assert installed["status"] == "ok"
    monkeypatch.delenv("PLUGIN_HUB_TEST_TOKEN")
    probe = execute_plugin_action(
        action="probe",
        harness="claude",
        plugin_id="review-toolkit",
        bot_id=_BOT_A,
    )
    assert probe["status"] == "needs_sign_in"
    assert probe["health"]["auth"]["state"] == "missing"
    assert "PLUGIN_HUB_TEST_TOKEN" in str(probe["health"]["remedy"])
    assert _SECRET not in json.dumps(probe)


def test_diagnostics_redact_secret_values(host_env: dict[str, Path], monkeypatch) -> None:
    def fail_copy(source: Path, target: Path) -> None:
        raise RuntimeError(f"copy failed token={_SECRET}")

    monkeypatch.setattr(adapters, "_copy_tree", fail_copy)
    result = _install_action("claude")
    assert result["status"] == "failed"
    payload = json.dumps(result)
    assert _SECRET not in payload
    assert "[redacted]" in payload
    assert result["rolled_back"] is True


def test_interrupted_upgrade_restores_previous_configuration(
    host_env: dict[str, Path], monkeypatch
) -> None:
    installed = _install_action("pi")
    assert installed["status"] == "ok"
    target = host_env["pi"] / "plugins" / "review-toolkit"
    marker = target / "local-marker.txt"
    marker.write_text("previous-version", encoding="utf-8")
    settings_path = host_env["pi"] / "settings.json"
    settings_before = settings_path.read_text(encoding="utf-8")

    original_register = adapters.PiPluginAdapter._register_installed

    def interrupt(self, item, install_target, *, enabled):
        original_register(self, item, install_target, enabled=enabled)
        raise RuntimeError("interrupted during upgrade")

    monkeypatch.setattr(adapters.PiPluginAdapter, "_register_installed", interrupt)
    result = execute_plugin_action(
        action="upgrade",
        harness="pi",
        plugin_id="review-toolkit",
        bot_id=_BOT_A,
        connection_id=_CONN_A,
    )
    assert result["status"] == "failed"
    assert result["rolled_back"] is True
    assert marker.read_text(encoding="utf-8") == "previous-version"
    assert settings_path.read_text(encoding="utf-8") == settings_before
    monkeypatch.setattr(adapters.PiPluginAdapter, "_register_installed", original_register)
    probe = execute_plugin_action(
        action="probe",
        harness="pi",
        plugin_id="review-toolkit",
        bot_id=_BOT_A,
    )
    assert probe["status"] == "ready"


def test_one_bot_cannot_use_another_bots_private_connection(
    host_env: dict[str, Path], monkeypatch
) -> None:
    assert _install_action("claude", bot_id=_BOT_A, connection_id=_CONN_A)["status"] == "ok"
    result = execute_plugin_action(
        action="upgrade",
        harness="claude",
        plugin_id="review-toolkit",
        bot_id=_BOT_B,
        connection_id=_CONN_A,
    )
    assert result["status"] == "forbidden"
    assert "another bot" in str(result["error"]).lower()
    probe = execute_plugin_action(
        action="probe",
        harness="claude",
        plugin_id="review-toolkit",
        bot_id=_BOT_B,
        connection_id=_CONN_A,
    )
    assert probe["status"] == "failed"
    assert "another bot" in str(probe["health"]["error"]).lower()


def test_unsupported_harness_operations_are_explicit(host_env: dict[str, Path]) -> None:
    del host_env
    result = execute_plugin_action(
        action="install",
        harness="codex",
        plugin_id="review-toolkit",
        bot_id=_BOT_A,
        connection_id=_CONN_A,
        auth_ref="env:PLUGIN_HUB_TEST_TOKEN",
    )
    assert result["status"] == "unsupported"
    assert "codex" in str(result["error"])
    probe = execute_plugin_action(
        action="probe",
        harness="hermes",
        plugin_id="review-toolkit",
        bot_id=_BOT_A,
    )
    assert probe["status"] == "unsupported"
    assert "hermes" in str(probe["health"]["error"])


def test_enable_disable_and_manual_rollback_contract(host_env: dict[str, Path]) -> None:
    assert _install_action("claude")["status"] == "ok"
    disabled = execute_plugin_action(
        action="disable",
        harness="claude",
        plugin_id="review-toolkit",
        bot_id=_BOT_A,
        connection_id=_CONN_A,
    )
    assert disabled["status"] == "ok"
    probe = execute_plugin_action(
        action="probe", harness="claude", plugin_id="review-toolkit", bot_id=_BOT_A
    )
    assert probe["status"] == "disabled"
    enabled = execute_plugin_action(
        action="enable",
        harness="claude",
        plugin_id="review-toolkit",
        bot_id=_BOT_A,
        connection_id=_CONN_A,
    )
    assert enabled["status"] == "ok"
    assert (
        execute_plugin_action(
            action="probe", harness="claude", plugin_id="review-toolkit", bot_id=_BOT_A
        )["status"]
        == "ready"
    )

    installed = execute_plugin_action(
        action="upgrade",
        harness="claude",
        plugin_id="review-toolkit",
        bot_id=_BOT_A,
        connection_id=_CONN_A,
    )
    assert installed["status"] == "ok"
    rolled_back = execute_plugin_action(
        action="rollback",
        harness="claude",
        plugin_id="review-toolkit",
        bot_id=_BOT_A,
        connection_id=_CONN_A,
    )
    assert rolled_back["status"] == "ok"
    assert rolled_back["health"]["status"] == "ready"
    del host_env
