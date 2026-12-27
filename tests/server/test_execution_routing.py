"""Tests for CPU-aware execution offload routing (Codex + Antigravity only)."""

from omnigent.server.execution_routing import (
    EXECUTION_LABEL_KEY,
    OFFLOAD_REASON_LABEL_KEY,
    ExecutionOffloadPolicy,
    execution_labels,
    is_remote_subscription_eligible,
    normalize_harness_key,
    resolve_execution_target,
)


def test_only_codex_and_antigravity_are_eligible_for_subscription_remote() -> None:
    assert is_remote_subscription_eligible("codex") is True
    assert is_remote_subscription_eligible("codex-native") is True
    assert is_remote_subscription_eligible("antigravity") is True
    assert is_remote_subscription_eligible("agy") is True

    # Anthropic Claude and other harnesses stay strictly local/API-only
    assert is_remote_subscription_eligible("claude") is False
    assert is_remote_subscription_eligible("claude-code") is False
    assert is_remote_subscription_eligible("claude_native") is False
    assert is_remote_subscription_eligible("cursor") is False
    assert is_remote_subscription_eligible("pi") is False


def test_claude_always_stays_local_even_under_high_cpu_or_remote_mode() -> None:
    policy = ExecutionOffloadPolicy(mode="remote", cpu_threshold_percent=50, max_local_workers=1)
    decision = resolve_execution_target(
        policy=policy,
        harness="claude-code",
        cpu_percent=98.0,
        active_local_workers=5,
    )
    assert decision.target == "local"
    assert decision.offloaded is False
    assert decision.eligible_for_remote is False
    assert decision.reason == "harness_local_only"
    assert execution_labels(decision) == {EXECUTION_LABEL_KEY: "local"}


def test_auto_mode_offloads_codex_when_cpu_exceeds_threshold() -> None:
    policy = ExecutionOffloadPolicy(mode="auto", cpu_threshold_percent=80, max_local_workers=3)
    decision = resolve_execution_target(
        policy=policy,
        harness="codex",
        cpu_percent=91.2,
        active_local_workers=1,
    )
    assert decision.target == "remote"
    assert decision.offloaded is True
    assert decision.reason == "cpu_91%"
    assert execution_labels(decision) == {
        EXECUTION_LABEL_KEY: "remote",
        OFFLOAD_REASON_LABEL_KEY: "cpu_91%",
    }


def test_auto_mode_offloads_antigravity_when_local_worker_cap_hit() -> None:
    policy = ExecutionOffloadPolicy(mode="auto", cpu_threshold_percent=80, max_local_workers=3)
    decision = resolve_execution_target(
        policy=policy,
        harness="agy",
        cpu_percent=35.0,
        active_local_workers=3,
    )
    assert decision.target == "remote"
    assert decision.offloaded is True
    assert decision.reason == "workers_3"


def test_auto_mode_keeps_codex_local_when_host_has_headroom() -> None:
    policy = ExecutionOffloadPolicy(mode="auto", cpu_threshold_percent=80, max_local_workers=3)
    decision = resolve_execution_target(
        policy=policy,
        harness="codex",
        cpu_percent=42.0,
        active_local_workers=1,
    )
    assert decision.target == "local"
    assert decision.offloaded is False
    assert decision.reason is None


def test_respects_disabled_harness_toggle_in_policy() -> None:
    policy = ExecutionOffloadPolicy(
        mode="remote",
        enabled_remote_harnesses=frozenset({"codex"}),
    )
    assert (
        resolve_execution_target(policy=policy, harness="antigravity", cpu_percent=95.0).target
        == "local"
    )
    assert resolve_execution_target(policy=policy, harness="codex").target == "remote"
    assert normalize_harness_key("google-antigravity") == "antigravity"
