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
    assert not config_path.exists()
    target = (
        host_env["claude"] / "plugins" / "cache" / "omnigent" / "review-toolkit"
        if harness == "claude"
        else host_env["pi"] / "plugins" / "review-toolkit"
    )
    before = (target / "package.json").read_text(encoding="utf-8")
    probe = execute_plugin_action(
        action="probe",
        harness=harness,
        plugin_id="review-toolkit",
        bot_id=_BOT_A,
        connection_id=_CONN_A,
        auth_ref="env:PLUGIN_HUB_TEST_TOKEN",
    )
    assert probe["status"] == "ready"
    assert (target / "package.json").read_text(encoding="utf-8") == before
    assert not config_path.exists()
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
    assert not settings_path.exists()

    duplicate = _install_action(harness)
    assert duplicate["status"] == "already_installed"
    assert duplicate["health"]["status"] == "ready"
    assert not settings_path.exists()
    state = json.loads((host_env["config"] / "plugin-hub" / "state.json").read_text())
    assert list(state["connections"]) == [_CONN_A]

    # A second bot connects to the already-installed plugin without reinstall.
    other_bot = _install_action(harness, bot_id=_BOT_B, connection_id=_CONN_B)
    assert other_bot["status"] == "already_installed"
    assert other_bot["health"]["status"] == "ready"
    assert not settings_path.exists()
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
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps({"packages": ["/existing/pkg"]}), encoding="utf-8")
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


def test_invalid_existing_config_fails_closed_without_overwrite(
    host_env: dict[str, Path],
) -> None:
    claude = host_env["claude"]
    claude.mkdir(parents=True, exist_ok=True)
    settings = claude / "settings.json"
    settings.write_text("{not-json", encoding="utf-8")
    result = _install_action("claude")
    assert result["status"] == "failed"
    assert "not valid JSON" in str(result["error"])
    assert settings.read_text(encoding="utf-8") == "{not-json"
    assert not (claude / "plugins" / "cache" / "omnigent" / "review-toolkit").exists()

    settings.unlink()
    installed = claude / "plugins" / "installed_plugins.json"
    installed.parent.mkdir(parents=True, exist_ok=True)
    installed.write_text("[]", encoding="utf-8")
    result = _install_action("claude")
    assert result["status"] == "failed"
    assert "JSON object" in str(result["error"])
    assert installed.read_text(encoding="utf-8") == "[]"

    installed.unlink()
    settings.write_text(json.dumps({"enabledPlugins": "bad"}), encoding="utf-8")
    result = _install_action("claude")
    assert result["status"] == "failed"
    assert "enabledPlugins" in str(result["error"])
    assert json.loads(settings.read_text(encoding="utf-8")) == {"enabledPlugins": "bad"}

    pi_settings = host_env["pi"] / "settings.json"
    pi_settings.parent.mkdir(parents=True, exist_ok=True)
    pi_settings.write_text("{broken", encoding="utf-8")
    result = _install_action("pi")
    assert result["status"] == "failed"
    assert "not valid JSON" in str(result["error"])
    assert pi_settings.read_text(encoding="utf-8") == "{broken"
    assert not (host_env["pi"] / "plugins" / "review-toolkit").exists()


def test_install_preserves_unrelated_entries_and_rollback_merges(
    host_env: dict[str, Path],
) -> None:
    claude = host_env["claude"]
    claude.mkdir(parents=True, exist_ok=True)
    settings_path = claude / "settings.json"
    installed_path = claude / "plugins" / "installed_plugins.json"
    installed_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(
        json.dumps({"enabledPlugins": {"other@market": True}, "theme": "dark"}),
        encoding="utf-8",
    )
    installed_path.write_text(
        json.dumps({"plugins": {"other@market": [{"installPath": "/tmp/other"}]}}),
        encoding="utf-8",
    )

    result = _install_action("claude")
    assert result["status"] == "ok"
    installed_after = json.loads(installed_path.read_text(encoding="utf-8"))
    assert set(installed_after["plugins"]) == {"other@market", "review-toolkit@omnigent"}
    settings_after = json.loads(settings_path.read_text(encoding="utf-8"))
    assert settings_after == {"enabledPlugins": {"other@market": True}, "theme": "dark"}

    state_path = host_env["config"] / "plugin-hub" / "state.json"
    backup_meta = (
        host_env["config"] / "plugin-hub" / "backups" / "claude" / "review-toolkit" / _BOT_A
    )
    assert stat.S_IMODE(state_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(installed_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(backup_meta.stat().st_mode) == 0o700
    assert stat.S_IMODE((backup_meta / "backup.json").stat().st_mode) == 0o600

    rolled_back = execute_plugin_action(
        action="rollback",
        harness="claude",
        plugin_id="review-toolkit",
        bot_id=_BOT_A,
        connection_id=_CONN_A,
    )
    assert rolled_back["status"] == "ok"
    installed_final = json.loads(installed_path.read_text(encoding="utf-8"))
    assert installed_final["plugins"] == {"other@market": [{"installPath": "/tmp/other"}]}
    settings_final = json.loads(settings_path.read_text(encoding="utf-8"))
    assert settings_final == {"enabledPlugins": {"other@market": True}, "theme": "dark"}


def test_rollback_refuses_intervening_plugin_edits(host_env: dict[str, Path]) -> None:
    assert _install_action("claude")["status"] == "ok"
    installed_path = host_env["claude"] / "plugins" / "installed_plugins.json"
    data = json.loads(installed_path.read_text(encoding="utf-8"))
    data["plugins"]["review-toolkit@omnigent"][0]["version"] = "9.9.9"
    installed_path.write_text(json.dumps(data), encoding="utf-8")

    result = execute_plugin_action(
        action="rollback",
        harness="claude",
        plugin_id="review-toolkit",
        bot_id=_BOT_A,
        connection_id=_CONN_A,
    )
    assert result["status"] == "failed"
    assert "refusing to overwrite later changes" in str(result["error"])
    assert (
        json.loads(installed_path.read_text(encoding="utf-8"))["plugins"][
            "review-toolkit@omnigent"
        ][0]["version"]
        == "9.9.9"
    )

    assert _install_action("pi", bot_id=_BOT_B, connection_id=_CONN_B)["status"] == "ok"
    marker = host_env["pi"] / "plugins" / "review-toolkit" / "intervening.txt"
    marker.write_text("keep-me", encoding="utf-8")
    pi_rollback = execute_plugin_action(
        action="rollback",
        harness="pi",
        plugin_id="review-toolkit",
        bot_id=_BOT_B,
        connection_id=_CONN_B,
    )
    assert pi_rollback["status"] == "failed"
    assert "refusing to overwrite later changes" in str(pi_rollback["error"])
    assert marker.read_text(encoding="utf-8") == "keep-me"


def test_rollback_cannot_remove_another_bots_plugin_state(host_env: dict[str, Path]) -> None:
    assert _install_action("claude", bot_id=_BOT_A, connection_id=_CONN_A)["status"] == "ok"
    assert (
        _install_action("claude", bot_id=_BOT_B, connection_id=_CONN_B)["status"]
        == "already_installed"
    )

    result = execute_plugin_action(
        action="rollback",
        harness="claude",
        plugin_id="review-toolkit",
        bot_id=_BOT_A,
        connection_id=_CONN_A,
    )
    assert result["status"] == "failed"
    assert "Another bot" in str(result["error"])
    state = json.loads((host_env["config"] / "plugin-hub" / "state.json").read_text())
    assert state["connections"][_CONN_B]["bot_id"] == _BOT_B
    assert state["connections"][_CONN_B]["enabled"] is True
    assert (host_env["claude"] / "plugins" / "cache" / "omnigent" / "review-toolkit").is_dir()


def test_host_mutations_are_serialized(host_env: dict[str, Path], monkeypatch) -> None:
    import threading
    import time

    original = adapters._copy_tree

    def slow_copy(source: Path, target: Path) -> None:
        time.sleep(0.05)
        original(source, target)

    monkeypatch.setattr(adapters, "_copy_tree", slow_copy)
    barrier = threading.Barrier(2)
    results: dict[str, dict[str, object]] = {}

    def worker(bot_id: str, connection_id: str) -> None:
        barrier.wait()
        results[bot_id] = execute_plugin_action(
            action="install",
            harness="claude",
            plugin_id="review-toolkit",
            bot_id=bot_id,
            connection_id=connection_id,
            auth_ref="env:PLUGIN_HUB_TEST_TOKEN",
        )

    threads = [
        threading.Thread(target=worker, args=(_BOT_A, _CONN_A)),
        threading.Thread(target=worker, args=(_BOT_B, _CONN_B)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()
    assert {result["status"] for result in results.values()} <= {"ok", "already_installed"}
    state = json.loads((host_env["config"] / "plugin-hub" / "state.json").read_text())
    assert set(state["connections"]) == {_CONN_A, _CONN_B}
    assert {state["connections"][key]["bot_id"] for key in (_CONN_A, _CONN_B)} == {
        _BOT_A,
        _BOT_B,
    }


def test_existing_user_wide_install_is_preserved(host_env: dict[str, Path]) -> None:
    claude = host_env["claude"]
    target = claude / "plugins" / "cache" / "omnigent" / "review-toolkit"
    target.mkdir(parents=True, exist_ok=True)
    (target / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (target / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "review-toolkit", "version": "1.0.0"}), encoding="utf-8"
    )
    installed_path = claude / "plugins" / "installed_plugins.json"
    installed_path.write_text(
        json.dumps({"plugins": {"review-toolkit@omnigent": [{"installPath": str(target)}]}}),
        encoding="utf-8",
    )
    settings_path = claude / "settings.json"
    settings_path.write_text(
        json.dumps({"enabledPlugins": {"review-toolkit@omnigent": True}, "theme": "dark"}),
        encoding="utf-8",
    )

    result = _install_action("claude")
    assert result["status"] == "already_installed"
    assert json.loads(settings_path.read_text(encoding="utf-8")) == {
        "enabledPlugins": {"review-toolkit@omnigent": True},
        "theme": "dark",
    }
    state = json.loads((host_env["config"] / "plugin-hub" / "state.json").read_text())
    installation = state["installations"]["claude:review-toolkit"]
    assert installation["global_enabled_before"] is True
    assert state["connections"][_CONN_A]["bot_id"] == _BOT_A
