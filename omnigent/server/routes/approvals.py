"""Approval Center routes: authorized pending queue and atomic decisions."""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.routing import RunnerRouter
from omnigent.server.approval_center import (
    collect_pending_actions,
    decision_resolve_data,
    get_pending_action,
    resolve_approval,
)
from omnigent.server.auth import (
    LEVEL_EDIT,
    RESERVED_USER_LOCAL,
    AuthProvider,
    request_is_machine_principal,
)
from omnigent.server.routes._agent_origin import is_agent_connection
from omnigent.server.routes._auth_helpers import (
    attribution_user,
    require_access_and_level,
    require_user,
)
from omnigent.server.routes._errors import session_not_found
from omnigent.server.routes._sessions.helpers import _apply_pending_policy_ask_writes
from omnigent.server.session_live_state import settle_pending_count_writes
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.approval_decision_store import ApprovalDecisionStore
from omnigent.stores.permission_store import PermissionStore

MAX_COMMENT_CHARS = 2000


def approval_store_for_request(
    request: object,
    *,
    fallback: ApprovalDecisionStore | None = None,
) -> ApprovalDecisionStore | None:
    """Return the app's approval decision store, or *fallback* in unit routers."""
    state = getattr(getattr(request, "app", None), "state", None)
    store = getattr(state, "approval_decision_store", None)
    return store if store is not None else fallback


class ApprovalDecisionRequest(BaseModel):
    """Body for ``POST /v1/approvals/{session_id}/{elicitation_id}/decision``."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    decision: Literal["approve", "deny", "request_changes", "cancel"]
    expected_digest: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    comment: str | None = Field(default=None, max_length=MAX_COMMENT_CHARS)
    content: dict[str, str | int | float | bool | list[str] | None] | None = None
    meta: dict[str, Any] | None = Field(default=None, alias="_meta")


def human_decision_caller(request: object) -> bool:
    """Whether *request* is a human surface, not an agent or machine caller."""
    return (
        isinstance(request, Request)
        and not is_agent_connection(request)
        and not (request_is_machine_principal(request))
    )


def require_human_decider(request: object) -> None:
    """Refuse agent/runner or machine callers on Approval Center routes."""
    if not human_decision_caller(request):
        raise OmnigentError(
            "Only a human can decide approval requests; agents cannot approve their own actions.",
            code=ErrorCode.FORBIDDEN,
        )


def register_approval_center_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    runner_router: RunnerRouter | None = None,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> None:
    """Register the Approval Center routes on the sessions router."""

    async def _user(request: Request) -> str | None:
        return require_user(request, auth_provider)

    @router.get("/approvals")
    async def list_approvals(request: Request) -> dict[str, Any]:
        """List every pending approval the caller may decide."""
        require_human_decider(request)
        user_id = await _user(request)
        return await asyncio.to_thread(
            collect_pending_actions,
            conversation_store=conversation_store,
            permission_store=permission_store,
            agent_store=agent_store,
            user_id=user_id,
        )

    @router.get("/approvals/count")
    async def count_approvals(request: Request) -> dict[str, Any]:
        """Return the caller's live pending count and queue revision."""
        require_human_decider(request)
        user_id = await _user(request)
        queue = await asyncio.to_thread(
            collect_pending_actions,
            conversation_store=conversation_store,
            permission_store=permission_store,
            agent_store=agent_store,
            user_id=user_id,
        )
        return {
            "pending_count": queue["pending_count"],
            "expired_count": queue["expired_count"],
            "revision": queue["revision"],
            "server_time": queue["server_time"],
        }

    @router.get("/approvals/{session_id}/{elicitation_id}")
    async def get_approval(
        request: Request, session_id: str, elicitation_id: str
    ) -> dict[str, Any]:
        """Return one normalized pending action the caller may decide."""
        require_human_decider(request)
        user_id = await _user(request)
        action = await asyncio.to_thread(
            get_pending_action,
            session_id=session_id,
            elicitation_id=elicitation_id,
            conversation_store=conversation_store,
            agent_store=agent_store,
        )
        if action is None:
            raise OmnigentError("Approval request not found.", code=ErrorCode.NOT_FOUND)
        from omnigent.server.approval_center import required_level_for

        await require_access_and_level(
            user_id,
            action["session_id"],
            required_level_for(action),
            permission_store,
            conversation_store,
        )
        return action

    @router.post("/approvals/{session_id}/{elicitation_id}/decision")
    async def decide_approval(
        request: Request,
        session_id: str,
        elicitation_id: str,
        body: ApprovalDecisionRequest,
    ) -> dict[str, Any]:
        """Atomically decide one frozen pending payload."""
        require_human_decider(request)
        user_id = await _user(request)
        access = await require_access_and_level(
            user_id,
            session_id,
            LEVEL_EDIT,
            permission_store,
            conversation_store,
        )
        conv = access.conversation
        if conv is None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is None:
                raise session_not_found()
        approval_store = approval_store_for_request(request)
        resolve_data = decision_resolve_data(
            elicitation_id,
            body.decision,
            body.comment,
            body.content,
            body.meta,
        )
        record, _handled = await resolve_approval(
            session_id=session_id,
            elicitation_id=elicitation_id,
            data=resolve_data,
            decision=body.decision,
            expected_digest=body.expected_digest,
            comment=body.comment,
            content=body.content,
            meta=body.meta,
            actor=attribution_user(user_id) or RESERVED_USER_LOCAL,
            user_id=user_id,
            conversation_store=conversation_store,
            permission_store=permission_store,
            approval_store=approval_store,
            runner_router=runner_router,
            agent_store=agent_store,
            require_pending=True,
        )
        await settle_pending_count_writes()
        await _apply_pending_policy_ask_writes(
            session_id,
            conv,
            conversation_store,
            agent_store,
            resolve_data,
        )
        queue = await asyncio.to_thread(
            collect_pending_actions,
            conversation_store=conversation_store,
            permission_store=permission_store,
            agent_store=agent_store,
            user_id=user_id,
        )
        return {
            "decision": record.to_json() if record is not None else None,
            "pending_count": queue["pending_count"],
            "expired_count": queue["expired_count"],
            "revision": queue["revision"],
            "server_time": queue["server_time"],
        }
