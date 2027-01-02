"""HTTP routes and bot-backed execution for agent swarm runs (``/v1/swarm-runs``).

Routes create a validated dependency graph, drive child lifecycle callbacks,
approve sensitive nodes, resolve conflicting/uncertain results, retry a failed
branch, cancel a run and recover interrupted work after a restart. The default
executor reuses bot delegation envelopes, bot-owned session creation and
isolated git worktrees for write tasks.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field

from omnigent.entities.swarm import (
    SwarmApprovalRequest,
    SwarmCallbackRequest,
    SwarmCallbackResult,
    SwarmConflictResolveRequest,
    SwarmNodeResolveRequest,
    SwarmNodeRun,
    SwarmRetryRequest,
    SwarmRun,
    SwarmRunCreateRequest,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.server import workflows as workflows_module
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.bot_context import (
    MAX_BOT_HOP_DEPTH,
    build_bot_delegation_envelope,
)
from omnigent.server.proactive_agent import PROACTIVE_AGENT_IDS
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes.bots import _build_session_create_input
from omnigent.server.routes.scheduled_task_permissions import request_from_agent
from omnigent.server.routes.workflow_permissions import readable_workflow
from omnigent.server.session_orchestration import require_private_bound_source
from omnigent.server.startup_inputs import StartupInputContext
from omnigent.server.swarm_orchestration import (
    SwarmDelegationResult,
    SwarmDispatch,
    SwarmExecutor,
    SwarmOrchestrationService,
    SwarmStateError,
)
from omnigent.stores.bot_store import BotExchangeRecord, BotRecord
from omnigent.stores.conversation_store import (
    BOT_ID_LABEL_KEY,
    BOT_SLUG_LABEL_KEY,
    BOT_THREAD_KIND_LABEL_KEY,
)
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.swarm_store import SwarmStore
from omnigent.util.uuid import normalize_uuid

_logger = logging.getLogger(__name__)

SWARM_RUN_ID_LABEL_KEY = "omnigent.swarm.run_id"
SWARM_NODE_ID_LABEL_KEY = "omnigent.swarm.node_id"
SWARM_ROLE_LABEL_KEY = "omnigent.swarm.role"


class SwarmCancelRequest(BaseModel):
    """Optional reason for cancelling a run."""

    reason: str = Field(default="", max_length=500)


class SwarmRunListResponse(BaseModel):
    """Run list response."""

    runs: list[SwarmRun]
    next_cursor: str | None = None


class BotSwarmExecutor:
    """Default executor: delegate each node to a bot session and isolated worktree."""

    def __init__(
        self,
        *,
        request: Request,
        user_id: str | None,
        conversation_store: Any,
        bot_store: Any,
        agent_store: Any,
        project_store: Any | None = None,
    ) -> None:
        self.request = request
        self.user_id = user_id
        self.conversation_store = conversation_store
        self.bot_store = bot_store
        self.agent_store = agent_store
        self.project_store = project_store

    def _resolve_bot(self, node: SwarmNodeRun) -> BotRecord | None:
        if node.spec.bot_id:
            return self.bot_store.get_bot(self.user_id, node.spec.bot_id)
        bots = self.bot_store.list_bots(self.user_id)
        role = node.spec.role
        for bot in bots:
            if bot.slug == role or bot.name.strip().lower() == role:
                return bot
        return None

    def _resolve_agent_id(self, bot: BotRecord) -> str | None:
        if bot.default_agent_id:
            return bot.default_agent_id
        try:
            page = self.agent_store.list(limit=20)
        except Exception:  # noqa: BLE001 - fail closed with a clear error below
            return None
        for agent in page.data:
            if normalize_uuid(agent.id) not in PROACTIVE_AGENT_IDS:
                return agent.id
        return None

    async def _resolve_workspace_target(
        self, bot: BotRecord, node: SwarmNodeRun
    ) -> tuple[str | None, str | None]:
        host_id = node.spec.host_id or bot.default_host_id
        workspace = node.spec.workspace or bot.default_workspace
        if (not host_id or not workspace) and bot.home_session_id:
            home = await asyncio.to_thread(
                self.conversation_store.get_conversation, bot.home_session_id
            )
            if home is not None:
                host_id = host_id or home.host_id
                workspace = workspace or home.workspace
        return host_id, workspace

    async def delegate(self, dispatch: SwarmDispatch) -> SwarmDelegationResult:
        session_create = getattr(self.request.app.state, "session_create", None)
        session_dispatch = getattr(self.request.app.state, "session_event_dispatch", None)
        if session_create is None or session_dispatch is None:
            return SwarmDelegationResult(
                error="Bot session delegation is unavailable on this server; failing closed."
            )
        run = dispatch.run
        node = dispatch.node
        bot = await asyncio.to_thread(self._resolve_bot, node)
        if bot is None:
            return SwarmDelegationResult(error=f"Target bot for node {node.id!r} was not found.")
        agent_id = self._resolve_agent_id(bot)
        if not agent_id:
            return SwarmDelegationResult(
                error="No available agent found to delegate the swarm node; failing closed."
            )
        host_type = "external" if run.project_id else bot.default_host_type or "external"
        host_id, workspace = await self._resolve_workspace_target(bot, node)
        isolated = node.spec.writes_workspace
        if isolated:
            if host_type != "external" or not host_id or not workspace:
                return SwarmDelegationResult(
                    error=(
                        "An isolated Git workspace is unavailable for this write task; "
                        "refusing to share a checkout."
                    )
                )
        try:
            create_body = _build_session_create_input(
                isolated_worktree=isolated,
                mcp_registry_services=bot.mcp_registry_services,
                agent_id=agent_id,
                title=f"{bot.name}: {node.spec.name or node.id}",
                host_type=host_type,
                model_override=bot.default_model,
                reasoning_effort=bot.default_reasoning_effort,
                sandbox_provider=bot.default_sandbox_provider,
                host_id=host_id,
                workspace=workspace,
                project_id=run.project_id
                or (
                    bot.linked_project_ids[0]
                    if self.project_store is not None and bot.linked_project_ids
                    else None
                ),
            )
        except (OmnigentError, ValueError) as exc:
            return SwarmDelegationResult(error=str(exc))
        extra_labels = {
            BOT_ID_LABEL_KEY: bot.id,
            BOT_SLUG_LABEL_KEY: bot.slug,
            BOT_THREAD_KIND_LABEL_KEY: "worker",
            SWARM_RUN_ID_LABEL_KEY: run.id,
            SWARM_NODE_ID_LABEL_KEY: node.id,
            SWARM_ROLE_LABEL_KEY: node.spec.role,
        }
        try:
            session_resp = await session_create(
                self.request,
                self.user_id,
                create_body,
                extra_labels=extra_labels,
                bot_policies=tuple(bot.session_policies),
                allow_agent_caller=True,
            )
        except OmnigentError as exc:
            return SwarmDelegationResult(error=str(exc))
        except Exception as exc:
            _logger.warning("Swarm session create failed for node %s", node.id, exc_info=True)
            return SwarmDelegationResult(error=str(exc) or type(exc).__name__)
        target_session_id = session_resp.id
        exchange_id = f"bex_{uuid.uuid4().hex}"
        max_hop = min(bot.max_hop_depth, MAX_BOT_HOP_DEPTH)
        hop_depth = run.delegation_depth + 1
        if hop_depth > max_hop:
            return SwarmDelegationResult(
                error=(
                    f"Delegation depth {hop_depth} exceeds bot {bot.name!r} hop limit {max_hop}."
                )
            )
        callback_hint = (
            f"Report completion to POST /v1/swarm-runs/{run.id}/nodes/{node.id}/callback "
            f"with {ORCHESTRATION_SOURCE_HEADER}: {target_session_id}, a unique callback_id, "
            "output, artifacts and spend_usd."
        )
        envelope = build_bot_delegation_envelope(
            exchange_id=exchange_id,
            correlation_id=run.id,
            from_bot_name="Jarvis" if run.parent_session_id is None else "Swarm",
            from_bot_slug="jarvis",
            to_bot_name=bot.name,
            initiator_kind="bot",
            hop_depth=hop_depth,
            max_hop_depth=max_hop,
            task=node.spec.task,
            constraints="\n".join(node.spec.inputs),
            expected_output=", ".join(node.spec.expected_artifacts),
            handoff_context=f"{dispatch.prompt}\n\n{callback_hint}",
        )
        ctx = StartupInputContext(
            app=self.request.app,
            headers=self.request.headers,
            user_id=self.user_id,
            input_id=f"swarm_{exchange_id}",
            user_authored=False,
        )
        delivered = True
        failure_reason: str | None = None
        try:
            from omnigent.server.schemas import SessionEventInput

            result = await session_dispatch(
                ctx,
                target_session_id,
                SessionEventInput(
                    type="message",
                    data={
                        "role": "user",
                        "content": [{"type": "input_text", "text": envelope}],
                    },
                ),
            )
            if isinstance(result, dict) and (result.get("rejected") or result.get("denied")):
                delivered = False
                failure_reason = str(result.get("reason") or "The runner declined the task.")
        except OmnigentError as exc:
            delivered = False
            failure_reason = str(exc)
        except Exception as exc:  # noqa: BLE001
            delivered = False
            failure_reason = str(exc) or type(exc).__name__
        now = int(time.time())
        if self.bot_store is not None:
            try:
                exchange = BotExchangeRecord(
                    id=exchange_id,
                    correlation_id=exchange_id,
                    kind="bot_to_bot" if run.parent_session_id else "session_to_bot",
                    initiator_kind="bot",
                    source_bot_id=None,
                    source_bot_name="Swarm",
                    source_session_id=run.parent_session_id,
                    target_bot_id=bot.id,
                    target_bot_name=bot.name,
                    target_session_id=target_session_id,
                    hop_depth=hop_depth,
                    task=node.spec.task,
                    constraints="\n".join(node.spec.inputs),
                    expected_output=", ".join(node.spec.expected_artifacts),
                    status="delivered" if delivered else "runner_unavailable",
                    refusal_reason=failure_reason,
                    created_at=now,
                    updated_at=now,
                )
                await asyncio.to_thread(self.bot_store.record_exchange, self.user_id, exchange)
            except Exception:
                _logger.warning("Could not record swarm bot exchange", exc_info=True)
        stored_workspace = getattr(session_resp, "workspace", None) or workspace
        if not delivered:
            return SwarmDelegationResult(
                session_id=target_session_id,
                workspace=stored_workspace,
                isolated_workspace=isolated,
                exchange_id=exchange_id,
                error=failure_reason or "The runner declined the task.",
            )
        return SwarmDelegationResult(
            session_id=target_session_id,
            workspace=stored_workspace,
            isolated_workspace=isolated,
            exchange_id=exchange_id,
        )

    async def cancel(self, dispatch: SwarmDispatch) -> None:
        session_id = dispatch.node.session_id
        if not session_id:
            return
        interrupt = getattr(self.request.app.state, "session_interrupt", None)
        if interrupt is None:
            return
        try:
            await interrupt(self.request, session_id)
        except OmnigentError:
            return


def create_swarm_runs_router(
    swarm_store: SwarmStore | None,
    *,
    conversation_store: Any,
    bot_store: Any | None = None,
    agent_store: Any | None = None,
    project_store: Any | None = None,
    artifact_store: Any | None = None,
    auth_provider: Any | None = None,
    permission_store: PermissionStore | None = None,
    service: SwarmOrchestrationService | None = None,
) -> APIRouter:
    """Build the ``/swarm-runs`` router; mount with ``prefix="/v1"``."""
    router = APIRouter()
    if service is None and swarm_store is not None:
        service = SwarmOrchestrationService(swarm_store, artifact_store=artifact_store)

    def _service() -> SwarmOrchestrationService:
        if service is None:
            raise OmnigentError(
                "Swarm runs are not available on this server", code=ErrorCode.NOT_FOUND
            )
        return service

    def _executor(request: Request, user_id: str | None) -> SwarmExecutor:
        override = getattr(request.app.state, "swarm_executor", None)
        if override is not None:
            return override
        return BotSwarmExecutor(
            request=request,
            user_id=user_id,
            conversation_store=conversation_store,
            bot_store=bot_store,
            agent_store=agent_store,
            project_store=project_store,
        )

    def _user(request: Request) -> str | None:
        return require_user(request, auth_provider)

    def _human_user(request: Request, action: str) -> str | None:
        user_id = _user(request)
        if request_from_agent(request):
            raise OmnigentError(
                f"Only a person can {action}.",
                code=ErrorCode.FORBIDDEN,
            )
        return user_id

    def _swarm_error(exc: SwarmStateError) -> OmnigentError:
        return OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT)

    async def _validate_workflow_id(user_id: str | None, workflow_id: str | None) -> str | None:
        if not workflow_id:
            return None
        store = workflows_module.open_store(conversation_store)
        if store is None:
            raise OmnigentError(
                "Workflows are not available on this server", code=ErrorCode.NOT_FOUND
            )
        found = await asyncio.to_thread(
            readable_workflow,
            store,
            workflow_id,
            user_id,
            permission_store=permission_store,
        )
        if found is None:
            raise OmnigentError("Workflow not found", code=ErrorCode.NOT_FOUND)
        return found[0].id

    @router.post("/swarm-runs", status_code=201)
    async def create_swarm_run(request: Request, body: SwarmRunCreateRequest) -> SwarmRun:
        """Validate and start a swarm dependency graph."""
        user_id = _user(request)
        workflow_id = await _validate_workflow_id(user_id, body.workflow_id)
        if body.project_id:
            from omnigent.server.routes._session_create_validation import (
                _require_absolute_host_workspace,
            )

            project = (
                await asyncio.to_thread(project_store.get, body.project_id, user_id=user_id)
                if project_store is not None
                else None
            )
            if project is None:
                raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
            if project.config.get("host_type") == "managed":
                raise OmnigentError(
                    "Swarm projects need a connected host.", code=ErrorCode.INVALID_INPUT
                )
            # Snapshot one target for the entire graph, including later retries.
            # Never mix a different host with a saved checkout path.
            first = body.nodes[0]
            host = project.config.get("host_id") or first.host_id
            workspace = project.config.get("workspace") or first.workspace
            if not isinstance(host, str) or not host or not isinstance(workspace, str):
                raise OmnigentError(
                    "Choose a host and Git workspace for this project.",
                    code=ErrorCode.INVALID_INPUT,
                )
            _require_absolute_host_workspace(workspace)
            for node in body.nodes:
                if node.host_id not in (None, host) or node.workspace not in (None, workspace):
                    raise OmnigentError(
                        "Project target changed. Refresh before starting.",
                        code=ErrorCode.INVALID_INPUT,
                    )
                node.host_id = host
                node.workspace = workspace
        if body.parent_run_id:
            parent = await _service().get_run(user_id, body.parent_run_id)
            if parent is None:
                raise OmnigentError("Parent run not found", code=ErrorCode.NOT_FOUND)
            if body.delegation_depth <= parent.delegation_depth:
                raise OmnigentError(
                    "Child runs must increase delegation_depth",
                    code=ErrorCode.INVALID_INPUT,
                )
        try:
            run = await _service().create_run(
                user_id,
                body,
                workflow_id=workflow_id,
            )
        except SwarmStateError as exc:
            raise _swarm_error(exc) from exc
        executor = _executor(request, user_id)
        advanced = await _service().advance_run(user_id, run.id, executor)
        return advanced or run

    @router.get("/swarm-runs")
    async def list_swarm_runs(
        request: Request,
        limit: int = Query(default=50, ge=1, le=100),
    ) -> SwarmRunListResponse:
        """List the caller's swarm runs newest first."""
        user_id = _user(request)
        runs = await _service().list_runs(user_id, limit=limit)
        return SwarmRunListResponse(runs=runs)

    @router.get("/swarm-runs/{run_id}")
    async def get_swarm_run(request: Request, run_id: str) -> SwarmRun:
        """Return one swarm run with its graph, outputs, conflicts and report."""
        user_id = _user(request)
        run = await _service().get_run(user_id, run_id)
        if run is None:
            raise OmnigentError("Swarm run not found", code=ErrorCode.NOT_FOUND)
        return run

    @router.post("/swarm-runs/{run_id}/tick")
    async def tick_swarm_run(request: Request, run_id: str) -> SwarmRun:
        """Reap timed-out workers and start ready nodes up to the run's caps."""
        user_id = _user(request)
        run = await _service().advance_run(user_id, run_id, _executor(request, user_id))
        if run is None:
            raise OmnigentError("Swarm run not found", code=ErrorCode.NOT_FOUND)
        return run

    @router.post("/swarm-runs/{run_id}/cancel")
    async def cancel_swarm_run(
        request: Request, run_id: str, body: SwarmCancelRequest | None = None
    ) -> SwarmRun:
        """Cancel pending/running nodes; completed work stays in the report."""
        user_id = _user(request)
        reason = body.reason.strip() if body and body.reason.strip() else None
        run = await _service().cancel_run(
            user_id, run_id, _executor(request, user_id), reason=reason
        )
        if run is None:
            raise OmnigentError("Swarm run not found", code=ErrorCode.NOT_FOUND)
        return run

    @router.post("/swarm-runs/{run_id}/recover")
    async def recover_swarm_run(
        request: Request,
        run_id: str,
        force_orphans: bool = Query(default=False),
    ) -> SwarmRun:
        """Requeue or fail interrupted running children after a restart."""
        user_id = _user(request)
        run = await _service().recover_run(
            user_id,
            run_id,
            _executor(request, user_id),
            force_orphans=force_orphans,
        )
        if run is None:
            raise OmnigentError("Swarm run not found", code=ErrorCode.NOT_FOUND)
        return run

    @router.post("/swarm-runs/{run_id}/nodes/{node_id}/callback")
    async def node_callback(
        request: Request,
        run_id: str,
        node_id: str,
        body: SwarmCallbackRequest,
    ) -> SwarmCallbackResult:
        """Accept a child's idempotent completion or failure callback."""
        user_id = _user(request)
        raw_source = (request.headers.get(ORCHESTRATION_SOURCE_HEADER) or "").strip()
        if not raw_source:
            raise OmnigentError(
                f"Callback requires the {ORCHESTRATION_SOURCE_HEADER} header "
                "naming the node's child session",
                code=ErrorCode.FORBIDDEN,
            )
        run = await _service().get_run(user_id, run_id)
        if run is None:
            raise OmnigentError("Swarm run not found", code=ErrorCode.NOT_FOUND)
        node = run.nodes.get(node_id)
        if node is None:
            raise OmnigentError(f"Unknown swarm node {node_id!r}", code=ErrorCode.NOT_FOUND)
        if not node.session_id or raw_source != node.session_id:
            raise OmnigentError(
                "Callback source does not match the node's child session",
                code=ErrorCode.FORBIDDEN,
            )
        if user_id not in (None, RESERVED_USER_LOCAL):
            if permission_store is None:
                raise OmnigentError(
                    "Swarm callbacks need session permissions on this server",
                    code=ErrorCode.FORBIDDEN,
                )
            source = await asyncio.to_thread(
                require_private_bound_source,
                request,
                user_id,
                conversation_store,
                permission_store,
                owner_private=True,
            )
        else:
            source = await asyncio.to_thread(conversation_store.get_conversation, raw_source)
            if source is None:
                raise OmnigentError(
                    "Callback source does not name an available child session",
                    code=ErrorCode.FORBIDDEN,
                )
            token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
            if (
                not source.runner_id
                or not token
                or token_bound_runner_id(token) != source.runner_id
            ):
                raise OmnigentError(
                    "Callback requires the child session's bound runner",
                    code=ErrorCode.FORBIDDEN,
                )
        if source.id != node.session_id:
            raise OmnigentError(
                "Callback source does not match the node's child session",
                code=ErrorCode.FORBIDDEN,
            )
        try:
            result = await _service().handle_callback(
                user_id, run_id, node_id, body, _executor(request, user_id)
            )
        except SwarmStateError as exc:
            raise _swarm_error(exc) from exc
        if result is None:
            raise OmnigentError("Swarm run not found", code=ErrorCode.NOT_FOUND)
        return result

    @router.post("/swarm-runs/{run_id}/nodes/{node_id}/heartbeat")
    async def node_heartbeat(request: Request, run_id: str, node_id: str) -> SwarmRun:
        """Record a child heartbeat for timeout and restart recovery."""
        user_id = _user(request)
        try:
            run = await _service().heartbeat(user_id, run_id, node_id)
        except SwarmStateError as exc:
            raise _swarm_error(exc) from exc
        if run is None:
            raise OmnigentError("Swarm run not found", code=ErrorCode.NOT_FOUND)
        return run

    @router.post("/swarm-runs/{run_id}/nodes/{node_id}/approve")
    async def approve_node(
        request: Request,
        run_id: str,
        node_id: str,
        body: SwarmApprovalRequest | None = None,
    ) -> SwarmRun:
        """Approve a sensitive node before its child is spawned."""
        user_id = _human_user(request, "approve a sensitive swarm node")
        try:
            run = await _service().approve_node(
                user_id,
                run_id,
                node_id,
                body or SwarmApprovalRequest(),
                _executor(request, user_id),
            )
        except SwarmStateError as exc:
            raise _swarm_error(exc) from exc
        if run is None:
            raise OmnigentError("Swarm run not found", code=ErrorCode.NOT_FOUND)
        return run

    @router.post("/swarm-runs/{run_id}/nodes/{node_id}/retry")
    async def retry_node(
        request: Request,
        run_id: str,
        node_id: str,
        body: SwarmRetryRequest | None = None,
    ) -> SwarmRun:
        """Retry one failed branch while keeping completed siblings."""
        user_id = _user(request)
        try:
            run = await _service().retry_node(
                user_id,
                run_id,
                node_id,
                include_dependents=(body or SwarmRetryRequest()).include_dependents,
                executor=_executor(request, user_id),
            )
        except SwarmStateError as exc:
            raise _swarm_error(exc) from exc
        if run is None:
            raise OmnigentError("Swarm run not found", code=ErrorCode.NOT_FOUND)
        return run

    @router.post("/swarm-runs/{run_id}/nodes/{node_id}/resolve")
    async def resolve_node(
        request: Request,
        run_id: str,
        node_id: str,
        body: SwarmNodeResolveRequest,
    ) -> SwarmRun:
        """Resolve uncertain results or a rejected review before consolidation."""
        user_id = _human_user(request, "resolve a swarm result")
        try:
            run = await _service().resolve_node(
                user_id, run_id, node_id, body, _executor(request, user_id)
            )
        except SwarmStateError as exc:
            raise _swarm_error(exc) from exc
        if run is None:
            raise OmnigentError("Swarm run not found", code=ErrorCode.NOT_FOUND)
        return run

    @router.post("/swarm-runs/{run_id}/conflicts/{conflict_id}/resolve")
    async def resolve_conflict(
        request: Request,
        run_id: str,
        conflict_id: str,
        body: SwarmConflictResolveRequest,
    ) -> SwarmRun:
        """Resolve conflicting patches/files before consolidation."""
        user_id = _human_user(request, "resolve a swarm conflict")
        try:
            run = await _service().resolve_conflict(
                user_id, run_id, conflict_id, body, _executor(request, user_id)
            )
        except SwarmStateError as exc:
            raise _swarm_error(exc) from exc
        if run is None:
            raise OmnigentError("Swarm run not found", code=ErrorCode.NOT_FOUND)
        return run

    return router


def swarm_artifact_key(run_id: str, node_id: str, artifact_id: str) -> str:
    """Stable artifact-store key for a swarm artifact reference."""
    return f"swarm-runs/{run_id}/{node_id}/{artifact_id}"
