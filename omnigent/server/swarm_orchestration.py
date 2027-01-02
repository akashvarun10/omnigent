"""Orchestration for agent swarm runs.

The service owns scheduling, timeout reaping, callbacks, conflict detection,
cancellation, retries, recovery and report consolidation. Child sessions are
spawned through an injected executor so tests can drive the lifecycle without a
live runner and production reuses bot delegation with isolated workspaces.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from omnigent.entities.swarm import (
    MAX_SWARM_ARTIFACT_CONTENT_CHARS,
    MAX_SWARM_ATTEMPTS,
    MAX_SWARM_CALLBACK_IDS,
    MAX_SWARM_CONFLICTS,
    InvalidSwarmGraphError,
    SwarmApprovalRequest,
    SwarmArtifact,
    SwarmCallbackRequest,
    SwarmCallbackResult,
    SwarmConflict,
    SwarmConflictResolveRequest,
    SwarmNodeResolveRequest,
    SwarmNodeRun,
    SwarmRun,
    SwarmRunCreateRequest,
    build_review_context,
    new_conflict_id,
    new_node_artifact_id,
    new_swarm_run_id,
    normalize_artifact_path,
    refresh_run_state,
    sensitive_permissions,
    validate_swarm_graph,
)

_logger = logging.getLogger(__name__)

TERMINAL_RUN_STATUSES = frozenset({"completed", "partially_completed", "failed", "cancelled"})


class SwarmStateError(Exception):
    """A requested swarm state transition is not valid."""


@dataclass
class SwarmDelegationResult:
    """What an executor returns after delegating one node to a child."""

    session_id: str | None = None
    workspace: str | None = None
    isolated_workspace: bool = False
    exchange_id: str | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


@dataclass
class SwarmDispatch:
    """Everything an executor needs to start one child node."""

    run: SwarmRun
    node: SwarmNodeRun
    prompt: str
    context: dict[str, Any] = field(default_factory=dict)
    review_context: dict[str, Any] | None = None


class SwarmExecutor(Protocol):
    """Spawns and cancels the child sessions for a swarm node."""

    async def delegate(self, dispatch: SwarmDispatch) -> SwarmDelegationResult: ...

    async def cancel(self, dispatch: SwarmDispatch) -> None: ...


def _node_context(run: SwarmRun, node_id: str) -> dict[str, Any]:
    node = run.nodes[node_id]
    dependencies: set[str] = set()
    pending = list(node.spec.depends_on)
    while pending:
        current = pending.pop()
        if current in dependencies or current not in run.nodes:
            continue
        dependencies.add(current)
        pending.extend(run.nodes[current].spec.depends_on)
    upstream: list[dict[str, Any]] = []
    for candidate_id in run.node_order:
        if candidate_id not in dependencies:
            continue
        candidate = run.nodes[candidate_id]
        upstream.append(
            {
                "node_id": candidate_id,
                "role": candidate.spec.role,
                "status": candidate.status,
                "output": candidate.output,
                "artifacts": [artifact.model_dump() for artifact in candidate.artifacts],
            }
        )
    return {
        "goal": run.goal,
        "node_id": node_id,
        "role": node.spec.role,
        "inputs": node.spec.inputs,
        "expected_artifacts": node.spec.expected_artifacts,
        "acceptance_checks": node.spec.acceptance_checks,
        "permissions": node.spec.permissions,
        "upstream": upstream,
    }


def _prompt_for(dispatch: SwarmDispatch) -> str:
    node = dispatch.node
    sections = [
        f"# Swarm task: {node.spec.name or node.spec.id}",
        f"Run: {dispatch.run.id} ({dispatch.run.name or 'untitled'})",
        f"Role: {node.spec.role}",
        f"Goal: {dispatch.run.goal}",
        f"Task: {node.spec.task}",
        "Constraints:",
        *[f"- {item}" for item in node.spec.inputs],
        "Expected artifacts:",
        *(
            [f"- {item}" for item in node.spec.expected_artifacts]
            if node.spec.expected_artifacts
            else ["- (none declared)"]
        ),
        "Acceptance checks:",
        *(
            [f"- {item}" for item in node.spec.acceptance_checks]
            if node.spec.acceptance_checks
            else ["- (none declared)"]
        ),
        f"Permissions: {', '.join(node.spec.permissions) or 'read-only'}",
    ]
    if node.spec.writes_workspace:
        sections.append(
            "Write task: run in the isolated worktree assigned to this node; "
            "never edit a shared checkout."
        )
    if dispatch.review_context is not None:
        sections.append("Review context (exact artifacts and criteria):")
        sections.append(repr(dispatch.review_context))
    return "\n".join(sections)


def _record_conflict(run: SwarmRun, path: str, now: int) -> None:
    artifacts = [
        artifact
        for node_id in run.node_order
        for artifact in run.nodes[node_id].artifacts
        if artifact.path == path
    ]
    by_node = {
        artifact.node_id: artifact.fingerprint
        for artifact in artifacts
        if artifact.node_id in run.nodes
    }
    if len(set(by_node.values())) <= 1:
        return
    node_ids = sorted(by_node)
    artifact_ids = [artifact.id for artifact in artifacts]
    fingerprints = {artifact.id: artifact.fingerprint for artifact in artifacts}
    existing = next(
        (
            conflict
            for conflict in run.conflicts
            if conflict.path == path and conflict.status == "open"
        ),
        None,
    )
    description = (
        f"Conflicting outputs for {path} from {', '.join(node_ids)}; resolve before consolidation."
    )
    if existing is not None:
        existing.node_ids = node_ids
        existing.artifact_ids = artifact_ids
        existing.fingerprints = fingerprints
        existing.description = description
        return
    if len(run.conflicts) >= MAX_SWARM_CONFLICTS:
        return
    run.conflicts.append(
        SwarmConflict(
            id=new_conflict_id(),
            path=path,
            node_ids=node_ids,
            artifact_ids=artifact_ids,
            fingerprints=fingerprints,
            description=description,
            created_at=now,
        )
    )


def _reconcile_open_conflicts(run: SwarmRun, now: int) -> None:
    paths = {conflict.path for conflict in run.conflicts if conflict.status == "open"}
    # Drop open conflicts whose disagreement disappeared (e.g. after a retry).
    for conflict in list(run.conflicts):
        if conflict.status != "open":
            continue
        artifacts = [
            artifact
            for node in run.nodes.values()
            for artifact in node.artifacts
            if artifact.path == conflict.path
        ]
        if len({artifact.fingerprint for artifact in artifacts}) <= 1:
            run.conflicts.remove(conflict)
            paths.discard(conflict.path)
    for path in list(paths):
        _record_conflict(run, path, now)


def _enforce_spend_cap(run: SwarmRun, now: int) -> None:
    if run.total_spend_usd <= run.max_spend_usd:
        return
    run.last_error = (
        f"Spend cap ${run.max_spend_usd:.2f} exceeded "
        f"(reported ${run.total_spend_usd:.2f}); no new children will start."
    )
    for node in run.nodes.values():
        if node.status in ("pending", "waiting_for_approval"):
            node.status = "blocked"
            node.error = run.last_error
            node.finished_at = now


def _next_ready_nodes(run: SwarmRun, now: int) -> list[SwarmNodeRun]:
    """Select pending nodes to run, respecting approval, capabilities and parallelism."""
    if run.cancelled_at is not None:
        return []
    if run.total_spend_usd >= run.max_spend_usd:
        run.last_error = f"Spend cap ${run.max_spend_usd:.2f} reached; no new children will start."
        for node in run.nodes.values():
            if node.status in ("pending", "waiting_for_approval"):
                node.status = "blocked"
                node.error = run.last_error
                node.finished_at = now
        return []
    running_count = sum(1 for node in run.nodes.values() if node.status == "running")
    slots = run.max_parallelism - running_count
    selected: list[SwarmNodeRun] = []
    if slots <= 0:
        return selected
    for node_id in run.node_order:
        if slots <= 0:
            break
        node = run.nodes[node_id]
        if node.status == "waiting_for_approval":
            if not sensitive_permissions(node.spec) or node.approved:
                node.status = "pending"
            else:
                continue
        if node.status != "pending":
            continue
        dependencies = [run.nodes[dep].status for dep in node.spec.depends_on]
        if any(
            status in ("failed", "timed_out", "cancelled", "blocked") for status in dependencies
        ):
            node.status = "blocked"
            node.error = "An upstream dependency did not complete"
            continue
        if not all(status == "completed" for status in dependencies):
            continue
        if set(node.spec.permissions) - set(run.allowed_permissions):
            node.status = "blocked"
            node.error = "Node permissions exceed the run's allowed permissions"
            node.finished_at = now
            continue
        if sensitive_permissions(node.spec) and not node.approved:
            node.status = "waiting_for_approval"
            node.error = "Sensitive operation requires explicit approval"
            continue
        node.status = "running"
        node.attempt += 1
        node.started_at = now
        node.heartbeat_at = now
        node.deadline_at = now + node.spec.timeout_seconds
        node.finished_at = None
        node.error = None
        node.output = ""
        node.artifacts = []
        node.checks = []
        node.uncertain = False
        node.uncertainty_resolved = False
        node.accepted = None
        node.review_resolved = False
        node.review_context = None
        node.session_id = None
        node.exchange_id = None
        node.workspace = None
        node.isolated_workspace = node.spec.writes_workspace
        selected.append(node)
        slots -= 1
    return selected


def _prepare_dispatch_pass(
    run: SwarmRun,
    now: int,
    instance_id: str,
    started_dispatches: dict[str, tuple[SwarmDispatch, int]],
    cancel_targets: list[SwarmDispatch],
) -> SwarmRun:
    """Apply cancellations/timeouts, then mark ready nodes running for this pass."""
    if run.cancelled_at is not None:
        for node in run.nodes.values():
            if node.status in ("pending", "waiting_for_approval", "running"):
                if node.status == "running":
                    cancel_targets.append(
                        SwarmDispatch(
                            run=run.model_copy(deep=True),
                            node=node.model_copy(deep=True),
                            prompt="",
                            context=_node_context(run, node.id),
                        )
                    )
                node.status = "cancelled"
                node.finished_at = now
                node.error = run.cancel_reason or "Run cancelled"
        refresh_run_state(run, now_ts=now)
        return run
    for node_id in run.node_order:
        node = run.nodes[node_id]
        if node.status == "running" and node.deadline_at is not None and now >= node.deadline_at:
            node.status = "timed_out"
            node.finished_at = now
            node.error = f"Worker timed out after {node.spec.timeout_seconds}s"
            cancel_targets.append(
                SwarmDispatch(
                    run=run.model_copy(deep=True),
                    node=node.model_copy(deep=True),
                    prompt="",
                    context=_node_context(run, node_id),
                )
            )
    refresh_run_state(run, now_ts=now)
    for node in _next_ready_nodes(run, now):
        if node.spec.role == "reviewer":
            node.review_context = build_review_context(run, node.id)
        snapshot = node.model_copy(deep=True)
        dispatch = SwarmDispatch(
            run=run.model_copy(deep=True),
            node=snapshot,
            prompt="",
            context=_node_context(run, node.id),
            review_context=node.review_context,
        )
        dispatch.prompt = _prompt_for(dispatch)
        started_dispatches[node.id] = (dispatch, node.attempt)
    refresh_run_state(run, now_ts=now)
    run.owner_instance_id = instance_id
    return run


def _apply_dispatch_results(
    run: SwarmRun,
    results: list[tuple[str, SwarmDelegationResult]],
    started_dispatches: dict[str, tuple[SwarmDispatch, int]],
    now: int,
) -> tuple[SwarmRun, list[SwarmDispatch], bool]:
    """Record spawn outcomes; returns the run, late cancellations and failure flag."""
    late_cancels: list[SwarmDispatch] = []
    any_failed = False
    for node_id, result in results:
        dispatch, attempt = started_dispatches[node_id]
        node = run.nodes[node_id]
        if node.attempt != attempt or node.status != "running":
            if result.ok and node.status != "running":
                late_cancels.append(
                    SwarmDispatch(
                        run=dispatch.run,
                        node=node.model_copy(update={"session_id": result.session_id}),
                        prompt=dispatch.prompt,
                        context=dispatch.context,
                    )
                )
            continue
        if result.ok:
            node.session_id = result.session_id
            node.exchange_id = result.exchange_id
            node.workspace = result.workspace
            node.isolated_workspace = result.isolated_workspace
            node.heartbeat_at = now
        else:
            node.status = "failed"
            node.finished_at = now
            node.error = result.error or "Delegation failed"
            any_failed = True
    refresh_run_state(run, now_ts=now)
    return run, late_cancels, any_failed


class SwarmOrchestrationService:
    """Own the persisted lifecycle of swarm runs."""

    def __init__(
        self,
        store: Any,
        *,
        instance_id: str | None = None,
        now: Callable[[], int] | None = None,
        artifact_store: Any | None = None,
    ) -> None:
        self.store = store
        self.instance_id = instance_id or uuid.uuid4().hex
        self._now = now or (lambda: int(time.time()))
        self._artifact_store = artifact_store
        self._monitors: dict[tuple[str, str], asyncio.Task[None]] = {}

    def now(self) -> int:
        """Current epoch seconds; overridable in tests."""
        return self._now()

    async def create_run(
        self,
        user_id: str | None,
        request: SwarmRunCreateRequest,
        *,
        workflow_id: str | None = None,
        parent_run_id: str | None = None,
        parent_session_id: str | None = None,
        delegation_depth: int | None = None,
    ) -> SwarmRun:
        """Validate and persist a new run, then schedule its ready nodes."""
        try:
            graph = validate_swarm_graph(
                request.nodes,
                max_delegation_depth=request.max_delegation_depth,
                max_parallelism=request.max_parallelism,
            )
        except InvalidSwarmGraphError as exc:
            raise SwarmStateError(str(exc)) from exc
        now = self.now()
        run_id = new_swarm_run_id()
        nodes = {node.id: SwarmNodeRun(spec=node) for node in graph.nodes}
        run = SwarmRun(
            id=run_id,
            user_id=user_id or "local",
            workflow_id=workflow_id or request.workflow_id,
            project_id=request.project_id,
            name=request.name.strip(),
            goal=request.goal,
            created_at=now,
            updated_at=now,
            max_parallelism=request.max_parallelism,
            max_delegation_depth=request.max_delegation_depth,
            max_spend_usd=request.max_spend_usd,
            allowed_permissions=list(request.allowed_permissions),
            delegation_depth=(
                request.delegation_depth if delegation_depth is None else delegation_depth
            ),
            parent_run_id=parent_run_id or request.parent_run_id,
            parent_session_id=parent_session_id or request.parent_session_id,
            nodes=nodes,
            node_order=graph.order,
            depths=graph.depths,
            owner_instance_id=self.instance_id,
        )
        refresh_run_state(run, now_ts=now)
        return await asyncio.to_thread(self.store.create_run, user_id, run)

    def schedule_monitor(self, user_id: str | None, run_id: str, executor: SwarmExecutor) -> None:
        """Watch an active run so worker timeouts are reaped without a request."""
        key = (user_id or "local", run_id)
        existing = self._monitors.get(key)
        if existing is not None and not existing.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._monitor_loop(user_id, run_id, executor))
        self._monitors[key] = task

        def _done(done: asyncio.Task[None]) -> None:
            if self._monitors.get(key) is done:
                self._monitors.pop(key, None)

        task.add_done_callback(_done)

    async def _monitor_loop(
        self, user_id: str | None, run_id: str, executor: SwarmExecutor
    ) -> None:
        try:
            while True:
                await asyncio.sleep(0.2)
                run = await self.advance_run(user_id, run_id, executor)
                if run is None:
                    return
                active = any(node.status == "running" for node in run.nodes.values())
                if run.cancelled_at is not None or (
                    run.status in TERMINAL_RUN_STATUSES and not active
                ):
                    return
                if run.status in ("waiting_for_approval", "needs_resolution") and not active:
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.exception("Swarm monitor failed for run %s", run_id)

    async def shutdown(self) -> None:
        """Cancel background monitors when the server stops."""
        tasks = list(self._monitors.values())
        self._monitors.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def get_run(self, user_id: str | None, run_id: str) -> SwarmRun | None:
        """Return one run owned by *user_id*."""
        return await asyncio.to_thread(self.store.get_run, user_id, run_id)

    async def list_runs(self, user_id: str | None, *, limit: int = 50) -> list[SwarmRun]:
        """List the owner's runs newest first."""
        return await asyncio.to_thread(self.store.list_runs, user_id, limit=limit)

    async def advance_run(
        self,
        user_id: str | None,
        run_id: str,
        executor: SwarmExecutor | None = None,
        *,
        max_passes: int | None = None,
        schedule_monitor: bool = True,
    ) -> SwarmRun | None:
        """Reap timeouts and start ready nodes up to the parallelism and spend caps."""
        limit = max_passes if max_passes is not None else 32
        last_run: SwarmRun | None = None
        for _ in range(limit):
            run, should_continue = await self._advance_pass(
                user_id, run_id, executor, schedule_monitor=schedule_monitor
            )
            if run is None:
                return None
            last_run = run
            if not should_continue:
                return run
        return last_run

    async def _advance_pass(
        self,
        user_id: str | None,
        run_id: str,
        executor: SwarmExecutor | None,
        *,
        schedule_monitor: bool,
    ) -> tuple[SwarmRun | None, bool]:
        now = self.now()
        cancel_targets: list[SwarmDispatch] = []
        started_dispatches: dict[str, tuple[SwarmDispatch, int]] = {}

        def prepare(run: SwarmRun) -> tuple[SwarmRun, None]:
            updated = _prepare_dispatch_pass(
                run,
                now,
                self.instance_id,
                started_dispatches,
                cancel_targets,
            )
            return updated, None

        mutated = await asyncio.to_thread(self.store.mutate_run, user_id, run_id, prepare)
        if mutated is None:
            return None, False
        run, _ = mutated

        if executor is not None:
            for dispatch in cancel_targets:
                await self._safe_cancel(executor, dispatch)

        if not started_dispatches:
            if run.status not in TERMINAL_RUN_STATUSES and schedule_monitor and executor:
                self.schedule_monitor(user_id, run_id, executor)
            return run, False
        if executor is None:
            return run, False

        async def _run_dispatch(
            node_id: str, dispatch: SwarmDispatch
        ) -> tuple[str, SwarmDelegationResult]:
            try:
                result = await executor.delegate(dispatch)
                if inspect.isawaitable(result):
                    result = await result
                return node_id, result
            except Exception as exc:  # noqa: BLE001 - fail the branch, keep siblings
                return node_id, SwarmDelegationResult(error=str(exc) or type(exc).__name__)

        results = await asyncio.gather(
            *(
                _run_dispatch(node_id, dispatch)
                for node_id, (dispatch, _) in started_dispatches.items()
            )
        )
        dispatch_now = self.now()

        def record_results(run: SwarmRun) -> tuple[SwarmRun, tuple[list[SwarmDispatch], bool]]:
            updated, late, failed = _apply_dispatch_results(
                run, results, started_dispatches, dispatch_now
            )
            return updated, (late, failed)

        mutated = await asyncio.to_thread(self.store.mutate_run, user_id, run_id, record_results)
        if mutated is None:
            return None, False
        run, (late_cancels, any_failed) = mutated
        for dispatch in late_cancels:
            await self._safe_cancel(executor, dispatch)
        if not any_failed:
            if run.status not in TERMINAL_RUN_STATUSES and schedule_monitor:
                self.schedule_monitor(user_id, run_id, executor)
            return run, False
        if run.cancelled_at is not None:
            return run, False
        return run, True

    async def _safe_cancel(self, executor: SwarmExecutor, dispatch: SwarmDispatch) -> None:
        try:
            result = executor.cancel(dispatch)
            if inspect.isawaitable(result):
                await result
        except Exception:
            _logger.warning(
                "Swarm child cancellation failed for %s", dispatch.node.id, exc_info=True
            )

    async def handle_callback(
        self,
        user_id: str | None,
        run_id: str,
        node_id: str,
        request: SwarmCallbackRequest,
        executor: SwarmExecutor | None = None,
    ) -> SwarmCallbackResult | None:
        """Apply one idempotent child callback and schedule its successors."""
        callback_id = request.resolved_callback_id()
        now = self.now()
        new_artifacts: list[SwarmArtifact] = []

        def mutate(run: SwarmRun) -> tuple[SwarmRun, SwarmCallbackResult]:
            node = run.nodes.get(node_id)
            if node is None:
                raise SwarmStateError(f"Unknown swarm node {node_id!r}")
            if callback_id in run.processed_callbacks or callback_id in node.callback_ids:
                return run, SwarmCallbackResult(
                    duplicate=True, reason="duplicate callback ignored", run=run
                )
            run.processed_callbacks.append(callback_id)
            if len(run.processed_callbacks) > MAX_SWARM_CALLBACK_IDS:
                del run.processed_callbacks[:-MAX_SWARM_CALLBACK_IDS]
            node.callback_ids.append(callback_id)
            if len(node.callback_ids) > MAX_SWARM_CALLBACK_IDS:
                del node.callback_ids[:-MAX_SWARM_CALLBACK_IDS]

            if request.attempt is not None and request.attempt != node.attempt:
                return run, SwarmCallbackResult(
                    ignored=True,
                    reason=(
                        f"callback for stale attempt {request.attempt} (current {node.attempt})"
                    ),
                    run=refresh_run_state(run, now_ts=now),
                )
            if node.status != "running":
                return run, SwarmCallbackResult(
                    ignored=True,
                    reason=f"node is {node.status}, not running",
                    run=refresh_run_state(run, now_ts=now),
                )

            node.spend_usd = round(node.spend_usd + request.spend_usd, 6)
            node.heartbeat_at = now
            node.finished_at = now
            node.output = request.output
            node.checks = list(request.checks)
            node.uncertain = request.uncertain
            node.accepted = request.accepted
            if request.status == "failed":
                node.status = "failed"
                node.error = request.error or request.output or "Worker reported failure"
            else:
                node.status = "completed"
                node.error = None
                artifacts: list[SwarmArtifact] = []
                for item in request.artifacts:
                    artifact = SwarmArtifact(
                        id=new_node_artifact_id(),
                        path=normalize_artifact_path(item.path),
                        fingerprint=item.fingerprint(),
                        content=(
                            item.content[:MAX_SWARM_ARTIFACT_CONTENT_CHARS]
                            if item.content is not None
                            else None
                        ),
                        patch=(
                            item.patch[:MAX_SWARM_ARTIFACT_CONTENT_CHARS]
                            if item.patch is not None
                            else None
                        ),
                        uri=item.uri,
                        storage_key=item.storage_key,
                        branch=item.branch,
                        node_id=node_id,
                        role=node.spec.role,
                        session_id=node.session_id,
                        attempt=node.attempt,
                        created_at=now,
                    )
                    artifacts.append(artifact)
                    new_artifacts.append(artifact)
                node.artifacts = artifacts
                for artifact in artifacts:
                    _record_conflict(run, artifact.path, now)
            _reconcile_open_conflicts(run, now)
            _enforce_spend_cap(run, now)
            refreshed = refresh_run_state(run, now_ts=now)
            return refreshed, SwarmCallbackResult(run=refreshed)

        mutated = await asyncio.to_thread(self.store.mutate_run, user_id, run_id, mutate)
        if mutated is None:
            return None
        run, result = mutated
        if result.duplicate or result.ignored:
            return result
        await self._store_artifact_blobs(user_id, run_id, new_artifacts)
        if executor is not None and run.cancelled_at is None:
            refreshed = await self.advance_run(user_id, run_id, executor)
            if refreshed is not None:
                result.run = refreshed
        return result

    async def _store_artifact_blobs(
        self,
        user_id: str | None,
        run_id: str,
        artifacts: list[SwarmArtifact],
    ) -> None:
        if self._artifact_store is None:
            return
        persistable = [
            artifact
            for artifact in artifacts
            if artifact.storage_key or artifact.content is not None
        ]
        if not persistable:
            return
        updates: dict[str, tuple[str, str]] = {}
        for artifact in persistable:
            key = artifact.storage_key or (f"swarm-runs/{run_id}/{artifact.node_id}/{artifact.id}")
            data = artifact.content if artifact.content is not None else artifact.patch or ""
            try:
                await asyncio.to_thread(self._artifact_store.put, key, data.encode("utf-8"))
                updates[artifact.id] = (key, f"artifact://{key}")
            except Exception:
                _logger.warning("Could not persist swarm artifact %s", artifact.id, exc_info=True)
        if not updates:
            return

        def apply(run: SwarmRun) -> tuple[SwarmRun, None]:
            for node in run.nodes.values():
                for artifact in node.artifacts:
                    found = updates.get(artifact.id)
                    if found is not None:
                        artifact.storage_key, artifact.uri = found
            refreshed = refresh_run_state(run, now_ts=self.now())
            return refreshed, None

        await asyncio.to_thread(self.store.mutate_run, user_id, run_id, apply)

    async def heartbeat(self, user_id: str | None, run_id: str, node_id: str) -> SwarmRun | None:
        """Record a child heartbeat; timeouts use the refreshed timestamp."""
        now = self.now()

        def mutate(run: SwarmRun) -> tuple[SwarmRun, None]:
            node = run.nodes.get(node_id)
            if node is None:
                raise SwarmStateError(f"Unknown swarm node {node_id!r}")
            if node.status == "running":
                node.heartbeat_at = now
            run.heartbeat_at = now
            return run, None

        mutated = await asyncio.to_thread(self.store.mutate_run, user_id, run_id, mutate)
        return None if mutated is None else mutated[0]

    async def approve_node(
        self,
        user_id: str | None,
        run_id: str,
        node_id: str,
        request: SwarmApprovalRequest,
        executor: SwarmExecutor | None = None,
    ) -> SwarmRun | None:
        """Explicitly approve a sensitive node before any child is spawned."""
        now = self.now()

        def mutate(run: SwarmRun) -> tuple[SwarmRun, None]:
            node = run.nodes.get(node_id)
            if node is None:
                raise SwarmStateError(f"Unknown swarm node {node_id!r}")
            node.approved = True
            node.approved_by = user_id or "local"
            node.approved_at = now
            node.approval_note = request.note or None
            if node.status == "waiting_for_approval":
                node.status = "pending"
                node.error = None
            return refresh_run_state(run, now_ts=now), None

        mutated = await asyncio.to_thread(self.store.mutate_run, user_id, run_id, mutate)
        if mutated is None:
            return None
        if executor is not None:
            return await self.advance_run(user_id, run_id, executor)
        return mutated[0]

    async def retry_node(
        self,
        user_id: str | None,
        run_id: str,
        node_id: str,
        *,
        include_dependents: bool = True,
        executor: SwarmExecutor | None = None,
    ) -> SwarmRun | None:
        """Retry one failed/timed-out branch while retaining successful siblings."""
        now = self.now()

        def mutate(run: SwarmRun) -> tuple[SwarmRun, None]:
            if run.cancelled_at is not None:
                raise SwarmStateError("Cannot retry a node in a cancelled run")
            node = run.nodes.get(node_id)
            if node is None:
                raise SwarmStateError(f"Unknown swarm node {node_id!r}")
            if node.status not in ("failed", "timed_out", "blocked", "cancelled"):
                raise SwarmStateError(
                    "Only failed, timed-out, blocked or cancelled nodes can be retried; "
                    f"node is {node.status}"
                )
            if node.attempt >= MAX_SWARM_ATTEMPTS:
                raise SwarmStateError("Node exceeded the maximum number of attempts")
            targets = [node]
            if include_dependents:
                discovered = {node_id}
                changed = True
                while changed:
                    changed = False
                    for candidate in run.nodes.values():
                        if candidate.id in discovered:
                            continue
                        if any(dep in discovered for dep in candidate.spec.depends_on):
                            discovered.add(candidate.id)
                            if candidate.status in (
                                "failed",
                                "timed_out",
                                "blocked",
                                "cancelled",
                                "pending",
                            ):
                                targets.append(candidate)
                            changed = True
            for target in targets:
                target.status = "pending"
                target.session_id = None
                target.exchange_id = None
                target.workspace = None
                target.started_at = None
                target.deadline_at = None
                target.heartbeat_at = None
                target.finished_at = None
                target.output = ""
                target.artifacts = []
                target.checks = []
                target.uncertain = False
                target.uncertainty_resolved = False
                target.accepted = None
                target.review_resolved = False
                target.review_context = None
                target.error = None
                target.callback_ids = []
            _reconcile_open_conflicts(run, now)
            return refresh_run_state(run, now_ts=now), None

        mutated = await asyncio.to_thread(self.store.mutate_run, user_id, run_id, mutate)
        if mutated is None:
            return None
        if executor is not None:
            return await self.advance_run(user_id, run_id, executor)
        return mutated[0]

    async def resolve_node(
        self,
        user_id: str | None,
        run_id: str,
        node_id: str,
        request: SwarmNodeResolveRequest,
        executor: SwarmExecutor | None = None,
    ) -> SwarmRun | None:
        """Resolve an uncertain result or rejected review before consolidation."""
        now = self.now()

        def mutate(run: SwarmRun) -> tuple[SwarmRun, None]:
            node = run.nodes.get(node_id)
            if node is None:
                raise SwarmStateError(f"Unknown swarm node {node_id!r}")
            node.uncertainty_resolved = True
            node.uncertainty_note = request.note or node.uncertainty_note
            node.review_note = request.note or node.review_note
            if node.spec.role == "reviewer":
                node.accepted = request.accepted
                node.review_resolved = True
            return refresh_run_state(run, now_ts=now), None

        mutated = await asyncio.to_thread(self.store.mutate_run, user_id, run_id, mutate)
        if mutated is None:
            return None
        if executor is not None:
            return await self.advance_run(user_id, run_id, executor)
        return mutated[0]

    async def resolve_conflict(
        self,
        user_id: str | None,
        run_id: str,
        conflict_id: str,
        request: SwarmConflictResolveRequest,
        executor: SwarmExecutor | None = None,
    ) -> SwarmRun | None:
        """Resolve one conflicting artifact path."""
        now = self.now()

        def mutate(run: SwarmRun) -> tuple[SwarmRun, None]:
            conflict = next((item for item in run.conflicts if item.id == conflict_id), None)
            if conflict is None:
                raise SwarmStateError(f"Unknown conflict {conflict_id!r}")
            if conflict.status == "resolved":
                return refresh_run_state(run, now_ts=now), None
            chosen: str | None = None
            if request.resolution == "choose":
                assert request.artifact_id is not None
                matching = [
                    artifact
                    for node in run.nodes.values()
                    for artifact in node.artifacts
                    if artifact.id == request.artifact_id and artifact.path == conflict.path
                ]
                if not matching:
                    raise SwarmStateError(
                        f"Artifact {request.artifact_id!r} does not belong "
                        f"to conflict {conflict_id!r}"
                    )
                chosen = request.artifact_id
            conflict.status = "resolved"
            conflict.resolved_at = now
            conflict.resolved_by = user_id or "local"
            conflict.resolution = request.resolution
            conflict.chosen_artifact_id = chosen
            conflict.resolution_note = request.note or None
            conflict.merged_content = request.content
            return refresh_run_state(run, now_ts=now), None

        mutated = await asyncio.to_thread(self.store.mutate_run, user_id, run_id, mutate)
        if mutated is None:
            return None
        if executor is not None:
            return await self.advance_run(user_id, run_id, executor)
        return mutated[0]

    async def cancel_run(
        self,
        user_id: str | None,
        run_id: str,
        executor: SwarmExecutor | None = None,
        *,
        reason: str | None = None,
        _propagate: bool = True,
    ) -> SwarmRun | None:
        """Cancel pending/running nodes and propagate cancellation to children."""
        now = self.now()
        cancel_dispatches: list[SwarmDispatch] = []

        def mutate(run: SwarmRun) -> tuple[SwarmRun, None]:
            if run.cancelled_at is not None:
                return refresh_run_state(run, now_ts=now), None
            cancel_reason = reason or "Cancelled by user"
            run.cancelled_at = now
            run.cancel_reason = cancel_reason
            for node_id in run.node_order:
                node = run.nodes[node_id]
                if node.status == "running":
                    cancel_dispatches.append(
                        SwarmDispatch(
                            run=run.model_copy(deep=True),
                            node=node.model_copy(deep=True),
                            prompt="",
                            context=_node_context(run, node_id),
                        )
                    )
                if node.status in ("pending", "waiting_for_approval", "running"):
                    node.status = "cancelled"
                    node.finished_at = now
                    node.error = cancel_reason
            return refresh_run_state(run, now_ts=now), None

        mutated = await asyncio.to_thread(self.store.mutate_run, user_id, run_id, mutate)
        if mutated is None:
            return None
        run, _ = mutated
        if executor is not None:
            for dispatch in cancel_dispatches:
                await self._safe_cancel(executor, dispatch)
        key = (user_id or "local", run_id)
        monitor = self._monitors.pop(key, None)
        if monitor is not None and not monitor.done():
            monitor.cancel()
        if _propagate:
            children = await self.list_runs(user_id, limit=100)
            for child in children:
                if (
                    child.parent_run_id == run_id
                    and child.id != run_id
                    and child.cancelled_at is None
                ):
                    await self.cancel_run(
                        user_id,
                        child.id,
                        executor,
                        reason=run.cancel_reason,
                        _propagate=False,
                    )
        return run

    async def recover_run(
        self,
        user_id: str | None,
        run_id: str,
        executor: SwarmExecutor | None = None,
        *,
        force_orphans: bool = False,
    ) -> SwarmRun | None:
        """Recover interrupted children after a restart; completed work is retained."""
        now = self.now()

        def mutate(run: SwarmRun) -> tuple[SwarmRun, bool]:
            recovered = False
            for node_id in run.node_order:
                node = run.nodes[node_id]
                if node.status != "running":
                    continue
                orphaned = (
                    force_orphans
                    or (
                        run.owner_instance_id is not None
                        and run.owner_instance_id != self.instance_id
                    )
                    or node.heartbeat_at is None
                    or now - node.heartbeat_at > node.spec.timeout_seconds
                )
                if not orphaned:
                    continue
                recovered = True
                if node.attempt <= node.spec.max_retries:
                    node.status = "pending"
                    node.session_id = None
                    node.exchange_id = None
                    node.started_at = None
                    node.deadline_at = None
                    node.heartbeat_at = None
                    node.finished_at = None
                    node.error = "Recovered after server restart"
                else:
                    node.status = "failed"
                    node.finished_at = now
                    node.error = "Interrupted by server restart; retry this branch"
            run.owner_instance_id = self.instance_id
            return refresh_run_state(run, now_ts=now), recovered

        mutated = await asyncio.to_thread(self.store.mutate_run, user_id, run_id, mutate)
        if mutated is None:
            return None
        run, recovered = mutated
        if executor is not None and (recovered or run.status in ("queued", "running")):
            return await self.advance_run(user_id, run_id, executor)
        return run
