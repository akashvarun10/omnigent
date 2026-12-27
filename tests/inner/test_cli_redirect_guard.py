"""Unit tests for the PreToolUse CLI shell-out redirect guard."""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.inner.hook_scripts import subagent_router
from tests.inner.conftest import advertise_relay_tools


def _shell_payload(
    command: str,
    *,
    tool_name: str = "Bash",
    input_key: str = "command",
) -> dict[str, Any]:
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": tool_name,
        "tool_input": {input_key: command},
        "tool_use_id": "toolu_bash_1",
    }


# ── True positives: direct and wrapped harness CLI invocations ───────────────


@pytest.mark.parametrize(
    ("command", "expected_cli", "expected_label"),
    [
        # Direct invocations
        ('codex exec "fix the failing tests"', "codex", "Codex"),
        ('codex "refactor auth module"', "codex", "Codex"),
        ("codex", "codex", "Codex"),
        ("codex -m o3 'implement feature'", "codex", "Codex"),
        ('claude -p "review this diff"', "claude", "Claude Code"),
        ('claude --print "summarize changes"', "claude", "Claude Code"),
        ('claude "fix tests"', "claude", "Claude Code"),
        ('cursor agent "implement feature"', "cursor", "Cursor"),
        ('cursor-agent "implement feature"', "cursor-agent", "Cursor"),
        ('opencode run "fix lint"', "opencode", "OpenCode"),
        ('pi "edit utils.py"', "pi", "Pi"),
        ('kimi "analyze logs"', "kimi", "Kimi"),
        ("kiro-cli chat", "kiro-cli", "Kiro"),
        ('qwen "write unit tests"', "qwen", "Qwen"),
        ('hermes "run task"', "hermes", "Hermes"),
        ('devin "fix bug"', "devin", "Devin"),
        # Package runners
        ('npx codex exec "fix tests"', "codex", "Codex"),
        ('npx -y @openai/codex exec "fix tests"', "codex", "Codex"),
        ('npx @openai/codex@latest "fix tests"', "codex", "Codex"),
        ('bunx codex "fix tests"', "codex", "Codex"),
        ('pnpm dlx @openai/codex exec "fix tests"', "codex", "Codex"),
        ('yarn dlx codex "fix tests"', "codex", "Codex"),
        ('npm exec -- @anthropic-ai/claude-code -p "review"', "claude", "Claude Code"),
        ('uvx kimi-cli "hello"', "kimi", "Kimi"),
        # Path-qualified binaries
        ('/usr/local/bin/codex exec "fix"', "codex", "Codex"),
        ('./node_modules/.bin/claude -p "hi"', "claude", "Claude Code"),
        ('/opt/bin/codex.exe "fix"', "codex", "Codex"),
        # Chained / compound / multiline commands
        ('cd foo && codex exec "fix"', "codex", "Codex"),
        ('export FOO=1; claude -p "review"', "claude", "Claude Code"),
        ('echo "fix this" | codex exec -', "codex", "Codex"),
        ('git status || codex "fix"', "codex", "Codex"),
        ('(cd /repo && codex exec "fix")', "codex", "Codex"),
        ('cd /repo\ncodex exec "refactor auth"', "codex", "Codex"),
        ('if true; then codex exec "fix"; fi', "codex", "Codex"),
        # Env assignments & execution wrappers
        ('FOO=1 BAR="a b" codex exec "fix"', "codex", "Codex"),
        ('env FOO=1 codex exec "fix"', "codex", "Codex"),
        ('env -u FOO BAR=2 codex "fix"', "codex", "Codex"),
        ('timeout 60 codex exec "fix"', "codex", "Codex"),
        ('timeout -s KILL 5m codex exec "fix"', "codex", "Codex"),
        ('nohup codex exec "fix"', "codex", "Codex"),
        ('time codex exec "fix"', "codex", "Codex"),
        ('sudo -E codex exec "fix"', "codex", "Codex"),
        ('nice -n 10 codex exec "fix"', "codex", "Codex"),
        ('command codex exec "fix"', "codex", "Codex"),
        # Shell-in-shell
        ("bash -c 'codex exec \"fix\"'", "codex", "Codex"),
        ("sh -lc \"claude -p 'review'\"", "claude", "Claude Code"),
    ],
)
def test_detect_harness_cli_invocation_true_positives(
    command: str, expected_cli: str, expected_label: str
) -> None:
    assert subagent_router.detect_harness_cli_invocation(command) == (
        expected_cli,
        expected_label,
    )


# ── False-positive resistance ────────────────────────────────────────────────


@pytest.mark.parametrize(
    "command",
    [
        # Git commands mentioning harness names
        'git commit -m "fix codex"',
        'git commit -m "fix codex && claude"',
        "git log --grep=codex",
        "git diff omnigent/harnesses/codex_native/",
        # Existence / path lookups
        "which codex",
        "which claude",
        "command -v codex",
        "command -V claude",
        "type codex",
        "whereis codex",
        # Version / help / info queries
        "codex --version",
        "codex -V",
        "codex -v",
        "codex --help",
        "codex -h",
        "codex exec --help",
        "claude --version",
        "claude --help",
        "cursor --list-extensions",
        "cursor --install-extension ms-python.python",
        # Admin / auth / inspection subcommands
        "codex login",
        "codex logout",
        "codex auth status",
        "claude doctor",
        "claude config list",
        "claude mcp list",
        "opencode models",
        # Search / output / file inspection
        "rg codex",
        'rg "codex exec" omnigent/',
        "grep codex file.py",
        "echo codex",
        'echo "codex exec foo"',
        'printf "%s\\n" claude',
        "cat codex.md",
        "ls codex/",
        "ps aux | grep codex",
        # Package installation (not execution)
        "npm install -g @openai/codex",
        "pnpm add @openai/codex",
        "brew install codex",
        "pip install codex",
        # Go SQL migration tool collision (goose intentionally excluded)
        "goose up",
        "goose status",
        "goose down",
        # Comments, code strings, and normal dev commands
        '# codex exec "fix"\necho ok',
        'python3 -c \'print("codex && claude")\'',
        "pytest tests/inner/test_codex_harness.py",
        # Malformed shell syntax fails open
        'echo "unclosed quote codex',
        "",
        "   ",
    ],
)
def test_detect_harness_cli_invocation_false_positives(command: str) -> None:
    assert subagent_router.detect_harness_cli_invocation(command) is None


# ── Gating & deny reason formatting ──────────────────────────────────────────


def test_guard_denies_when_relay_advertises_sys_session_create(tmp_path: Path) -> None:
    advertise_relay_tools(tmp_path, "sys_session_create", "sys_agent_list")
    output = subagent_router.guard_cli_shell_out(
        _shell_payload('codex exec "fix tests"'),
        harness="claude-native",
        bridge_dir=tmp_path,
    )
    assert output is not None
    hook_out = output["hookSpecificOutput"]
    assert hook_out["hookEventName"] == "PreToolUse"
    assert hook_out["permissionDecision"] == "deny"
    reason = hook_out["permissionDecisionReason"]
    assert "mcp__omnigent__sys_session_create" in reason
    assert "mcp__omnigent__sys_agent_list" in reason
    assert "standalone=True" in reason
    assert "Kanban" in reason
    assert "`codex`" in reason


def test_guard_formats_namespaced_tool_for_codex_harness() -> None:
    output = subagent_router.guard_cli_shell_out(
        _shell_payload('claude -p "review"', tool_name="shell", input_key="cmd"),
        harness="codex-native",
        available_tools=frozenset({"sys_session_create"}),
    )
    assert output is not None
    reason = output["hookSpecificOutput"]["permissionDecisionReason"]
    assert "mcp__omnigent__" not in reason
    assert "sys_session_create(" in reason
    assert "omnigent.sys_session_create" in reason
    assert "standalone=True" in reason


def test_guard_fails_open_when_relay_file_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(subagent_router.ROUTER_DIR_ENV_VAR, raising=False)
    monkeypatch.delenv(subagent_router.BRIDGE_DIR_ENV_VAR, raising=False)
    assert (
        subagent_router.guard_cli_shell_out(
            _shell_payload('codex exec "fix"'),
            harness="claude-native",
            bridge_dir=tmp_path,
        )
        is None
    )


def test_guard_fails_open_when_relay_lacks_sys_session_create(tmp_path: Path) -> None:
    advertise_relay_tools(tmp_path, "sys_agent_list", "memory_search")
    assert (
        subagent_router.guard_cli_shell_out(
            _shell_payload('codex exec "fix"'),
            harness="claude-native",
            bridge_dir=tmp_path,
        )
        is None
    )


@pytest.mark.parametrize("env_value", ["0", "false", "FALSE", "no", "off"])
def test_guard_respects_env_opt_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_value: str
) -> None:
    advertise_relay_tools(tmp_path, "sys_session_create")
    monkeypatch.setenv(subagent_router.CLI_REDIRECT_GUARD_ENV_VAR, env_value)
    assert (
        subagent_router.guard_cli_shell_out(
            _shell_payload('codex exec "fix"'),
            harness="claude-native",
            bridge_dir=tmp_path,
        )
        is None
    )


@pytest.mark.parametrize("tool_name", ["Read", "Edit", "Agent", "Task", "mcp__omnigent__foo"])
def test_guard_ignores_non_shell_tools(tool_name: str) -> None:
    assert (
        subagent_router.guard_cli_shell_out(
            _shell_payload('codex exec "fix"', tool_name=tool_name),
            harness="claude-native",
            available_tools=frozenset({"sys_session_create"}),
        )
        is None
    )


@pytest.mark.parametrize("tool_name", ["Bash", "bash", "shell", "shell_command", "exec_command"])
def test_guard_accepts_all_shell_tool_names(tool_name: str) -> None:
    output = subagent_router.guard_cli_shell_out(
        _shell_payload('codex exec "fix"', tool_name=tool_name),
        harness="claude-native",
        available_tools=frozenset({"sys_session_create"}),
    )
    assert output is not None
    assert output["hookSpecificOutput"]["permissionDecision"] == "deny"


# ── CLI entrypoint & bridge.py generated shell command ───────────────────────


def test_run_cli_guard_main_emits_deny_json_on_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    advertise_relay_tools(tmp_path, "sys_session_create")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_shell_payload('codex exec "hi"'))))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    rc = subagent_router._main(
        ["cli-guard", "--bridge-dir", str(tmp_path), "--harness", "claude-native"]
    )
    assert rc == 0
    decoded = json.loads(out.getvalue())
    assert decoded["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "mcp__omnigent__sys_session_create" in decoded["hookSpecificOutput"][
        "permissionDecisionReason"
    ]


def test_bridge_generated_cli_guard_hook_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.harnesses.claude_native.bridge import (
        CLAUDE_CLI_GUARD_TOOL_MATCHER,
        build_hook_settings,
        prepare_bridge_dir,
    )

    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path)
    bridge_dir = prepare_bridge_dir("conv_cli_guard", bridge_id="bridge_cli", workspace=tmp_path)
    settings = build_hook_settings(bridge_dir, ap_server_url="http://127.0.0.1:8787")

    bash_entries = [
        entry
        for entry in settings["hooks"]["PreToolUse"]
        if entry.get("matcher") == CLAUDE_CLI_GUARD_TOOL_MATCHER
    ]
    assert len(bash_entries) == 1
    command = bash_entries[0]["hooks"][0]["command"]

    # Without tool_relay.json: fast-path exits 0 with empty stdout.
    deny_payload = json.dumps(_shell_payload('codex exec "fix"')).encode("utf-8")
    res_no_relay = subprocess.run(
        ["sh", "-c", command], input=deny_payload, capture_output=True, check=False
    )
    assert res_no_relay.returncode == 0
    assert res_no_relay.stdout == b""

    # With tool_relay.json advertising sys_session_create: denies codex exec, allows git status.
    advertise_relay_tools(bridge_dir, "sys_session_create", "sys_agent_list")
    res_deny = subprocess.run(
        ["sh", "-c", command], input=deny_payload, capture_output=True, check=False
    )
    assert res_deny.returncode == 0, res_deny.stderr
    parsed = json.loads(res_deny.stdout.decode("utf-8"))
    assert parsed["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "standalone=True" in parsed["hookSpecificOutput"]["permissionDecisionReason"]

    allow_payload = json.dumps(_shell_payload("git status")).encode("utf-8")
    res_allow = subprocess.run(
        ["sh", "-c", command], input=allow_payload, capture_output=True, check=False
    )
    assert res_allow.returncode == 0
    assert res_allow.stdout == b""


# ── ClaudeSDKExecutor in-process hook wiring ─────────────────────────────────


class _FakeHookMatcher:
    def __init__(self, *, matcher: str | None = None, hooks: list[Any], timeout: float) -> None:
        self.matcher = matcher
        self.hooks = hooks
        self.timeout = timeout


class _FakeSDK:
    HookMatcher = _FakeHookMatcher


class _FakeOptions:
    hooks: dict[str, list[Any]] | None = None


async def test_sdk_cli_redirect_guard_hook_denies_when_spawn_tool_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    monkeypatch.delenv(subagent_router.ROUTER_DIR_ENV_VAR, raising=False)
    monkeypatch.delenv(subagent_router.BRIDGE_DIR_ENV_VAR, raising=False)
    options = _FakeOptions()
    tools = [SimpleNamespace(name="sys_session_create"), SimpleNamespace(name="sys_agent_list")]
    ClaudeSDKExecutor()._install_cli_redirect_guard_hook(_FakeSDK(), options, tools)  # type: ignore[arg-type]

    assert options.hooks is not None
    matcher = options.hooks["PreToolUse"][0]
    assert matcher.matcher == subagent_router.BASH_TOOL_MATCHER
    callback = matcher.hooks[0]

    denied = await callback(_shell_payload('codex exec "fix"'), "toolu_1", {"signal": None})
    assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "mcp__omnigent__sys_session_create" in denied["hookSpecificOutput"][
        "permissionDecisionReason"
    ]
    assert await callback(_shell_payload("git status"), "toolu_2", {"signal": None}) == {}


def test_sdk_cli_redirect_guard_hook_skipped_without_spawn_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    monkeypatch.delenv(subagent_router.ROUTER_DIR_ENV_VAR, raising=False)
    monkeypatch.delenv(subagent_router.BRIDGE_DIR_ENV_VAR, raising=False)
    options = _FakeOptions()
    tools = [SimpleNamespace(name="memory_search")]
    ClaudeSDKExecutor()._install_cli_redirect_guard_hook(_FakeSDK(), options, tools)  # type: ignore[arg-type]
    assert options.hooks is None
