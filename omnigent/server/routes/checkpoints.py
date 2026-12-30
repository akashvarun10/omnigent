"""Routes for hidden-ref Git worktree checkpoints."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, NoReturn

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ, AuthProvider
from omnigent.server.routes._auth_helpers import get_user_id, require_access
from omnigent.server.routes._errors import session_not_found
from omnigent.server.worktree_checkpoints import (
    CheckpointError,
    CheckpointNotFoundError,
    CheckpointValidationError,
    NotAGitRepoError,
    create_checkpoint,
    list_checkpoints,
    restore_checkpoint,
)
from omnigent.stores import ConversationStore
from omnigent.stores.permission_store import PermissionStore


class CreateCheckpointRequest(BaseModel):
    """Request body for ``POST /sessions/{session_id}/checkpoints``."""

    label: str | None = Field(default=None, max_length=200)


def _raise_checkpoint_error(exc: CheckpointError) -> NoReturn:
    """Translate domain checkpoint errors into canonical ``OmnigentError`` responses."""
    if isinstance(exc, (CheckpointValidationError, NotAGitRepoError)):
        raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
    if isinstance(exc, CheckpointNotFoundError):
        raise OmnigentError(str(exc), code=ErrorCode.NOT_FOUND) from exc
    raise OmnigentError(str(exc), code=ErrorCode.INTERNAL_ERROR) from exc


def create_checkpoints_router(
    conversation_store: ConversationStore,
    *,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> APIRouter:
    """Create the FastAPI router for per-session worktree checkpoints.

    :param conversation_store: Store used to resolve a session's workspace path.
    :param auth_provider: Optional authentication provider for user extraction.
    :param permission_store: Optional permission store for multi-user access checks.
    :returns: Configured :class:`APIRouter` mounted under ``/v1``.
    """
    router = APIRouter()

    async def _resolve_workspace(request: Request, session_id: str, level: int) -> Path:
        if permission_store is not None:
            user_id = get_user_id(request, auth_provider)
            await require_access(user_id, session_id, level, permission_store, conversation_store)

        conversation = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conversation is None:
            raise session_not_found()
        if not conversation.workspace:
            raise OmnigentError("Session workspace not found", code=ErrorCode.NOT_FOUND)
        return Path(conversation.workspace)

    @router.get("/sessions/{session_id}/checkpoints")
    async def get_session_checkpoints(request: Request, session_id: str) -> dict[str, Any]:
        """List hidden-ref worktree checkpoints for *session_id* (newest first)."""
        workspace = await _resolve_workspace(request, session_id, LEVEL_READ)
        try:
            checkpoints = await asyncio.to_thread(list_checkpoints, workspace, session_id)
        except CheckpointError as exc:
            _raise_checkpoint_error(exc)
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        return {"checkpoints": [item.to_dict() for item in checkpoints]}

    @router.post("/sessions/{session_id}/checkpoints", status_code=201)
    async def create_session_checkpoint(
        request: Request,
        session_id: str,
        body: CreateCheckpointRequest | None = None,
    ) -> dict[str, Any]:
        """Create a new hidden-ref worktree checkpoint for *session_id*."""
        workspace = await _resolve_workspace(request, session_id, LEVEL_EDIT)
        label = body.label if body is not None else None
        try:
            checkpoint = await asyncio.to_thread(create_checkpoint, workspace, session_id, label)
        except CheckpointError as exc:
            _raise_checkpoint_error(exc)
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        return checkpoint.to_dict()

    @router.post("/sessions/{session_id}/checkpoints/{checkpoint_id}/restore")
    async def restore_session_checkpoint(
        request: Request,
        session_id: str,
        checkpoint_id: str,
    ) -> dict[str, Any]:
        """Restore working-tree files from a hidden-ref checkpoint for *session_id*."""
        workspace = await _resolve_workspace(request, session_id, LEVEL_EDIT)
        try:
            checkpoint = await asyncio.to_thread(
                restore_checkpoint, workspace, session_id, checkpoint_id
            )
        except CheckpointError as exc:
            _raise_checkpoint_error(exc)
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        return checkpoint.to_dict()

    return router
