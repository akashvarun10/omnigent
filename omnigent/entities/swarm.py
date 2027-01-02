"""Agent swarm runs: dependency graphs delegated to specialist bots.

A swarm run turns one parent task into a validated DAG of nodes. Each node has
a role, task inputs, expected artifacts and acceptance checks; workers may ask
for an isolated git worktree so concurrent writes never share a checkout. The
run persists child state, heartbeats, artifacts, conflicts, spend and the
combined report so a restarted server can recover an interrupted branch.
"""

from __future__ import annotations

import hashlib
import math
import re
import time
import uuid
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_SWARM_NODES = 20
MAX_SWARM_PARALLELISM = 8
DEFAULT_SWARM_PARALLELISM = 2
MAX_SWARM_DELEGATION_DEPTH = 10
DEFAULT_SWARM_DELEGATION_DEPTH = 4
MAX_SWARM_SPEND_USD = 100.0
DEFAULT_SWARM_SPEND_USD = 5.0
MAX_SWARM_NODE_TIMEOUT_S = 86_400
DEFAULT_SWARM_NODE_TIMEOUT_S = 600
MAX_SWARM_OUTPUT_CHARS = 16_000
MAX_SWARM_TASK_CHARS = 8_000
MAX_SWARM_ARTIFACT_CONTENT_CHARS = 16_000
MAX_SWARM_ARTIFACTS_PER_NODE = 24
MAX_SWARM_CALLBACK_IDS = 500
MAX_SWARM_CONFLICTS = 100
MAX_SWARM_ATTEMPTS = 5

SwarmRole = Literal["planner", "worker", "reviewer", "specialist"]
SwarmNodeStatus = Literal[
    "pending",
    "waiting_for_approval",
    "running",
    "completed",
    "failed",
    "timed_out",
    "cancelled",
    "blocked",
]
SwarmRunStatus = Literal[
    "queued",
    "running",
    "waiting_for_approval",
    "needs_resolution",
    "completed",
    "partially_completed",
    "failed",
    "cancelled",
]

SWARM_ROLES: tuple[str, ...] = ("planner", "worker", "reviewer", "specialist")
ALLOWED_SWARM_PERMISSIONS: frozenset[str] = frozenset(
    {
        "read",
        "artifacts",
        "write_isolated",
        "shell",
        "network",
        "secrets",
        "deploy",
        "external_write",
    }
)
# Operations that can affect data or systems outside an isolated worktree.
SENSITIVE_SWARM_PERMISSIONS: frozenset[str] = frozenset(
    {"shell", "network", "secrets", "deploy", "external_write"}
)
DEFAULT_SWARM_PERMISSIONS: tuple[str, ...] = ("read", "artifacts")

_NODE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class InvalidSwarmGraphError(ValueError):
    """A swarm graph or run configuration fails validation."""


def normalize_artifact_path(path: object) -> str:
    """Check a relative artifact path used for attribution and conflict detection."""
    if not isinstance(path, str):
        raise InvalidSwarmGraphError("artifact path must be a string")
    cleaned = path.strip()
    if (
        not cleaned
        or len(cleaned) > 240
        or cleaned.startswith(("/", "./"))
        or "\\" in cleaned
        or "\x00" in cleaned
    ):
        raise InvalidSwarmGraphError(f"invalid artifact path {path!r}")
    parts = cleaned.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise InvalidSwarmGraphError(f"invalid artifact path {path!r}")
    return "/".join(parts)


def _clean_string_list(values: object, *, label: str, limit: int, max_chars: int) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list):
        raise InvalidSwarmGraphError(f"{label} must be a list of strings")
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            raise InvalidSwarmGraphError(f"{label} entries must be strings")
        cleaned = value.strip()
        if not cleaned:
            continue
        if len(cleaned) > max_chars:
            raise InvalidSwarmGraphError(f"{label} entries must be at most {max_chars} characters")
        if cleaned in seen:
            continue
        seen.add(cleaned)
        result.append(cleaned)
    if len(result) > limit:
        raise InvalidSwarmGraphError(f"{label} supports at most {limit} entries")
    return result


class SwarmNodeSpec(BaseModel):
    """One node in a swarm dependency graph."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=64)
    role: SwarmRole = "worker"
    name: str = Field(default="", max_length=120)
    task: str = Field(min_length=1, max_length=MAX_SWARM_TASK_CHARS)
    bot_id: str | None = Field(default=None, max_length=64)
    depends_on: list[str] = Field(default_factory=list, max_length=MAX_SWARM_NODES)
    inputs: list[str] = Field(default_factory=list, max_length=32)
    expected_artifacts: list[str] = Field(
        default_factory=list, max_length=MAX_SWARM_ARTIFACTS_PER_NODE
    )
    acceptance_checks: list[str] = Field(default_factory=list, max_length=32)
    permissions: list[str] = Field(default_factory=list, max_length=16)
    writes_workspace: bool = False
    timeout_seconds: int = Field(
        default=DEFAULT_SWARM_NODE_TIMEOUT_S, ge=1, le=MAX_SWARM_NODE_TIMEOUT_S
    )
    max_retries: int = Field(default=1, ge=0, le=MAX_SWARM_ATTEMPTS - 1)
    requires_approval: bool = False
    workspace: str | None = Field(default=None, max_length=1024)
    host_id: str | None = Field(default=None, max_length=128)

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        if not _NODE_ID_RE.fullmatch(value):
            raise ValueError(
                "node id must be lowercase letters, digits, '-' or '_' "
                "and start with a letter or digit"
            )
        return value

    @field_validator("task", "name")
    @classmethod
    def _strip_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("expected_artifacts")
    @classmethod
    def _validate_expected_artifacts(cls, value: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for item in value:
            path = normalize_artifact_path(item)
            if path not in seen:
                seen.add(path)
                normalized.append(path)
        return normalized

    @field_validator("inputs", "acceptance_checks")
    @classmethod
    def _validate_text_lists(cls, value: list[str], info: Any) -> list[str]:
        label = str(info.field_name).replace("_", " ")
        return _clean_string_list(value, label=label, limit=32, max_chars=1000)

    @field_validator("permissions")
    @classmethod
    def _validate_permissions(cls, value: list[str]) -> list[str]:
        cleaned = _clean_string_list(value, label="permissions", limit=16, max_chars=64)
        unknown = sorted(set(cleaned) - ALLOWED_SWARM_PERMISSIONS)
        if unknown:
            raise ValueError(f"unknown permissions: {', '.join(unknown)}")
        return cleaned

    @field_validator("depends_on")
    @classmethod
    def _validate_depends(cls, value: list[str]) -> list[str]:
        cleaned = _clean_string_list(
            value, label="depends_on", limit=MAX_SWARM_NODES, max_chars=64
        )
        for node_id in cleaned:
            if not _NODE_ID_RE.fullmatch(node_id):
                raise ValueError(f"invalid dependency node id {node_id!r}")
        return cleaned


def sensitive_permissions(node: SwarmNodeSpec) -> list[str]:
    """Permissions on *node* that are outside isolated read/artifact work."""
    found = set(node.permissions) & SENSITIVE_SWARM_PERMISSIONS
    if node.requires_approval:
        found.add("manual_approval")
    return sorted(found)


class SwarmGraph(BaseModel):
    """Validated swarm graph, including its stable topological order and depths."""

    model_config = ConfigDict(extra="forbid")

    nodes: list[SwarmNodeSpec]
    order: list[str] = Field(default_factory=list)
    depths: dict[str, int] = Field(default_factory=dict)
    max_depth: int = 0
    max_width: int = 0


def validate_swarm_graph(
    nodes: list[SwarmNodeSpec],
    *,
    max_delegation_depth: int,
    max_parallelism: int,
) -> SwarmGraph:
    """Validate a swarm graph: unique IDs, dependencies, acyclicity, depth and width."""
    if not nodes:
        raise InvalidSwarmGraphError("A swarm needs at least one node")
    if len(nodes) > MAX_SWARM_NODES:
        raise InvalidSwarmGraphError(f"A swarm supports at most {MAX_SWARM_NODES} nodes")
    if max_delegation_depth < 0 or max_delegation_depth > MAX_SWARM_DELEGATION_DEPTH:
        raise InvalidSwarmGraphError(
            f"max_delegation_depth must be between 0 and {MAX_SWARM_DELEGATION_DEPTH}"
        )
    if max_parallelism < 1 or max_parallelism > MAX_SWARM_PARALLELISM:
        raise InvalidSwarmGraphError(
            f"max_parallelism must be between 1 and {MAX_SWARM_PARALLELISM}"
        )

    by_id: dict[str, SwarmNodeSpec] = {}
    for node in nodes:
        if node.id in by_id:
            raise InvalidSwarmGraphError(f"duplicate node id {node.id!r}")
        by_id[node.id] = node
    for node in nodes:
        for dependency in node.depends_on:
            if dependency == node.id:
                raise InvalidSwarmGraphError(f"node {node.id!r} depends on itself")
            if dependency not in by_id:
                raise InvalidSwarmGraphError(
                    f"node {node.id!r} depends on unknown node {dependency!r}"
                )

    # Kahn topological sort, retaining input order where possible.
    indegree = {node.id: len(node.depends_on) for node in nodes}
    dependents: dict[str, list[str]] = {node.id: [] for node in nodes}
    for node in nodes:
        for dependency in node.depends_on:
            dependents[dependency].append(node.id)
    ready = [node.id for node in nodes if indegree[node.id] == 0]
    order: list[str] = []
    while ready:
        current = ready.pop(0)
        order.append(current)
        for child in dependents[current]:
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
    if len(order) != len(nodes):
        cycle_nodes = sorted(node_id for node_id in by_id if indegree[node_id] > 0)
        raise InvalidSwarmGraphError(f"swarm graph contains a cycle: {', '.join(cycle_nodes)}")

    depths: dict[str, int] = {}
    for node_id in order:
        deps = by_id[node_id].depends_on
        depths[node_id] = 0 if not deps else max(depths[dep] for dep in deps) + 1
    max_depth = max(depths.values()) if depths else 0
    if max_depth > max_delegation_depth:
        raise InvalidSwarmGraphError(
            f"delegation depth {max_depth} exceeds max_delegation_depth {max_delegation_depth}"
        )

    widths: dict[int, int] = {}
    for depth in depths.values():
        widths[depth] = widths.get(depth, 0) + 1
    return SwarmGraph(
        nodes=nodes,
        order=order,
        depths=depths,
        max_depth=max_depth,
        max_width=max(widths.values()) if widths else 0,
    )


class SwarmArtifactInput(BaseModel):
    """Artifact supplied by a child callback or a conflict resolution."""

    model_config = ConfigDict(extra="forbid")

    path: str
    content: str | None = None
    content_hash: str | None = Field(default=None, max_length=128)
    uri: str | None = Field(default=None, max_length=1024)
    patch: str | None = None
    storage_key: str | None = Field(default=None, max_length=512)
    branch: str | None = Field(default=None, max_length=256)

    @field_validator("path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        return normalize_artifact_path(value)

    def fingerprint(self) -> str:
        """Stable digest used to tell a conflicting file/patch from a duplicate."""
        if self.content_hash:
            return self.content_hash
        if self.patch is not None:
            return hashlib.sha256(self.patch.encode("utf-8")).hexdigest()
        if self.content is not None:
            return hashlib.sha256(self.content.encode("utf-8")).hexdigest()
        if self.uri:
            return hashlib.sha256(self.uri.encode("utf-8")).hexdigest()
        return hashlib.sha256(b"").hexdigest()


class SwarmArtifact(BaseModel):
    """An attributable artifact reference produced by one node."""

    model_config = ConfigDict(extra="forbid")

    id: str
    path: str
    fingerprint: str
    content: str | None = None
    patch: str | None = None
    uri: str | None = None
    storage_key: str | None = None
    branch: str | None = None
    node_id: str
    role: str
    session_id: str | None = None
    attempt: int = 1
    created_at: int


class SwarmCheckResult(BaseModel):
    """One acceptance check result reported by a node or reviewer."""

    model_config = ConfigDict(extra="forbid")

    check: str = Field(min_length=1, max_length=1000)
    passed: bool = False
    evidence: str = Field(default="", max_length=4000)
    uncertain: bool = False


class SwarmCallbackRequest(BaseModel):
    """A child's completion or failure callback for one node."""

    model_config = ConfigDict(extra="forbid")

    callback_id: str | None = Field(default=None, max_length=128)
    idempotency_key: str | None = Field(default=None, max_length=128)
    attempt: int | None = None
    status: Literal["completed", "failed"] = "completed"
    output: str = Field(default="", max_length=MAX_SWARM_OUTPUT_CHARS)
    artifacts: list[SwarmArtifactInput] = Field(
        default_factory=list, max_length=MAX_SWARM_ARTIFACTS_PER_NODE
    )
    spend_usd: float = Field(default=0.0, ge=0.0, le=1000.0)
    checks: list[SwarmCheckResult] = Field(default_factory=list, max_length=32)
    uncertain: bool = False
    accepted: bool | None = None
    error: str | None = Field(default=None, max_length=4000)

    @field_validator("spend_usd")
    @classmethod
    def _finite_spend(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("spend_usd must be finite")
        return value

    @model_validator(mode="after")
    def _check_status_fields(self) -> SwarmCallbackRequest:
        if self.status == "failed" and not (self.error or self.output):
            self.error = "worker reported failure"
        return self

    def resolved_callback_id(self) -> str:
        """Idempotency key: explicit id/key first, then a payload fingerprint."""
        explicit = (self.callback_id or self.idempotency_key or "").strip()
        if explicit:
            return explicit
        payload = self.model_dump(exclude={"callback_id", "idempotency_key"})
        canonical = repr(sorted(payload.items())).encode("utf-8")
        return "auto-" + hashlib.sha256(canonical).hexdigest()[:32]


class SwarmConflict(BaseModel):
    """Concurrent outputs for one artifact path that disagree."""

    model_config = ConfigDict(extra="forbid")

    id: str
    path: str
    node_ids: list[str]
    artifact_ids: list[str]
    fingerprints: dict[str, str]
    description: str
    status: Literal["open", "resolved"] = "open"
    created_at: int
    resolved_at: int | None = None
    resolved_by: str | None = None
    resolution: str | None = None
    chosen_artifact_id: str | None = None
    resolution_note: str | None = None
    merged_content: str | None = None


class SwarmNodeRun(BaseModel):
    """Persisted state of one node: spec, child session, heartbeat and output."""

    model_config = ConfigDict(extra="forbid")

    spec: SwarmNodeSpec
    status: SwarmNodeStatus = "pending"
    attempt: int = 0
    session_id: str | None = None
    exchange_id: str | None = None
    workspace: str | None = None
    isolated_workspace: bool = False
    started_at: int | None = None
    deadline_at: int | None = None
    finished_at: int | None = None
    heartbeat_at: int | None = None
    output: str = ""
    artifacts: list[SwarmArtifact] = Field(default_factory=list)
    checks: list[SwarmCheckResult] = Field(default_factory=list)
    uncertain: bool = False
    uncertainty_resolved: bool = False
    uncertainty_note: str | None = None
    accepted: bool | None = None
    review_resolved: bool = False
    review_note: str | None = None
    error: str | None = None
    spend_usd: float = 0.0
    approved: bool = False
    approved_by: str | None = None
    approved_at: int | None = None
    approval_note: str | None = None
    review_context: dict[str, Any] | None = None
    callback_ids: list[str] = Field(default_factory=list)

    @property
    def id(self) -> str:
        """This node's stable ID."""
        return self.spec.id


class SwarmSpend(BaseModel):
    """Spend rolled up for a run and retained in its report."""

    total_usd: float = 0.0
    cap_usd: float
    cap_exceeded: bool = False
    by_node: dict[str, float] = Field(default_factory=dict)


class SwarmReport(BaseModel):
    """Combined report: per-agent output, artifacts, incomplete work and spend."""

    status: str
    goal: str
    summary: str
    outputs: list[dict[str, Any]] = Field(default_factory=list)
    artifacts: list[SwarmArtifact] = Field(default_factory=list)
    acceptance_checks: list[dict[str, Any]] = Field(default_factory=list)
    review: dict[str, Any] | None = None
    incomplete_work: list[dict[str, Any]] = Field(default_factory=list)
    conflicts: list[SwarmConflict] = Field(default_factory=list)
    spend: SwarmSpend
    completed_nodes: int = 0
    total_nodes: int = 0
    generated_at: int = 0


class SwarmRun(BaseModel):
    """Persisted state of one swarm run."""

    model_config = ConfigDict(extra="forbid")

    id: str
    user_id: str
    workflow_id: str | None = None
    project_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    name: str = ""
    goal: str
    status: SwarmRunStatus = "queued"
    created_at: int
    updated_at: int
    heartbeat_at: int | None = None
    max_parallelism: int = DEFAULT_SWARM_PARALLELISM
    max_delegation_depth: int = DEFAULT_SWARM_DELEGATION_DEPTH
    max_spend_usd: float = DEFAULT_SWARM_SPEND_USD
    allowed_permissions: list[str] = Field(default_factory=lambda: list(ALLOWED_SWARM_PERMISSIONS))
    delegation_depth: int = 0
    parent_run_id: str | None = None
    parent_session_id: str | None = None
    nodes: dict[str, SwarmNodeRun] = Field(default_factory=dict)
    node_order: list[str] = Field(default_factory=list)
    depths: dict[str, int] = Field(default_factory=dict)
    conflicts: list[SwarmConflict] = Field(default_factory=list)
    processed_callbacks: list[str] = Field(default_factory=list)
    report: SwarmReport | None = None
    cancelled_at: int | None = None
    cancel_reason: str | None = None
    owner_instance_id: str | None = None
    version: int = 0
    last_error: str | None = None

    @property
    def total_spend_usd(self) -> float:
        """Total spend reported by all node attempts."""
        return round(sum(node.spend_usd for node in self.nodes.values()), 6)

    def spend(self) -> SwarmSpend:
        """Build the run's spend rollup."""
        total = self.total_spend_usd
        return SwarmSpend(
            total_usd=total,
            cap_usd=self.max_spend_usd,
            cap_exceeded=total > self.max_spend_usd,
            by_node={node_id: node.spend_usd for node_id, node in self.nodes.items()},
        )


class SwarmRunCreateRequest(BaseModel):
    """Request body for starting a swarm run."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="", max_length=120)
    goal: str = Field(min_length=1, max_length=MAX_SWARM_TASK_CHARS)
    workflow_id: str | None = None
    project_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    nodes: list[SwarmNodeSpec] = Field(min_length=1, max_length=MAX_SWARM_NODES)
    max_parallelism: int = Field(default=DEFAULT_SWARM_PARALLELISM, ge=1, le=MAX_SWARM_PARALLELISM)
    max_delegation_depth: int = Field(
        default=DEFAULT_SWARM_DELEGATION_DEPTH, ge=0, le=MAX_SWARM_DELEGATION_DEPTH
    )
    max_spend_usd: float = Field(default=DEFAULT_SWARM_SPEND_USD, gt=0, le=MAX_SWARM_SPEND_USD)
    allowed_permissions: list[str] = Field(default_factory=lambda: list(ALLOWED_SWARM_PERMISSIONS))
    parent_run_id: str | None = None
    parent_session_id: str | None = None
    delegation_depth: int = Field(default=0, ge=0, le=MAX_SWARM_DELEGATION_DEPTH)

    @field_validator("max_spend_usd")
    @classmethod
    def _finite_cap(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("max_spend_usd must be finite")
        return value

    @field_validator("allowed_permissions")
    @classmethod
    def _validate_allowed_permissions(cls, value: list[str]) -> list[str]:
        cleaned = _clean_string_list(value, label="allowed_permissions", limit=16, max_chars=64)
        unknown = sorted(set(cleaned) - ALLOWED_SWARM_PERMISSIONS)
        if unknown:
            raise ValueError(f"unknown permissions: {', '.join(unknown)}")
        return cleaned

    @field_validator("goal")
    @classmethod
    def _strip_goal(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("goal cannot be empty")
        return cleaned


class SwarmRetryRequest(BaseModel):
    """Optional body for retrying one failed branch."""

    model_config = ConfigDict(extra="forbid")

    include_dependents: bool = True


class SwarmApprovalRequest(BaseModel):
    """Explicit approval for a sensitive node before it can spawn a child."""

    model_config = ConfigDict(extra="forbid")

    note: str = Field(default="", max_length=1000)


class SwarmNodeResolveRequest(BaseModel):
    """Resolve an uncertain result or a rejected review before consolidation."""

    model_config = ConfigDict(extra="forbid")

    accepted: bool = True
    note: str = Field(default="", max_length=1000)


class SwarmConflictResolveRequest(BaseModel):
    """Resolve conflicting patches for one artifact path."""

    model_config = ConfigDict(extra="forbid")

    resolution: Literal["choose", "merge", "dismiss"] = "choose"
    artifact_id: str | None = None
    content: str | None = Field(default=None, max_length=MAX_SWARM_ARTIFACT_CONTENT_CHARS)
    note: str = Field(default="", max_length=1000)

    @model_validator(mode="after")
    def _check_resolution(self) -> SwarmConflictResolveRequest:
        if self.resolution == "choose" and not self.artifact_id:
            raise ValueError("artifact_id is required when choosing a conflicting artifact")
        if self.resolution == "merge" and self.content is None:
            raise ValueError("content is required when merging conflicting artifacts")
        return self


class SwarmCallbackResult(BaseModel):
    """Outcome returned for one child callback."""

    duplicate: bool = False
    ignored: bool = False
    reason: str | None = None
    run: SwarmRun


def new_swarm_run_id() -> str:
    """Allocate a swarm run ID."""
    return "swm_" + uuid.uuid4().hex


def new_node_artifact_id() -> str:
    """Allocate an artifact ID."""
    return "sart_" + uuid.uuid4().hex


def new_conflict_id() -> str:
    """Allocate a conflict ID."""
    return "sconf_" + uuid.uuid4().hex


def build_review_context(run: SwarmRun, node_id: str) -> dict[str, Any]:
    """Give a reviewer the exact upstream artifacts and acceptance criteria."""
    node = run.nodes[node_id]
    dependencies = set(node.spec.depends_on)
    included: set[str] = set()
    pending = list(dependencies)
    while pending:
        current = pending.pop()
        if current in included or current not in run.nodes:
            continue
        included.add(current)
        pending.extend(run.nodes[current].spec.depends_on)

    artifacts: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    scoped_nodes = included if node.spec.role == "reviewer" and included else set(run.nodes)
    for candidate_id in run.node_order:
        if candidate_id not in scoped_nodes:
            continue
        candidate = run.nodes[candidate_id]
        for artifact in candidate.artifacts:
            artifacts.append(
                {
                    "id": artifact.id,
                    "node_id": candidate_id,
                    "role": candidate.spec.role,
                    "path": artifact.path,
                    "fingerprint": artifact.fingerprint,
                    "content": artifact.content,
                    "patch": artifact.patch,
                    "uri": artifact.uri,
                    "branch": artifact.branch,
                    "session_id": artifact.session_id,
                }
            )
        for check in candidate.spec.acceptance_checks:
            checks.append({"node_id": candidate_id, "check": check})
    # A reviewer's own criteria are part of what it must verify.
    for check in node.spec.acceptance_checks:
        checks.append({"node_id": node_id, "check": check})
    return {
        "goal": run.goal,
        "node_id": node_id,
        "acceptance_checks": checks,
        "artifacts": artifacts,
        "open_conflicts": [c.model_dump() for c in run.conflicts if c.status == "open"],
    }


def refresh_run_state(run: SwarmRun, *, now_ts: int | None = None) -> SwarmRun:
    """Recompute the run status and combined report from its node states."""
    now = int(time.time()) if now_ts is None else now_ts
    run.updated_at = now
    run.report = build_report(run, now_ts=now)

    if run.cancelled_at is not None:
        run.status = "cancelled"
        return run

    open_conflicts = [conflict for conflict in run.conflicts if conflict.status == "open"]
    uncertain_nodes = [
        node
        for node in run.nodes.values()
        if node.status == "completed" and node.uncertain and not node.uncertainty_resolved
    ]
    rejected_reviews = [
        node
        for node in run.nodes.values()
        if node.status == "completed"
        and node.spec.role == "reviewer"
        and (node.accepted is False or any(not check.passed for check in node.checks))
        and not node.review_resolved
    ]
    if open_conflicts or uncertain_nodes or rejected_reviews:
        run.status = "needs_resolution"
        return run

    statuses = [node.status for node in run.nodes.values()]
    if all(status == "completed" for status in statuses):
        run.status = "completed"
        return run
    if any(status == "running" for status in statuses):
        run.status = "running"
        return run

    # A pending node is runnable unless blocked by a failed/timed-out dependency.
    has_ready = False
    for node_id in run.node_order:
        node = run.nodes[node_id]
        if node.status == "waiting_for_approval":
            run.status = "waiting_for_approval"
            return run
        if node.status != "pending":
            continue
        dependencies = [run.nodes[dep].status for dep in node.spec.depends_on]
        if all(status == "completed" for status in dependencies):
            has_ready = True
        elif any(
            status in ("failed", "timed_out", "cancelled", "blocked") for status in dependencies
        ):
            node.status = "blocked"
            node.error = "An upstream dependency did not complete"
    if has_ready:
        run.status = "running"
        return run

    completed_count = sum(1 for status in statuses if status == "completed")
    if completed_count:
        run.status = "partially_completed"
    elif any(status == "waiting_for_approval" for status in statuses):
        run.status = "waiting_for_approval"
    else:
        run.status = "failed"
    return run


def build_report(run: SwarmRun, *, now_ts: int | None = None) -> SwarmReport:
    """Assemble per-agent output, artifacts, incomplete work and spend."""
    now = int(time.time()) if now_ts is None else now_ts
    outputs: list[dict[str, Any]] = []
    artifacts: list[SwarmArtifact] = []
    checks: list[dict[str, Any]] = []
    incomplete: list[dict[str, Any]] = []
    review: dict[str, Any] | None = None
    for node_id in run.node_order:
        node = run.nodes[node_id]
        node_checks = [
            {
                "node_id": node_id,
                "role": node.spec.role,
                "check": check.check,
                "passed": check.passed,
                "evidence": check.evidence,
                "uncertain": check.uncertain,
            }
            for check in node.checks
        ]
        checks.extend(node_checks)
        outputs.append(
            {
                "node_id": node_id,
                "role": node.spec.role,
                "name": node.spec.name or node_id,
                "status": node.status,
                "attempt": node.attempt,
                "output": node.output,
                "session_id": node.session_id,
                "workspace": node.workspace,
                "isolated_workspace": node.isolated_workspace,
                "uncertain": node.uncertain,
                "uncertainty_resolved": node.uncertainty_resolved,
                "accepted": node.accepted,
                "checks": node_checks,
                "spend_usd": node.spend_usd,
                "error": node.error,
                "artifact_ids": [artifact.id for artifact in node.artifacts],
            }
        )
        artifacts.extend(node.artifacts)
        if node.status != "completed":
            incomplete.append(
                {
                    "node_id": node_id,
                    "role": node.spec.role,
                    "status": node.status,
                    "error": node.error,
                    "reason": node.error or f"node {node.status}",
                }
            )
        if node.spec.role == "reviewer":
            review = {
                "node_id": node_id,
                "status": node.status,
                "accepted": node.accepted,
                "uncertain": node.uncertain,
                "uncertainty_resolved": node.uncertainty_resolved,
                "review_resolved": node.review_resolved,
                "output": node.output,
                "checks": node_checks,
                "review_context": node.review_context,
            }

    completed_count = sum(1 for node in run.nodes.values() if node.status == "completed")
    total_nodes = len(run.nodes)
    open_conflicts = [conflict for conflict in run.conflicts if conflict.status == "open"]
    if completed_count == total_nodes and not open_conflicts and run.cancelled_at is None:
        summary = f"Completed {completed_count}/{total_nodes} nodes."
    elif run.cancelled_at is not None:
        summary = f"Cancelled after {completed_count}/{total_nodes} nodes completed."
    else:
        summary = (
            f"{completed_count}/{total_nodes} nodes completed; "
            f"{len(incomplete)} incomplete, {len(open_conflicts)} open conflicts."
        )
    return SwarmReport(
        status=run.status,
        goal=run.goal,
        summary=summary,
        outputs=outputs,
        artifacts=artifacts,
        acceptance_checks=checks,
        review=review,
        incomplete_work=incomplete,
        conflicts=list(run.conflicts),
        spend=run.spend(),
        completed_nodes=completed_count,
        total_nodes=total_nodes,
        generated_at=now,
    )
