"""CPU-aware execution routing for subscription-backed remote sandboxes.

Strictly limits subscription-backed remote offload to ToS-compliant harnesses
(OpenAI Codex via SIWC / Codex Cloud and Google Antigravity via ``agy`` /
SDK / Remote Agents). Harnesses whose consumer subscriptions prohibit OAuth
proxying (such as Claude Code) always remain local/API-only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

ExecutionMode = Literal["local", "auto", "remote"]
ExecutionTarget = Literal["local", "remote"]

EXECUTION_LABEL_KEY = "omnigent.execution"
OFFLOAD_REASON_LABEL_KEY = "omnigent.offload_reason"

#: Canonical harness slugs eligible for subscription-backed remote offload.
REMOTE_SUBSCRIPTION_HARNESSES: frozenset[str] = frozenset({"codex", "antigravity"})

_HARNESS_ALIASES: dict[str, str] = {
    "codex": "codex",
    "codex-native": "codex",
    "openai-codex": "codex",
    "antigravity": "antigravity",
    "agy": "antigravity",
    "google-antigravity": "antigravity",
    "claude": "claude",
    "claude-code": "claude",
    "claude-native": "claude",
    "claude_native": "claude",
    "cursor": "cursor",
    "pi": "pi",
}


def normalize_harness_key(harness: str | None) -> str:
    """Normalize a raw harness or agent identifier into a canonical slug."""
    if not harness:
        return ""
    cleaned = harness.strip().lower().replace("_", "-")
    if cleaned in _HARNESS_ALIASES:
        return _HARNESS_ALIASES[cleaned]
    for prefix, canonical in (
        ("codex", "codex"),
        ("antigravity", "antigravity"),
        ("agy", "antigravity"),
        ("claude", "claude"),
        ("cursor", "cursor"),
    ):
        if cleaned.startswith(prefix):
            return canonical
    return cleaned


def is_remote_subscription_eligible(harness: str | None) -> bool:
    """Return True only for harnesses allowed to use subscription remote sandboxes."""
    return normalize_harness_key(harness) in REMOTE_SUBSCRIPTION_HARNESSES


@dataclass(frozen=True)
class ExecutionOffloadPolicy:
    """Project-level policy controlling Local vs. Auto CPU offload vs. Remote execution."""

    mode: ExecutionMode = "auto"
    cpu_threshold_percent: int = 80
    max_local_workers: int = 3
    enabled_remote_harnesses: frozenset[str] = REMOTE_SUBSCRIPTION_HARNESSES


@dataclass(frozen=True)
class ExecutionDecision:
    """Resolved execution target and audit metadata stamped on a session."""

    target: ExecutionTarget
    offloaded: bool
    reason: str | None
    eligible_for_remote: bool
    harness: str


def resolve_execution_target(
    *,
    policy: ExecutionOffloadPolicy,
    harness: str | None,
    cpu_percent: float | None = None,
    active_local_workers: int = 0,
) -> ExecutionDecision:
    """Resolve whether a delegated or new session should run locally or remotely.

    - Non-eligible harnesses (e.g. Claude Code) ALWAYS resolve to ``local`` so
      consumer OAuth subscriptions are never extracted or proxied.
    - Eligible harnesses (Codex, Antigravity) follow ``policy.mode``:
      * ``local`` -> always ``local``.
      * ``remote`` -> ``remote`` when enabled in ``policy.enabled_remote_harnesses``.
      * ``auto`` -> ``remote`` (with ``offloaded=True``) when local host CPU
        reaches ``cpu_threshold_percent`` or ``active_local_workers`` reaches
        ``max_local_workers``; otherwise ``local``.
    """
    canonical = normalize_harness_key(harness)
    eligible = canonical in REMOTE_SUBSCRIPTION_HARNESSES
    if not eligible:
        return ExecutionDecision(
            target="local",
            offloaded=False,
            reason="harness_local_only",
            eligible_for_remote=False,
            harness=canonical,
        )

    enabled = canonical in {normalize_harness_key(h) for h in policy.enabled_remote_harnesses}
    if not enabled or policy.mode == "local":
        return ExecutionDecision(
            target="local",
            offloaded=False,
            reason=None,
            eligible_for_remote=True,
            harness=canonical,
        )

    if policy.mode == "remote":
        return ExecutionDecision(
            target="remote",
            offloaded=False,
            reason="project_remote",
            eligible_for_remote=True,
            harness=canonical,
        )

    # Auto (CPU- and worker-load-aware offload)
    if cpu_percent is not None and cpu_percent >= policy.cpu_threshold_percent:
        return ExecutionDecision(
            target="remote",
            offloaded=True,
            reason=f"cpu_{round(cpu_percent)}%",
            eligible_for_remote=True,
            harness=canonical,
        )

    if policy.max_local_workers > 0 and active_local_workers >= policy.max_local_workers:
        return ExecutionDecision(
            target="remote",
            offloaded=True,
            reason=f"workers_{active_local_workers}",
            eligible_for_remote=True,
            harness=canonical,
        )

    return ExecutionDecision(
        target="local",
        offloaded=False,
        reason=None,
        eligible_for_remote=True,
        harness=canonical,
    )


def execution_labels(decision: ExecutionDecision) -> dict[str, str]:
    """Return session labels describing the resolved execution target and offload reason."""
    labels: dict[str, str] = {EXECUTION_LABEL_KEY: decision.target}
    if (decision.offloaded or decision.target == "remote") and decision.reason:
        labels[OFFLOAD_REASON_LABEL_KEY] = decision.reason
    return labels
