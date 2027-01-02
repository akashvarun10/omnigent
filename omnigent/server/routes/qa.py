"""Isolated engineering QA run and evidence report routes (``/v1/qa``)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import threading
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from omnigent.db.utils import now_epoch
from omnigent.entities.qa import (
    InvalidQaConfigError,
    QaRun,
    normalize_qa_repository,
    normalize_qa_sha,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.qa.engine import QaService
from omnigent.server.auth import AuthProvider
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.routes._auth_helpers import require_user
from omnigent.stores import ConversationStore
from omnigent.stores.artifact_store import ArtifactStore
from omnigent.stores.qa_store import QA_PAGE_MAX, InvalidQaCursorError

_logger = logging.getLogger(__name__)


class CreateQaRunRequest(BaseModel):
    """Manual request to test one repository revision."""

    model_config = ConfigDict(extra="forbid")

    repository: str
    pull_request_number: int | None = Field(default=None, ge=0)
    base_sha: str
    head_sha: str


def verify_github_webhook_signature(
    secret: str, body: bytes, signature_header: str | None
) -> bool:
    """Verify GitHub's ``sha256=`` HMAC over the raw webhook request body."""
    if not secret or not signature_header:
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header.strip())


def require_engineering_qa(request: Request) -> None:
    """Reject QA requests unless the live server enables the feature."""
    flags = getattr(request.app.state, "feature_flags", None) or FeatureFlags()
    if not flags.enabled(Feature.ENGINEERING_QA):
        raise OmnigentError("Engineering QA is disabled on this server", code=ErrorCode.NOT_FOUND)


def serialize_qa_run(run: QaRun) -> dict[str, Any]:
    """Return the public API object for a stored QA run."""
    report = run.report or {}
    return {
        "id": run.id,
        "object": "qa.run",
        "repository": run.repository,
        "pull_request_number": run.pull_request_number,
        "base_sha": run.base_sha,
        "head_sha": run.head_sha,
        "trigger": run.trigger,
        "event_id": run.event_id,
        "trusted": run.trusted,
        "fork_repository": run.fork_repository,
        "status": run.status,
        "verdict": run.verdict,
        "approved": run.approved,
        "approved_head_sha": run.approved_head_sha(),
        "approved_base_sha": run.approved_base_sha(),
        "stale": run.stale,
        "stale_reason": run.stale_reason,
        "blocked_reason": report.get("blocked_reason"),
        "previous_run_id": run.previous_run_id,
        "check_config": run.check_config,
        "config_digest": run.config_digest,
        "pr_updated_at": run.pr_updated_at,
        "changed_files": report.get("changed_files", []),
        "ui_changed": report.get("ui_changed", False),
        "evidence_available": report.get("evidence_available", False),
        "checks": report.get("checks", []),
        "findings": report.get("findings", []),
        "review": report.get("review"),
        "evidence": report.get("evidence", []),
        "error": report.get("error"),
        "created_at": run.created_at,
        "updated_at": run.updated_at,
        "started_at": run.started_at,
        "completed_at": run.completed_at,
    }


def _invalid(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.INVALID_INPUT)


def _parse_pr_updated_at(pull_request: Mapping[str, Any]) -> int | None:
    """Parse the verified GitHub PR ``updated_at`` timestamp into epoch seconds."""
    raw = pull_request.get("updated_at")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return int(parsed.timestamp())


def create_qa_router(
    conversation_store: ConversationStore,
    artifact_store: ArtifactStore,
    *,
    auth_provider: AuthProvider | None = None,
) -> APIRouter:
    """Build the QA router, mounted under ``/v1``.

    Routes check the live feature flag on every request. Tests and deployments
    may inject a configured :class:`QaService` on ``app.state.qa_service``.
    """
    router = APIRouter()
    service_lock = threading.Lock()

    def _service(request: Request) -> QaService:
        existing = getattr(request.app.state, "qa_service", None)
        if isinstance(existing, QaService):
            return existing
        with service_lock:
            existing = getattr(request.app.state, "qa_service", None)
            if isinstance(existing, QaService):
                return existing
            location = getattr(conversation_store, "storage_location", None)
            if not isinstance(location, str) or not location:
                raise OmnigentError(
                    "Engineering QA storage is unavailable",
                    code=ErrorCode.STORAGE_UNAVAILABLE,
                )
            try:
                service = QaService.from_environment(location, artifact_store)
            except Exception as exc:
                _logger.warning("Engineering QA storage is unavailable: %s", exc)
                raise OmnigentError(
                    "Engineering QA storage is unavailable",
                    code=ErrorCode.STORAGE_UNAVAILABLE,
                ) from exc
            request.app.state.qa_service = service
            return service

    @router.post("/qa/runs", status_code=202)
    async def create_qa_run(request: Request, body: CreateQaRunRequest) -> dict[str, Any]:
        """Start or deduplicate a QA report for one repository revision."""
        require_engineering_qa(request)
        user_id = require_user(request, auth_provider)
        try:
            repository = normalize_qa_repository(body.repository)
            base_sha = normalize_qa_sha(body.base_sha, field="base_sha")
            head_sha = normalize_qa_sha(body.head_sha, field="head_sha")
        except (InvalidQaConfigError, ValueError) as exc:
            raise _invalid(str(exc)) from exc
        service = _service(request)
        run, _created = await service.submit_run(
            user_id=user_id,
            repository=repository,
            pull_request_number=body.pull_request_number,
            base_sha=base_sha,
            head_sha=head_sha,
            trigger="manual",
            event_id=None,
            # Manual requests lack verified PR metadata and are never trusted.
            trusted=False,
            fork_repository=None,
            pr_updated_at=now_epoch(),
        )
        return serialize_qa_run(run)

    @router.post("/qa/events/github", status_code=202)
    async def github_webhook(request: Request) -> dict[str, Any]:
        """Trigger QA from a verified GitHub ``pull_request`` webhook event."""
        require_engineering_qa(request)
        service = _service(request)
        secret = service.webhook_secret
        if not secret:
            raise OmnigentError(
                "GitHub QA webhook is not configured",
                code=ErrorCode.RUNNER_UNAVAILABLE,
            )
        raw_body = await request.body()
        if not verify_github_webhook_signature(
            secret, raw_body, request.headers.get("X-Hub-Signature-256")
        ):
            raise OmnigentError("Invalid GitHub webhook signature", code=ErrorCode.UNAUTHORIZED)
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _invalid("Invalid webhook payload") from exc
        event = request.headers.get("X-GitHub-Event", "")
        if event != "pull_request":
            return {"ignored": True, "reason": "unsupported_event"}
        if not isinstance(payload, Mapping):
            raise _invalid("Invalid webhook payload")
        action = payload.get("action")
        if action not in ("opened", "synchronize", "reopened"):
            return {"ignored": True, "reason": "unsupported_action"}
        try:
            repository = normalize_qa_repository(payload["repository"]["full_name"])
            number = payload["number"]
            pull_request = payload["pull_request"]
            base_sha = normalize_qa_sha(pull_request["base"]["sha"], field="base_sha")
            head_sha = normalize_qa_sha(pull_request["head"]["sha"], field="head_sha")
            if isinstance(number, bool) or not isinstance(number, int) or number < 0:
                raise InvalidQaConfigError("number must be a non-negative integer")
        except (KeyError, TypeError, InvalidQaConfigError) as exc:
            raise _invalid(f"Invalid pull_request webhook payload: {exc}") from exc
        head_repo = pull_request.get("head", {}).get("repo")
        head_full_name = head_repo.get("full_name") if isinstance(head_repo, Mapping) else None
        head_is_same_repo = (
            isinstance(head_full_name, str)
            and head_full_name.lower() == repository.lower()
            and isinstance(head_repo, Mapping)
            and not head_repo.get("fork")
        )
        trusted = head_is_same_repo and service.trust_policy.trusts(repository)
        try:
            fork_repository = (
                normalize_qa_repository(head_full_name)
                if isinstance(head_full_name, str) and not head_is_same_repo
                else None
            )
        except InvalidQaConfigError as exc:
            raise _invalid(f"Invalid pull_request webhook payload: {exc}") from exc
        delivery_id = (request.headers.get("X-GitHub-Delivery") or "").strip()[:128] or None
        run, _created = await service.submit_run(
            user_id=service.webhook_owner,
            repository=repository,
            pull_request_number=number,
            base_sha=base_sha,
            head_sha=head_sha,
            trigger="github_event",
            event_id=delivery_id,
            trusted=trusted,
            fork_repository=fork_repository,
            pr_updated_at=_parse_pr_updated_at(pull_request),
        )
        return serialize_qa_run(run)

    @router.get("/qa/runs")
    async def list_qa_runs(
        request: Request,
        repository: str | None = None,
        pull_request_number: int | None = Query(default=None, ge=0),
        head_sha: str | None = None,
        limit: int = Query(default=50, ge=1, le=QA_PAGE_MAX),
        after: str | None = None,
    ) -> dict[str, Any]:
        """List the caller's QA reports newest first."""
        require_engineering_qa(request)
        user_id = require_user(request, auth_provider)
        try:
            normalized_repository = (
                normalize_qa_repository(repository) if repository is not None else None
            )
            normalized_head = (
                normalize_qa_sha(head_sha, field="head_sha") if head_sha is not None else None
            )
        except InvalidQaConfigError as exc:
            raise _invalid(str(exc)) from exc
        service = _service(request)
        try:
            page, next_cursor = await asyncio.to_thread(
                service.store.list_page,
                user_id=user_id,
                repository=normalized_repository,
                pull_request_number=pull_request_number,
                head_sha=normalized_head,
                limit=limit,
                after=after,
            )
        except (InvalidQaCursorError, ValueError) as exc:
            raise _invalid(str(exc)) from exc
        return {
            "object": "list",
            "data": [serialize_qa_run(run) for run in page],
            "next_cursor": next_cursor,
            "has_more": next_cursor is not None,
        }

    @router.get("/qa/runs/{run_id}")
    async def get_qa_run(request: Request, run_id: str) -> dict[str, Any]:
        """Return one of the caller's QA reports."""
        require_engineering_qa(request)
        user_id = require_user(request, auth_provider)
        service = _service(request)
        run = await asyncio.to_thread(service.store.get, run_id, user_id=user_id)
        if run is None:
            raise OmnigentError("QA report not found", code=ErrorCode.NOT_FOUND)
        return serialize_qa_run(run)

    @router.get("/qa/runs/{run_id}/artifacts/{artifact_id}")
    async def get_qa_artifact(request: Request, run_id: str, artifact_id: str) -> Response:
        """Download one redacted QA evidence artifact."""
        require_engineering_qa(request)
        user_id = require_user(request, auth_provider)
        service = _service(request)
        run = await asyncio.to_thread(service.store.get, run_id, user_id=user_id)
        if run is None:
            raise OmnigentError("QA report not found", code=ErrorCode.NOT_FOUND)
        evidence = (run.report or {}).get("evidence") or []
        entry = next(
            (
                item
                for item in evidence
                if isinstance(item, dict)
                and item.get("id") == artifact_id
                and item.get("status") == "captured"
            ),
            None,
        )
        if entry is None or not isinstance(entry.get("storage_key"), str):
            raise OmnigentError("QA artifact not found", code=ErrorCode.NOT_FOUND)
        try:
            data = await asyncio.to_thread(service.artifact_store.get, entry["storage_key"])
        except (KeyError, ValueError, OSError) as exc:
            raise OmnigentError("QA artifact not found", code=ErrorCode.NOT_FOUND) from exc
        return Response(
            content=data,
            media_type=entry.get("media_type") or "application/octet-stream",
        )

    return router
