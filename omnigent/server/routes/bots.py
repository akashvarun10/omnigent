"""REST API routes for Omnigent Bots (``/v1/bots``).

Manages the per-user Jarvis primary bot and specialist fleet, bot-scoped
memory, runtime switching, typed bot-to-bot delegation with server-derived
provenance and hop guards, session handoffs, sanitized project digests, and
exchange history.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from dataclasses import replace as dataclass_replace
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import StatementError
from starlette.datastructures import Headers

from omnigent.db.utils import now_epoch
from omnigent.entities import Conversation, ConversationItem, MessageData
from omnigent.entities.bot_budget import BotBudgetConfig
from omnigent.entities.scheduled_task import MAX_SCHEDULED_TASK_POLICIES, ScheduledTaskPolicy
from omnigent.errors import ErrorCode, OmnigentError, StaleCursorError
from omnigent.harness_aliases import canonicalize_harness
from omnigent.messaging.contracts import ChannelType, VerifiedInboundEvent, WebhookRejected
from omnigent.messaging.identity import (
    MESSAGING_REPLY_SESSION_LABEL_KEY,
    MESSAGING_REPLY_THREAD_LABEL_KEY,
    REMOTE_CHANNEL_SESSION_LABEL_KEY,
    is_memory_isolated_session,
)
from omnigent.messaging.store import ChannelRecord, MessagingStore, PairingRecord
from omnigent.planes.session_harness import resolve_continuation_harness
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.auth import LEVEL_READ, RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.bot_context import (
    BOT_TEMPLATES,
    MAX_BOT_HOP_DEPTH,
    build_and_freeze_bot_snapshot,
    build_bot_delegation_envelope,
    build_project_context_digest,
    compute_snapshot_stale,
    effective_parent_hop_depth,
    validate_bot_hop,
)
from omnigent.server.bot_dream import BotDreamConsolidator
from omnigent.server.bot_memory_guard import (
    BOT_CORE_CHAR_LIMIT,
    SHARED_PROFILE_CHAR_LIMIT,
    curated_char_count,
    curated_usage_percent,
    parse_curated_entries,
)
from omnigent.server.bot_memory_provider import BotMemoryProvider, HindsightRecallMode
from omnigent.server.bot_playbooks import BotPlaybookSynthesizer
from omnigent.server.proactive_agent import PROACTIVE_AGENT_IDS, reject_proactive_agent_id
from omnigent.server.routes._auth_helpers import require_access, require_user
from omnigent.server.routes._host_launch import resolve_host_liveness_window_s
from omnigent.server.routes._session_create_validation import (
    _require_absolute_host_workspace,
    validate_session_agent,
)
from omnigent.server.routes._workspace_validation import WorkspaceValidationError, _ask_host_stat
from omnigent.server.routes.messaging import create_messaging_router
from omnigent.server.routes.scheduled_task_permissions import request_from_agent
from omnigent.server.routes.session_policies import require_registered_policy_handler
from omnigent.server.schemas import (
    MAX_MCP_REGISTRY_SERVICES,
    USER_SESSION_TITLE_MAX_CHARS,
    McpRegistryServiceId,
    ProjectSessionCreateRequest,
    SessionCreateInput,
    SessionCreateRequest,
    SessionEventInput,
    SessionGitOptions,
    SessionStartupInput,
)
from omnigent.server.session_handoff import (
    HANDOFF_PAGE_SIZE,
    MAX_HANDOFF_SCANNED_ITEMS,
    StructuredTransfer,
    build_handoff_prompt,
    compare_receiver_summary,
    compute_source_revision,
    extract_item_text,
    extract_structured_transfer,
    find_attempt_receiver_summary,
    harness_enforces_tool_free_verification,
    render_verified_transfer_prompt,
)
from omnigent.server.session_orchestration import require_private_bound_source
from omnigent.server.startup_inputs import StartupInputContext
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.bot_store import (
    BOT_ID_PATTERN,
    MAX_LINKED_PROJECT_IDS,
    MAX_MEMORY_CONTENT_BYTES,
    MAX_THREAD_SESSION_IDS,
    PRIMARY_BOT_ID,
    BotCuratedMemory,
    BotExchangeRecord,
    BotHandoffTransferRecord,
    BotMemoryEntry,
    BotRecord,
    BotStore,
    render_bot_memory_markdown,
)
from omnigent.stores.conversation_store import (
    BOT_ID_LABEL_KEY,
    BOT_NO_MEMORY_LABEL_KEY,
    BOT_SLUG_LABEL_KEY,
    BOT_THREAD_KIND_LABEL_KEY,
    HANDOFF_MODE_LABEL_KEY,
    HANDOFF_SOURCE_HARNESS_LABEL_KEY,
    HANDOFF_SOURCE_LABEL_KEY,
    HANDOFF_STATUS_LABEL_KEY,
    HANDOFF_TOOL_FREE_LABEL_KEY,
    HANDOFF_TRANSFER_LABEL_KEY,
    STUCK_LABEL_KEY,
)
from omnigent.stores.host_store import host_is_live
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.project_store import ProjectStore
from omnigent.stores.scheduled_task_store import ScheduledTaskStore
from omnigent.util.reasoning_effort import EFFORT_CLEAR_VALUES
from omnigent.util.uuid import normalize_uuid

_logger = logging.getLogger(__name__)

_MAX_MEMORY_PATH_CHARS = 200
_MAX_MEMORY_DESC_INPUT_CHARS = 512
_MAX_MEMORY_DESC_STORE_CHARS = 500
_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_HUMAN_SCAN_LIMIT = 200
_DEFAULT_HANDOFF_VERIFY_TIMEOUT_S = 120.0
_MAX_TRANSFER_TARGET_ITEMS = 2_000


class BotCreateRequest(BaseModel):
    """Body of ``POST /v1/bots``."""

    model_config = ConfigDict(extra="ignore")

    slug: str | None = Field(default=None, max_length=48)
    name: str = Field(min_length=1, max_length=120)
    title: str | None = Field(default=None, max_length=200)
    template_id: str | None = Field(default=None, max_length=64)
    avatar_seed: str | None = Field(default=None, max_length=128)
    instructions: str | None = Field(default=None, max_length=32_000)
    default_agent_id: str | None = None
    default_harness: str | None = None
    default_model: str | None = None
    default_reasoning_effort: str | None = None
    execution_mode: Literal["local", "auto", "cloud"] | None = None
    default_host_id: str | None = None
    default_host_type: Literal["external", "managed"] | None = None
    default_sandbox_provider: str | None = None
    default_workspace: str | None = None
    linked_project_ids: list[str] = Field(default_factory=list, max_length=MAX_LINKED_PROJECT_IDS)
    allowed_peer_bot_ids: list[str] | None = None
    max_hop_depth: int = Field(default=MAX_BOT_HOP_DEPTH, ge=0, le=10)
    budget: BotBudgetConfig | None = None
    use_shared_profile: bool | None = None
    playbook_write_approval: bool | None = None


class BotUpdateRequest(BaseModel):
    """Body of ``PATCH /v1/bots/{bot_id}``."""

    model_config = ConfigDict(extra="ignore")

    slug: str | None = Field(default=None, max_length=48)
    name: str | None = Field(default=None, max_length=120)
    title: str | None = Field(default=None, max_length=200)
    avatar_seed: str | None = Field(default=None, max_length=128)
    instructions: str | None = Field(default=None, max_length=32_000)
    default_agent_id: str | None = None
    default_harness: str | None = None
    default_model: str | None = None
    default_reasoning_effort: str | None = None
    execution_mode: Literal["local", "auto", "cloud"] | None = None
    default_host_id: str | None = None
    default_host_type: Literal["external", "managed"] | None = None
    default_sandbox_provider: str | None = None
    default_workspace: str | None = None
    session_policies: list[ScheduledTaskPolicy] | None = Field(
        default=None, max_length=MAX_SCHEDULED_TASK_POLICIES
    )
    preferred_skills: list[Annotated[str, Field(pattern=r"^[a-zA-Z0-9_.:/-]{1,128}$")]] | None = (
        Field(default=None, max_length=40)
    )
    mcp_registry_services: list[McpRegistryServiceId] | None = Field(
        default=None, max_length=MAX_MCP_REGISTRY_SERVICES
    )
    fallback_agent_id: str | None = None
    fallback_model: str | None = Field(default=None, max_length=256)
    linked_project_ids: list[str] | None = Field(default=None, max_length=MAX_LINKED_PROJECT_IDS)
    allowed_peer_bot_ids: list[str] | None = None
    max_hop_depth: int | None = Field(default=None, ge=0, le=10)
    use_shared_profile: bool | None = None
    playbook_write_approval: bool | None = None
    dream_enabled: bool | None = None
    hindsight_recall_mode: HindsightRecallMode | None = None
    budget: BotBudgetConfig | None = None
    sync_active_session: bool = True


class BotMemoryImportRequest(BaseModel):
    """Body of ``POST /v1/bots/{bot_id}/memory/import``."""

    model_config = ConfigDict(extra="ignore")

    bundle: dict[str, Any]
    replace_existing: bool = False


class BotEnsureSessionRequest(BaseModel):
    """Body of ``POST /v1/bots/{bot_id}/ensure-session``."""

    model_config = ConfigDict(extra="ignore")

    agent_id: str | None = None
    model_override: str | None = None
    reasoning_effort: str | None = None
    host_type: Literal["external", "managed"] | None = None
    sandbox_provider: str | None = None
    host_id: str | None = None
    workspace: str | None = None
    project_id: str | None = None
    title: str | None = Field(default=None, max_length=USER_SESSION_TITLE_MAX_CHARS)
    create_topic_thread: bool = False


class BotRouteRequest(BaseModel):
    """Preview a task-specific runtime without modifying Home Chat."""

    host_id: str = Field(min_length=1)
    task: str = Field(min_length=1, max_length=4000)


class BotSwitchRuntimeRequest(BaseModel):
    """Body of ``POST /v1/bots/{bot_id}/switch-runtime``."""

    model_config = ConfigDict(extra="ignore")

    agent_id: str | None = None
    model_override: str | None = None
    reasoning_effort: str | None = None
    context_mode: Literal["status", "transcript"] = "status"
    host_type: Literal["external", "managed"] | None = None
    sandbox_provider: str | None = None
    host_id: str | None = None
    workspace: str | None = None
    execution_mode: Literal["local", "auto", "cloud"] | None = None
    send_immediately: bool = False
    idempotency_key: str | None = Field(default=None, max_length=128)


class BotHandoffTransferActionRequest(BaseModel):
    """Body of transfer retry / return / confirm actions."""

    model_config = ConfigDict(extra="ignore")

    idempotency_key: str | None = Field(default=None, max_length=128)
    confirm_incomplete: bool = False


class BotMessageRequest(BaseModel):
    """Body of ``POST /v1/bots/{bot_id}/message``.

    Caller provenance fields (source session, sender bot, hop depth) are always
    derived server-side and never read from the request body.
    """

    model_config = ConfigDict(extra="ignore")

    task: str = Field(min_length=1, max_length=16_000)
    constraints: str | list[str] | None = None
    expected_output: str | None = Field(default=None, max_length=4_000)
    project_id: str | None = None
    context_mode: Literal["none", "status", "transcript"] | None = "none"
    isolated_worktree: bool = False
    create_topic_thread: bool = False
    estimated_cost_usd: float | None = Field(default=None, ge=0)
    estimated_tokens: int | None = Field(default=None, ge=0)
    current_model: str | None = Field(default=None, max_length=128)
    candidate_models: list[str] | None = None


class BotHandoffSessionRequest(BaseModel):
    """Body of ``POST /v1/bots/{bot_id}/handoff-session``."""

    model_config = ConfigDict(extra="ignore")

    direction: Literal["session_to_bot", "bot_to_session"]
    source_session_id: str | None = None
    agent_id: str | None = None
    task: str | None = Field(default=None, max_length=16_000)
    title: str | None = Field(default=None, max_length=USER_SESSION_TITLE_MAX_CHARS)
    context_mode: Literal["status", "transcript"] = "status"
    create_topic_thread: bool = False
    project_id: str | None = None
    model_override: str | None = None
    reasoning_effort: str | None = None
    host_type: Literal["external", "managed"] | None = None
    sandbox_provider: str | None = None
    host_id: str | None = None
    workspace: str | None = None
    send_immediately: bool = False
    estimated_cost_usd: float | None = Field(default=None, ge=0)
    estimated_tokens: int | None = Field(default=None, ge=0)
    current_model: str | None = Field(default=None, max_length=128)
    candidate_models: list[str] | None = None
    idempotency_key: str | None = Field(default=None, max_length=128)


class BotMemoryWriteRequest(BaseModel):
    """Body of ``PUT /v1/bots/{bot_id}/memory``."""

    model_config = ConfigDict(extra="ignore")

    path: str = Field(min_length=1, max_length=_MAX_MEMORY_PATH_CHARS)
    content: str = Field(max_length=MAX_MEMORY_CONTENT_BYTES)
    description: str | None = Field(default="", max_length=_MAX_MEMORY_DESC_INPUT_CHARS)
    kind: Literal["topic", "fact", "playbook", "working"] | None = None
    status: Literal["active", "staged", "archived"] | None = None
    pinned: bool | None = None


class BotCuratedMemoryWriteRequest(BaseModel):
    """Body of ``PUT /v1/bots/shared-profile`` and ``PUT /v1/bots/{bot_id}/core``."""

    model_config = ConfigDict(extra="ignore")

    entries: list[str] | None = None
    content: str | None = Field(default=None, max_length=MAX_MEMORY_CONTENT_BYTES)


class BotSnapshotRefreshRequest(BaseModel):
    """Optional body of ``POST /v1/bots/{bot_id}/snapshot/refresh``."""

    model_config = ConfigDict(extra="ignore")

    session_id: str | None = None


class BotMemoryPatchRequest(BaseModel):
    """Body of ``POST /v1/bots/{bot_id}/memory/patch``."""

    model_config = ConfigDict(extra="ignore")

    target: Literal["core", "user_profile", "topic", "playbook"]
    action: Literal["add", "replace", "remove"]
    content: str | None = Field(default=None, max_length=MAX_MEMORY_CONTENT_BYTES)
    old_text: str | None = Field(default=None, max_length=4_000)
    path: str | None = Field(default=None, max_length=_MAX_MEMORY_PATH_CHARS)
    description: str | None = Field(default=None, max_length=_MAX_MEMORY_DESC_INPUT_CHARS)


class BotRecallRequest(BaseModel):
    """Body of ``POST /v1/bots/{bot_id}/recall``."""

    model_config = ConfigDict(extra="ignore")

    query: str = Field(min_length=1, max_length=400)
    include_projects: bool = False
    limit: int = Field(default=8, ge=1, le=20)


class BotSessionNoMemoryRequest(BaseModel):
    """Body of ``PUT /v1/bots/{bot_id}/sessions/{session_id}/no-memory``."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool


class BotPlaybookReviewRequest(BaseModel):
    """Body of ``POST /v1/bots/{bot_id}/playbooks/review``."""

    model_config = ConfigDict(extra="ignore")

    path: str = Field(min_length=1, max_length=_MAX_MEMORY_PATH_CHARS)
    decision: Literal["approve", "reject", "dismiss", "restore", "edit", "rollback", "share"]
    content: str | None = Field(default=None, max_length=MAX_MEMORY_CONTENT_BYTES)
    description: str | None = Field(default=None, max_length=_MAX_MEMORY_DESC_INPUT_CHARS)
    version: int | None = Field(default=None, ge=1)
    shared_with_bot_ids: list[str] | None = Field(default=None, max_length=50)


class BotPlaybookGenerateRequest(BaseModel):
    """Body of ``POST /v1/bots/{bot_id}/playbooks/generate``."""

    model_config = ConfigDict(extra="ignore")

    session_ids: list[str] | None = Field(default=None, max_length=100)
    min_runs: int = Field(default=2, ge=2, le=10)


class BotPlaybookShareRequest(BaseModel):
    """Body of ``POST /v1/bots/{bot_id}/playbooks/share``."""

    model_config = ConfigDict(extra="ignore")

    path: str = Field(min_length=1, max_length=_MAX_MEMORY_PATH_CHARS)
    shared_with_bot_ids: list[str] = Field(default_factory=list, max_length=50)


class BotPlaybookOutcomeRequest(BaseModel):
    """Body of ``POST /v1/bots/{bot_id}/playbooks/outcomes``."""

    model_config = ConfigDict(extra="ignore")

    path: str = Field(min_length=1, max_length=_MAX_MEMORY_PATH_CHARS)
    success: bool
    tools_used: list[str] = Field(default_factory=list, max_length=20)
    session_id: str | None = Field(default=None, max_length=200)
    note: str = Field(default="", max_length=1000)


class BotMemoryPinRequest(BaseModel):
    """Body of ``POST /v1/bots/{bot_id}/memory/pin``."""

    model_config = ConfigDict(extra="ignore")

    path: str = Field(min_length=1, max_length=_MAX_MEMORY_PATH_CHARS)
    pinned: bool


class BotMemoryUndoRequest(BaseModel):
    """Body of ``POST /v1/bots/{bot_id}/memory/undo``."""

    model_config = ConfigDict(extra="ignore")

    path: str = Field(min_length=1, max_length=_MAX_MEMORY_PATH_CHARS)


def _serialize_curated_memory(
    curated: BotCuratedMemory,
    *,
    char_limit: int,
    bot_id: str | None = None,
) -> dict[str, Any]:
    used = curated_char_count(curated.entries)
    payload: dict[str, Any] = {
        "entries": list(curated.entries),
        "char_count": used,
        "char_limit": char_limit,
        "usage_percent": curated_usage_percent(used, char_limit),
        "updated_at": curated.updated_at,
    }
    if bot_id is not None:
        payload["bot_id"] = bot_id
    return payload


def _derive_slug(name: str) -> str:
    slug = _SLUG_NON_ALNUM_RE.sub("-", name.strip().lower()).strip("-")[:48].strip("-")
    return slug or "bot"


def _normalize_constraints(value: str | list[str] | None) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    items = [item.strip() for item in value if isinstance(item, str) and item.strip()]
    return "\n".join(items)


def _normalize_optional_override(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned or cleaned.lower() in EFFORT_CLEAR_VALUES:
        return None
    return cleaned


def _compute_bot_status(
    conv: Conversation | None,
) -> Literal["idle", "thinking", "working", "waiting", "blocked", "done"]:
    if conv is None or conv.archived:
        return "idle"
    labels = conv.labels or {}
    if bool(conv.blocked_on) or bool(labels.get(STUCK_LABEL_KEY)) or conv.live_status == "failed":
        return "blocked"
    if (conv.pending_elicitation_count or 0) > 0 or conv.live_status == "waiting":
        return "waiting"
    if conv.live_status == "running" or bool(conv.background_work_running):
        return "working"
    if conv.live_status == "thinking":
        return "thinking"
    if conv.live_status in ("completed", "done", "succeeded"):
        return "done"
    return "idle"


def _project_session_counts(sessions: list[Conversation]) -> tuple[int, int, int]:
    needs_attention = 0
    working = 0
    archived = 0
    for conv in sessions:
        if conv.archived:
            archived += 1
            continue
        status = _compute_bot_status(conv)
        if status in ("blocked", "waiting"):
            needs_attention += 1
        elif status in ("working", "thinking"):
            working += 1
    return needs_attention, working, archived


def _scan_handoff_source_items(
    conversation_store: ConversationStore,
    source_id: str,
) -> tuple[list[ConversationItem], bool]:
    """Read committed source items newest-first up to ``MAX_HANDOFF_SCANNED_ITEMS``."""
    collected_desc: list[ConversationItem] = []
    after: str | None = None
    scanned_truncated = False
    while len(collected_desc) < MAX_HANDOFF_SCANNED_ITEMS:
        remaining = MAX_HANDOFF_SCANNED_ITEMS - len(collected_desc)
        page_limit = min(HANDOFF_PAGE_SIZE, remaining)
        try:
            page = conversation_store.list_items(
                source_id,
                limit=page_limit,
                after=after,
                order="desc",
            )
        except StaleCursorError:
            scanned_truncated = True
            break
        if not page.data:
            break
        collected_desc.extend(page.data)
        if not page.has_more:
            break
        if len(collected_desc) >= MAX_HANDOFF_SCANNED_ITEMS:
            scanned_truncated = True
            break
        after = page.last_id
        if after is None:
            break
    return list(reversed(collected_desc)), scanned_truncated


def _latest_human_message_at(
    conversation_store: ConversationStore,
    session_id: str | None,
) -> int | None:
    """Return the timestamp of the newest human user turn in *session_id*."""
    if not session_id:
        return None
    page = conversation_store.list_items(session_id, limit=_HUMAN_SCAN_LIMIT, order="desc")
    for item in page.data:
        if item.type != "message":
            continue
        data = item.data
        if not isinstance(data, MessageData):
            continue
        if data.role != "user" or data.is_meta:
            continue
        if data.origin == "runtime":
            continue
        if data.user_authored:
            return item.created_at
        text = extract_item_text(data.content).lstrip()
        if text.startswith("<omnigent_bot_envelope"):
            continue
        return item.created_at
    return None


def _build_session_create_input(
    *,
    agent_id: str,
    title: str | None,
    host_type: Literal["external", "managed"],
    model_override: str | None = None,
    reasoning_effort: str | None = None,
    sandbox_provider: str | None = None,
    host_id: str | None = None,
    workspace: str | None = None,
    project_id: str | None = None,
    initial_input: SessionStartupInput | None = None,
    isolated_worktree: bool = False,
    mcp_registry_services: list[str] | None = None,
) -> SessionCreateInput:
    """Build a validated session-create request respecting external/managed host rules."""
    create_kwargs: dict[str, Any] = {
        "agent_id": agent_id,
        "title": title,
        "parent_session_id": None,
        "mcp_registry_services": mcp_registry_services or [],
        "host_type": host_type,
        "model_override": model_override,
        "reasoning_effort": reasoning_effort,
    }
    if isolated_worktree:
        if not host_id or not workspace or host_type != "external":
            raise OmnigentError(
                "An isolated task needs a connected Git workspace.", code=ErrorCode.INVALID_INPUT
            )
        create_kwargs["git"] = SessionGitOptions(branch_name=f"bot-task-{uuid.uuid4().hex[:12]}")
    if host_id:
        create_kwargs["host_id"] = host_id
    if workspace:
        create_kwargs["workspace"] = workspace
    if host_type == "managed":
        if sandbox_provider:
            create_kwargs["sandbox_provider"] = sandbox_provider
        if initial_input is not None:
            create_kwargs["initial_input"] = initial_input
    try:
        if project_id is not None:
            return ProjectSessionCreateRequest(project_id=project_id, **create_kwargs)
        return SessionCreateRequest(**create_kwargs)
    except (ValidationError, ValueError) as exc:
        raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc


def _append_thread_id(existing: list[str], session_id: str) -> list[str]:
    ordered = [sid for sid in existing if sid != session_id]
    ordered.insert(0, session_id)
    return ordered[:MAX_THREAD_SESSION_IDS]


def _format_memory_summary(entries: list[BotMemoryEntry]) -> str:
    if not entries:
        return ""
    lines = ["## Bot Memory Index"]
    for entry in entries[:20]:
        desc = entry.description.strip()
        lines.append(f"- {entry.path}: {desc}" if desc else f"- {entry.path}")
    return "\n".join(lines)


def _exchange_record(
    *,
    kind: Literal[
        "bot_to_bot",
        "bot_to_project",
        "bot_to_session",
        "session_to_bot",
        "runtime_switch",
    ],
    initiator_kind: Literal["person", "bot", "routine"],
    status: Literal[
        "delivered",
        "queued",
        "completed",
        "failed",
        "refused",
        "runner_unavailable",
    ],
    now_ts: int,
    exchange_id: str | None = None,
    correlation_id: str | None = None,
    source_bot: BotRecord | None = None,
    source_bot_id: str | None = None,
    source_bot_name: str | None = None,
    source_session_id: str | None = None,
    target_bot: BotRecord | None = None,
    target_session_id: str | None = None,
    project_id: str | None = None,
    project_name: str | None = None,
    hop_depth: int = 0,
    task: str = "",
    constraints: str = "",
    expected_output: str = "",
    context_mode: str | None = None,
    refusal_reason: str | None = None,
    response_summary: str | None = None,
) -> BotExchangeRecord:
    ex_id = exchange_id or f"bex_{uuid.uuid4().hex}"
    return BotExchangeRecord(
        id=ex_id,
        correlation_id=correlation_id or ex_id,
        kind=kind,
        initiator_kind=initiator_kind,
        source_bot_id=source_bot.id if source_bot is not None else source_bot_id,
        source_bot_name=source_bot.name if source_bot is not None else source_bot_name,
        source_session_id=source_session_id,
        target_bot_id=target_bot.id if target_bot is not None else None,
        target_bot_name=target_bot.name if target_bot is not None else None,
        target_session_id=target_session_id,
        project_id=project_id,
        project_name=project_name,
        hop_depth=hop_depth,
        task=task,
        constraints=constraints,
        expected_output=expected_output,
        context_mode=context_mode,
        status=status,
        refusal_reason=refusal_reason,
        response_summary=response_summary,
        created_at=now_ts,
        updated_at=now_ts,
    )


def create_bots_router(
    bot_store: BotStore,
    *,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    agent_cache: AgentCache | None = None,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    project_store: ProjectStore | None = None,
    scheduled_task_store: ScheduledTaskStore | None = None,
    host_store: Any | None = None,
    host_registry: Any | None = None,
) -> APIRouter:
    """Build the ``/bots`` router; mount with ``prefix="/v1"``."""
    router = APIRouter()

    def _resolve_online_external_host_id(
        request: Request,
        user_id: str | None,
        preferred_host_id: str | None = None,
    ) -> str | None:
        """Return an online non-sandbox host ID for external bot launches, or None if offline."""
        if host_store is None:
            return None

        owner = user_id or RESERVED_USER_LOCAL
        try:
            hosts = host_store.list_hosts(owner)
        except Exception:  # noqa: BLE001
            return None
        now = now_epoch()
        ttl_s = resolve_host_liveness_window_s(
            getattr(request.app.state, "host_liveness_ttl_s", None)
        )
        online_ids: list[str] = []
        for host in hosts:
            if getattr(host, "sandbox_provider", None) is not None:
                continue
            connected = host_registry is not None and host_registry.get(host.host_id) is not None
            if connected or host_is_live(host, now=now, ttl_s=ttl_s):
                online_ids.append(str(host.host_id))
        if preferred_host_id is not None:
            return preferred_host_id if preferred_host_id in online_ids else None
        return online_ids[0] if online_ids else None

    def _resolve_caller(request: Request) -> tuple[str | None, Conversation | None]:
        user_id = require_user(request, auth_provider)
        raw_source_id = (request.headers.get(ORCHESTRATION_SOURCE_HEADER) or "").strip()
        if not raw_source_id:
            return user_id, None
        if user_id not in (None, RESERVED_USER_LOCAL):
            if permission_store is None:
                raise OmnigentError(
                    "Bot tool calls need session permissions on this server",
                    code=ErrorCode.FORBIDDEN,
                )
            source = require_private_bound_source(
                request, user_id, conversation_store, permission_store, owner_private=True
            )
            if is_memory_isolated_session(source.labels):
                raise OmnigentError(
                    "Private bot tools and memory are unavailable in isolated sessions",
                    code=ErrorCode.FORBIDDEN,
                )
            return user_id, source
        source = conversation_store.get_conversation(raw_source_id)
        if source is not None and is_memory_isolated_session(source.labels):
            raise OmnigentError(
                "Private bot tools and memory are unavailable in isolated sessions",
                code=ErrorCode.FORBIDDEN,
            )
        return user_id, source

    def _require_bot(user_id: str | None, bot_id: str) -> BotRecord:
        bot = bot_store.get_bot(user_id, bot_id)
        if bot is None:
            raise OmnigentError(f"Bot {bot_id!r} not found", code=ErrorCode.NOT_FOUND)
        return bot

    def _resolve_agent_harness(agent_id: str | None) -> str | None:
        if not agent_id or agent_cache is None:
            return None
        try:
            agent = agent_store.get(agent_id)
            if agent is None:
                return None
            spec = agent_cache.load_spec(
                agent.id, agent.bundle_location, expand_env=agent.operator_authored
            )
            executor = spec.executor
            harness = executor.config.get("harness") or executor.type
            return canonicalize_harness(harness) or harness
        except (
            KeyError,
            AttributeError,
            ValueError,
            ImportError,
            OSError,
            RuntimeError,
            StatementError,
            OmnigentError,
        ):
            return None

    def _resolve_conv_harness(conv: Conversation | None, bot: BotRecord) -> str | None:
        if conv is not None:
            resolved = resolve_continuation_harness(
                conv, agent_store=agent_store, agent_cache=agent_cache
            )
            if resolved:
                return resolved
        return _resolve_agent_harness(bot.default_agent_id) or bot.default_harness

    def _validate_linked_projects(user_id: str | None, project_ids: list[str]) -> list[str]:
        if not project_ids:
            return []
        if project_store is None:
            raise OmnigentError(
                "Projects are not available on this server",
                code=ErrorCode.INVALID_INPUT,
            )
        deduped: list[str] = []
        seen: set[str] = set()
        for pid in project_ids:
            cleaned = pid.strip()
            if not cleaned or cleaned in seen:
                continue
            project = project_store.get(cleaned, user_id=user_id)
            if project is None:
                raise OmnigentError(f"Project {cleaned!r} not found", code=ErrorCode.NOT_FOUND)
            seen.add(cleaned)
            deduped.append(cleaned)
        return deduped

    async def _validate_target_agent(user_id: str | None, agent_id: str) -> str:
        reject_proactive_agent_id(agent_id)
        agent = await validate_session_agent(
            user_id=user_id,
            agent_id=agent_id,
            agent_store=agent_store,
            permission_store=permission_store,
            conversation_store=conversation_store,
        )
        return agent.id

    def _resolve_fallback_agent_id() -> str:
        page = agent_store.list(limit=20)
        for agent in page.data:
            if normalize_uuid(agent.id) not in PROACTIVE_AGENT_IDS:
                return agent.id
        raise OmnigentError(
            "No available agent found to start a bot session",
            code=ErrorCode.INVALID_INPUT,
        )

    def _list_owned_conversations(
        user_id: str | None,
        *,
        limit: int = 100,
        project: str | None = None,
        include_archived: bool = False,
    ) -> list[Conversation]:
        owned_by = user_id if permission_store is not None else None
        page = conversation_store.list_conversations(
            limit=limit,
            project=project,
            owned_by=owned_by,
            include_archived=include_archived,
        )
        return list(page.data)

    def _collect_bot_sessions(
        user_id: str | None,
        bot: BotRecord,
        *,
        owned_convs: list[Conversation] | None = None,
    ) -> tuple[Conversation | None, list[Conversation]]:
        by_id: dict[str, Conversation] = {}
        convs = (
            owned_convs
            if owned_convs is not None
            else _list_owned_conversations(user_id, limit=200)
        )
        for conv in convs:
            if (
                conv.id == bot.home_session_id
                or conv.id in bot.thread_session_ids
                or (conv.labels or {}).get(BOT_ID_LABEL_KEY) == bot.id
            ):
                by_id[conv.id] = conv
        home_conv: Conversation | None = None
        if bot.home_session_id:
            home_conv = by_id.get(bot.home_session_id)
            if home_conv is None:
                fetched = conversation_store.get_conversation(bot.home_session_id)
                if fetched is not None:
                    home_conv = fetched
                    if not fetched.archived:
                        by_id[fetched.id] = fetched
        for sid in bot.thread_session_ids:
            if sid not in by_id:
                fetched = conversation_store.get_conversation(sid)
                if fetched is not None and not fetched.archived:
                    by_id[fetched.id] = fetched
        active_sessions = [c for c in by_id.values() if not c.archived]
        active_sessions.sort(key=lambda c: (-c.updated_at, c.id))
        return home_conv, active_sessions

    def _serialize_session_summary(conv: Conversation, bot: BotRecord) -> dict[str, Any]:
        harness = _resolve_conv_harness(conv, bot)
        labels = conv.labels or {}
        return {
            "id": conv.id,
            "title": conv.title,
            "archived": conv.archived,
            "live_status": conv.live_status,
            "status": _compute_bot_status(conv),
            "agent_id": conv.agent_id,
            "harness": harness,
            "model_override": conv.model_override,
            "reported_model": conv.reported_model,
            "reasoning_effort": conv.reasoning_effort,
            "host_id": conv.host_id,
            "runner_id": conv.runner_id,
            "workspace": conv.workspace,
            "project_id": conv.project_id,
            "thread_kind": labels.get(BOT_THREAD_KIND_LABEL_KEY),
            "no_memory": labels.get(BOT_NO_MEMORY_LABEL_KEY) == "1",
            "updated_at": conv.updated_at,
            "created_at": conv.created_at,
        }

    def _matches_default_agent(bot: BotRecord, conv: Conversation) -> bool:
        return bot.default_agent_id is None or bot.default_agent_id == conv.agent_id

    def _serialize_bot_summary(
        bot: BotRecord,
        home_conv: Conversation | None,
        active_sessions: list[Conversation],
    ) -> dict[str, Any]:
        data = bot.model_dump()
        status = _compute_bot_status(home_conv)
        resolved_harness = _resolve_conv_harness(home_conv, bot)
        resolved_model = bot.default_model
        resolved_effort = bot.default_reasoning_effort
        if home_conv is not None:
            if _matches_default_agent(bot, home_conv):
                resolved_model = (
                    home_conv.model_override or home_conv.reported_model or resolved_model
                )
                resolved_effort = home_conv.reasoning_effort or resolved_effort
            else:
                # Older clients may have copied the next agent's override onto this session.
                resolved_model = home_conv.reported_model or home_conv.model_override
                resolved_effort = home_conv.reasoning_effort
        data.update(
            {
                "status": status,
                "resolved_harness": resolved_harness,
                "resolved_model": resolved_model,
                "resolved_reasoning_effort": resolved_effort,
                "active_thread_count": len(active_sessions),
                "last_activity_at": home_conv.updated_at
                if home_conv is not None
                else bot.updated_at,
                "home_session_title": home_conv.title if home_conv is not None else None,
            }
        )
        return data

    def _build_project_digest_payload(
        user_id: str | None,
        bot: BotRecord,
        project_id: str,
        *,
        memory_entries: list[BotMemoryEntry],
    ) -> dict[str, Any]:
        if project_store is None:
            raise OmnigentError(
                "Projects are not available on this server",
                code=ErrorCode.NOT_FOUND,
            )
        project = project_store.get(project_id, user_id=user_id)
        if project is None:
            raise OmnigentError(f"Project {project_id!r} not found", code=ErrorCode.NOT_FOUND)
        sessions = _list_owned_conversations(
            user_id, limit=50, project=project.id, include_archived=True
        )
        digest = build_project_context_digest(project, sessions, memory_entries=memory_entries)
        needs_attention_count, working_count, archived_count = _project_session_counts(sessions)
        return {
            "bot_id": bot.id,
            "project_id": project.id,
            "project_name": project.name,
            "digest": digest,
            "session_count": len(sessions),
            "needs_attention_count": needs_attention_count,
            "working_count": working_count,
            "archived_count": archived_count,
        }

    def _build_handoff_context(
        source_conv: Conversation,
        *,
        mode: Literal["status", "transcript"],
    ) -> tuple[str, bool, int]:
        source_harness = resolve_continuation_harness(
            source_conv, agent_store=agent_store, agent_cache=agent_cache
        )
        items, scanned_truncated = _scan_handoff_source_items(conversation_store, source_conv.id)
        result = build_handoff_prompt(
            source_conv,
            items,
            mode=mode,
            source_harness=source_harness,
            scanned_truncated=scanned_truncated,
        )
        return result.prompt, result.truncated, result.source_item_count

    async def _default_bot_workspace(
        user_id: str | None, bot: BotRecord, host_id: str, project_id: str | None
    ) -> str:
        project_id = project_id or next(iter(bot.linked_project_ids), None)
        if project_id and project_store is not None:
            project = await asyncio.to_thread(project_store.get, project_id, user_id=user_id)
            config = project.config if project else {}
            if config.get("host_type") != "managed" and config.get("host_id") in (None, host_id):
                path = config.get("workspace")
                if isinstance(path, str) and path:
                    return path

        # Only the selected host knows which directory its daemon calls home.
        if host_registry is None:
            raise OmnigentError(
                "Reconnect the bot's host and try again.", code=ErrorCode.INVALID_INPUT
            )
        conn = host_registry.get(host_id)
        if conn is None:
            raise OmnigentError(
                "Reconnect the bot's host and try again.", code=ErrorCode.INVALID_INPUT
            )
        try:
            stat = await _ask_host_stat(host_registry=host_registry, host_conn=conn, path="~")
        except WorkspaceValidationError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        home = stat.get("canonical_path")
        if not stat.get("exists") or stat.get("type") != "directory" or not isinstance(home, str):
            raise OmnigentError(
                "Could not resolve the host's home directory. Set a bot workspace.",
                code=ErrorCode.INVALID_INPUT,
            )
        return home

    async def _create_bot_session(
        request: Request,
        user_id: str | None,
        bot: BotRecord,
        *,
        isolated_worktree: bool = False,
        thread_kind: Literal["home", "topic", "worker"],
        agent_id: str | None = None,
        model_override: str | None = None,
        reasoning_effort: str | None = None,
        host_type: Literal["external", "managed"] | None = None,
        sandbox_provider: str | None = None,
        host_id: str | None = None,
        workspace: str | None = None,
        project_id: str | None = None,
        title: str | None = None,
        initial_input: SessionStartupInput | None = None,
        handoff_source_id: str | None = None,
        handoff_mode: str | None = None,
        handoff_source_harness: str | None = None,
        handoff_transfer_id: str | None = None,
        handoff_status: str | None = None,
        additional_labels: dict[str, str] | None = None,
        fallback_agent_id: str | None = None,
        extra_labels: dict[str, str] | None = None,
    ) -> tuple[Any, str]:
        session_create = getattr(request.app.state, "session_create", None)
        if session_create is None:
            raise OmnigentError(
                "Session creation is unavailable on this server",
                code=ErrorCode.INTERNAL_ERROR,
            )
        if agent_id:
            resolved_agent_id = await _validate_target_agent(user_id, agent_id)
        elif bot.default_agent_id:
            resolved_agent_id = await _validate_target_agent(user_id, bot.default_agent_id)
        else:
            try:
                resolved_agent_id = await asyncio.to_thread(_resolve_fallback_agent_id)
            except OmnigentError:
                if not fallback_agent_id:
                    raise
                resolved_agent_id = await _validate_target_agent(user_id, fallback_agent_id)

        effective_host_type: Literal["external", "managed"] = (
            host_type or bot.default_host_type or "external"
        )
        effective_host_id = host_id or bot.default_host_id
        effective_workspace = workspace or bot.default_workspace
        if effective_host_type == "external":
            effective_host_id = await asyncio.to_thread(
                _resolve_online_external_host_id, request, user_id, effective_host_id
            )
            if effective_host_id is None:
                effective_workspace = None
            else:
                effective_workspace = _require_absolute_host_workspace(
                    effective_workspace
                    or await _default_bot_workspace(user_id, bot, effective_host_id, project_id)
                )
        create_body = _build_session_create_input(
            isolated_worktree=isolated_worktree,
            mcp_registry_services=bot.mcp_registry_services,
            agent_id=resolved_agent_id,
            title=title or bot.name,
            host_type=effective_host_type,
            model_override=model_override,
            reasoning_effort=reasoning_effort,
            sandbox_provider=sandbox_provider or bot.default_sandbox_provider,
            host_id=effective_host_id,
            workspace=effective_workspace,
            project_id=project_id,
            initial_input=initial_input,
        )
        session_labels: dict[str, str] = {
            BOT_ID_LABEL_KEY: bot.id,
            BOT_SLUG_LABEL_KEY: bot.slug,
            BOT_THREAD_KIND_LABEL_KEY: thread_kind,
        }
        if handoff_source_id:
            session_labels[HANDOFF_SOURCE_LABEL_KEY] = handoff_source_id
        if handoff_mode:
            session_labels[HANDOFF_MODE_LABEL_KEY] = handoff_mode
        if handoff_source_harness:
            session_labels[HANDOFF_SOURCE_HARNESS_LABEL_KEY] = handoff_source_harness
        if handoff_transfer_id:
            session_labels[HANDOFF_TRANSFER_LABEL_KEY] = handoff_transfer_id
        if handoff_status:
            session_labels[HANDOFF_STATUS_LABEL_KEY] = handoff_status
        if additional_labels:
            session_labels.update(additional_labels)
        if extra_labels:
            session_labels.update(extra_labels)

        session_resp = await session_create(
            request,
            user_id,
            create_body,
            extra_labels=session_labels,
            bot_policies=tuple(bot.session_policies),
            allow_agent_caller=True,
        )
        return session_resp, resolved_agent_id

    async def _ensure_target_session(
        request: Request,
        user_id: str | None,
        bot: BotRecord,
        *,
        isolated_worktree: bool = False,
        create_topic_thread: bool = False,
        title: str | None = None,
        fallback_agent_id: str | None = None,
    ) -> tuple[BotRecord, str, bool]:
        if not create_topic_thread and bot.home_session_id:
            existing = await asyncio.to_thread(
                conversation_store.get_conversation, bot.home_session_id
            )
            if existing is not None and not existing.archived:
                needs_host_rebind = (
                    existing.host_id is None
                    and existing.runner_id is None
                    and await asyncio.to_thread(
                        _resolve_online_external_host_id,
                        request,
                        user_id,
                        bot.default_host_id,
                    )
                    is not None
                )
                if not needs_host_rebind:
                    return bot, existing.id, False
        thread_kind: Literal["home", "topic"] = "topic" if create_topic_thread else "home"
        session_resp, resolved_agent_id = await _create_bot_session(
            request,
            user_id,
            bot,
            isolated_worktree=isolated_worktree,
            thread_kind=thread_kind,
            model_override=bot.default_model,
            reasoning_effort=bot.default_reasoning_effort,
            title=title or (f"{bot.name} thread" if create_topic_thread else bot.name),
            fallback_agent_id=fallback_agent_id,
        )
        updates: dict[str, Any] = {}
        if create_topic_thread:
            updates["thread_session_ids"] = _append_thread_id(
                bot.thread_session_ids, session_resp.id
            )
        else:
            updates["home_session_id"] = session_resp.id
            if not bot.default_agent_id:
                updates["default_agent_id"] = resolved_agent_id
        updated_bot = await asyncio.to_thread(bot_store.update_bot, user_id, bot.id, **updates)
        return updated_bot, session_resp.id, True

    async def _dispatch_bot_envelope(
        request: Request,
        user_id: str | None,
        target_session_id: str,
        envelope: str,
        *,
        exchange_id: str,
        budget_estimates: dict[str, Any] | None = None,
    ) -> tuple[bool, str | None]:
        dispatch = getattr(request.app.state, "session_event_dispatch", None)
        if dispatch is None:
            return False, "No session event dispatcher is available on this server."
        ctx = StartupInputContext(
            app=request.app,
            headers=Headers({}),
            user_id=user_id,
            input_id=f"bot_ex_{exchange_id}",
            # Bot-to-bot traffic must never look like a human turn for hop-depth resets.
            user_authored=False,
        )
        event_data: dict[str, Any] = {
            "role": "user",
            "content": [{"type": "input_text", "text": envelope}],
        }
        if budget_estimates:
            event_data.update(budget_estimates)
        event_body = SessionEventInput(type="message", data=event_data)
        try:
            result = await dispatch(ctx, target_session_id, event_body)
            if isinstance(result, dict) and (result.get("rejected") or result.get("denied")):
                return False, str(result.get("reason") or "The runner declined the task.")
        except OmnigentError as exc:
            if exc.code == ErrorCode.RUNNER_UNAVAILABLE:
                return False, str(exc)
            raise
        return True, None

    def _capture_transfer_context(
        source_conv: Conversation,
        *,
        mode: Literal["status", "transcript"],
        task_text: str | None = None,
    ) -> tuple[str, StructuredTransfer, str, str | None]:
        source_harness = resolve_continuation_harness(
            source_conv, agent_store=agent_store, agent_cache=agent_cache
        )
        items, scanned_truncated = _scan_handoff_source_items(conversation_store, source_conv.id)
        base_result = build_handoff_prompt(
            source_conv,
            items,
            mode=mode,
            source_harness=source_harness,
            scanned_truncated=scanned_truncated,
        )
        no_memory = (source_conv.labels or {}).get(BOT_NO_MEMORY_LABEL_KEY) == "1"
        structured = extract_structured_transfer(source_conv, items, no_memory=no_memory)
        if task_text:
            structured = dataclass_replace(
                structured,
                required_facts=[*structured.required_facts, task_text],
            )
        prompt = render_verified_transfer_prompt(base_result.prompt, structured, mode=mode)
        if task_text:
            task_block = f"## Requested handoff task\n{task_text}\n\n"
            marker = "## Receiver verification (tool-free)"
            if marker in prompt:
                prompt = prompt.replace(marker, task_block + marker, 1)
        revision = compute_source_revision(source_conv, items)
        return revision, structured, prompt, source_harness

    def _transfer_input_stable_id(transfer_id: str, attempt: int, suffix: str = "") -> str:
        return uuid.uuid5(
            uuid.NAMESPACE_URL, f"omnigent-handoff:{transfer_id}:{attempt}:{suffix}"
        ).hex

    def _target_items_sync(target_session_id: str) -> list[ConversationItem]:
        page = conversation_store.list_items(
            target_session_id, limit=_MAX_TRANSFER_TARGET_ITEMS, order="asc"
        )
        return list(page.data)

    def _find_transfer_by_idempotency(
        user_id: str | None, bot_id: str, idempotency_key: str | None
    ) -> BotHandoffTransferRecord | None:
        if not idempotency_key:
            return None
        for existing in bot_store.list_handoff_transfers(user_id, bot_id=bot_id, limit=20):
            if existing.idempotency_key == idempotency_key and existing.status != "returned":
                return existing
        return None

    def _transfer_exchange(
        transfer: BotHandoffTransferRecord,
        *,
        target_bot: BotRecord | None,
        status: Literal[
            "delivered", "queued", "completed", "failed", "refused", "runner_unavailable"
        ],
        now_ts: int,
        response_summary: str | None = None,
        refusal_reason: str | None = None,
    ) -> BotExchangeRecord:
        if transfer.kind == "session_handoff":
            raise ValueError("Session handoff transfers do not record bot exchanges")
        structured = transfer.structured_transfer or {}
        return _exchange_record(
            exchange_id=transfer.exchange_id or f"bex_{uuid.uuid4().hex}",
            kind=transfer.kind,
            initiator_kind="person",
            status=status,
            now_ts=now_ts,
            source_session_id=transfer.source_session_id,
            target_bot=target_bot,
            target_session_id=transfer.target_session_id,
            task=str(structured.get("goal") or ""),
            constraints=str(structured.get("constraints") or ""),
            expected_output=str(structured.get("next_step") or ""),
            context_mode=transfer.context_mode,
            refusal_reason=refusal_reason,
            response_summary=response_summary,
        )

    async def _dispatch_transfer_prompt(
        request: Request,
        _user_id: str | None,
        target_session_id: str,
        prompt: str,
        *,
        transfer_id: str,
        attempt: int,
        suffix: str = "",
        tool_free: bool = True,
        budget_estimates: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        stable_id = _transfer_input_stable_id(transfer_id, attempt, suffix)
        existing = await asyncio.to_thread(
            conversation_store.get_item, target_session_id, stable_id
        )
        if existing is not None:
            return {
                "delivery_status": "duplicate",
                "receipt_id": stable_id,
                "item_id": existing.id,
                "baseline_count": 0,
                "error": None,
            }
        baseline_count = len(await asyncio.to_thread(_target_items_sync, target_session_id))
        if tool_free:
            target_conv = await asyncio.to_thread(
                conversation_store.get_conversation, target_session_id
            )
            if target_conv is None:
                return {
                    "delivery_status": "failed",
                    "receipt_id": None,
                    "item_id": None,
                    "baseline_count": baseline_count,
                    "error": "The pending transfer target session is missing.",
                }
            if target_conv.labels.get(HANDOFF_TOOL_FREE_LABEL_KEY) != "1":
                return {
                    "delivery_status": "failed",
                    "receipt_id": None,
                    "item_id": None,
                    "baseline_count": baseline_count,
                    "error": "Tool-free verification policy is not armed on the target session.",
                }
        dispatch = getattr(request.app.state, "session_event_dispatch", None)
        if dispatch is None:
            return {
                "delivery_status": "unavailable",
                "receipt_id": None,
                "item_id": None,
                "baseline_count": baseline_count,
                "error": "No session event dispatcher is available on this server.",
            }
        event_data: dict[str, Any] = {
            "role": "user",
            "content": [{"type": "input_text", "text": prompt}],
            "stable_id": stable_id,
        }
        if budget_estimates:
            event_data.update(budget_estimates)
        event_body = SessionEventInput(type="message", data=event_data)
        try:
            result = await dispatch(request, target_session_id, event_body)
            if isinstance(result, dict) and (
                result.get("rejected")
                or result.get("denied")
                or (
                    result.get("queued") is False
                    and not result.get("item_id")
                    and not result.get("pending_id")
                )
            ):
                return {
                    "delivery_status": "failed",
                    "receipt_id": None,
                    "item_id": result.get("item_id")
                    if isinstance(result.get("item_id"), str)
                    else None,
                    "baseline_count": baseline_count,
                    "error": str(result.get("reason") or "The runner declined the transfer."),
                }
            raw_item_id = result.get("item_id") if isinstance(result, dict) else None
            pending_id = result.get("pending_id") if isinstance(result, dict) else None
            item_id = raw_item_id if isinstance(raw_item_id, str) and raw_item_id else stable_id
            return {
                "delivery_status": "accepted",
                "receipt_id": str(pending_id or item_id),
                "item_id": item_id,
                "baseline_count": baseline_count,
                "error": None,
            }
        except OmnigentError as exc:
            delivery_status = (
                "unavailable" if exc.code == ErrorCode.RUNNER_UNAVAILABLE else "failed"
            )
            return {
                "delivery_status": delivery_status,
                "receipt_id": None,
                "item_id": None,
                "baseline_count": baseline_count,
                "error": str(exc),
            }
        except Exception as exc:
            _logger.warning("Handoff transfer dispatch failed for %s", transfer_id, exc_info=True)
            return {
                "delivery_status": "failed",
                "receipt_id": None,
                "item_id": None,
                "baseline_count": baseline_count,
                "error": str(exc),
            }

    def _apply_transfer_delivery(
        transfer: BotHandoffTransferRecord,
        delivery: dict[str, Any],
        *,
        now_ts: int,
    ) -> BotHandoffTransferRecord:
        delivery_status = delivery["delivery_status"]
        status: Literal[
            "pending",
            "delivered",
            "verified",
            "mismatch",
            "timeout",
            "stale_source",
            "promoted",
            "returned",
            "failed",
        ]
        if delivery_status in ("accepted", "duplicate"):
            status = "delivered"
        else:
            status = "failed"
        return transfer.model_copy(
            update={
                "status": status,
                "delivery_status": delivery_status,
                "delivery_receipt_id": delivery.get("receipt_id"),
                "dispatched_item_id": delivery.get("item_id"),
                "baseline_item_count": delivery.get("baseline_count", 0),
                "dispatched_at": now_ts,
                "verification_status": "pending",
                "receiver_summary": None,
                "missing_facts": [],
                "error": delivery.get("error"),
                "updated_at": now_ts,
            }
        )

    async def _source_revision_matches(transfer: BotHandoffTransferRecord) -> bool:
        if not transfer.source_session_id:
            return True
        source = await asyncio.to_thread(
            conversation_store.get_conversation, transfer.source_session_id
        )
        if source is None or source.archived:
            return False
        items, _ = await asyncio.to_thread(
            _scan_handoff_source_items, conversation_store, source.id
        )
        return compute_source_revision(source, items) == transfer.source_revision

    async def _promote_transfer(
        request: Request,
        user_id: str | None,
        bot: BotRecord,
        transfer: BotHandoffTransferRecord,
        *,
        now_ts: int,
    ) -> tuple[BotRecord, BotHandoffTransferRecord]:
        fresh_bot = await asyncio.to_thread(bot_store.get_bot, user_id, bot.id)
        if fresh_bot is None:
            raise OmnigentError(f"Bot {bot.id!r} not found", code=ErrorCode.NOT_FOUND)
        if transfer.status == "promoted":
            return fresh_bot, transfer
        if (
            transfer.target_action == "home"
            and transfer.source_session_id
            and fresh_bot.home_session_id not in (None, transfer.source_session_id)
        ):
            stale = transfer.model_copy(
                update={
                    "status": "stale_source",
                    "error": "Home Chat changed before this transfer could be promoted.",
                    "updated_at": now_ts,
                }
            )
            await asyncio.to_thread(bot_store.put_handoff_transfer, user_id, stale)
            return fresh_bot, stale
        if not await _source_revision_matches(transfer):
            stale = transfer.model_copy(
                update={
                    "status": "stale_source",
                    "missing_facts": [],
                    "error": "The source session changed after this transfer was captured.",
                    "updated_at": now_ts,
                }
            )
            await asyncio.to_thread(bot_store.put_handoff_transfer, user_id, stale)
            return fresh_bot, stale

        bot_updates = dict(transfer.bot_updates)
        if transfer.target_action == "home" and transfer.target_session_id:
            bot_updates["home_session_id"] = transfer.target_session_id
            if transfer.source_session_id:
                bot_updates["thread_session_ids"] = _append_thread_id(
                    fresh_bot.thread_session_ids, transfer.source_session_id
                )
        elif transfer.target_action == "topic" and transfer.target_session_id:
            bot_updates["thread_session_ids"] = _append_thread_id(
                fresh_bot.thread_session_ids, transfer.target_session_id
            )
        updated_bot = await asyncio.to_thread(
            bot_store.update_bot, user_id, fresh_bot.id, **bot_updates
        )
        if transfer.target_session_id:
            await asyncio.to_thread(
                build_and_freeze_bot_snapshot,
                bot_store=bot_store,
                owner_id=user_id,
                bot=updated_bot,
                session_id=transfer.target_session_id,
                project_store=project_store,
                persist=True,
            )
            await asyncio.to_thread(
                conversation_store.update_conversation_with_changes,
                transfer.target_session_id,
                label_updates={
                    HANDOFF_TRANSFER_LABEL_KEY: transfer.id,
                    HANDOFF_STATUS_LABEL_KEY: "promoted",
                    HANDOFF_TOOL_FREE_LABEL_KEY: "0",
                },
            )
        promoted = transfer.model_copy(
            update={
                "status": "promoted",
                "promoted_at": now_ts,
                "updated_at": now_ts,
                "error": None,
            }
        )
        await asyncio.to_thread(bot_store.put_handoff_transfer, user_id, promoted)
        summary = (
            "Promoted verified transfer"
            if promoted.verification_status == "matched" and not promoted.confirmed_incomplete
            else f"Promoted transfer ({promoted.verification_status})"
        )
        exchange = _transfer_exchange(
            promoted,
            target_bot=updated_bot,
            status="completed",
            now_ts=now_ts,
            response_summary=summary,
            refusal_reason=None,
        )
        await asyncio.to_thread(bot_store.record_exchange, user_id, exchange)
        if promoted.follow_up_prompt and promoted.target_session_id:
            await _dispatch_transfer_prompt(
                request,
                user_id,
                promoted.target_session_id,
                promoted.follow_up_prompt,
                transfer_id=promoted.id,
                attempt=promoted.attempt,
                suffix="followup",
                tool_free=False,
            )
        return updated_bot, promoted

    async def _verify_transfer(
        request: Request,
        user_id: str | None,
        bot: BotRecord,
        transfer: BotHandoffTransferRecord,
        *,
        force_incomplete: bool = False,
    ) -> tuple[BotRecord, BotHandoffTransferRecord, BotExchangeRecord | None]:
        now_ts = int(time.time())
        if transfer.status in ("promoted", "returned"):
            fresh_bot = await asyncio.to_thread(bot_store.get_bot, user_id, bot.id)
            return fresh_bot or bot, transfer, None
        if transfer.status == "failed" or not transfer.target_session_id:
            return bot, transfer, None

        target_items = await asyncio.to_thread(_target_items_sync, transfer.target_session_id)
        updated_ts = now_ts
        if not transfer.dispatched_item_id or not transfer.delivery_receipt_id:
            failed = transfer.model_copy(
                update={
                    "status": "failed",
                    "delivery_status": "failed",
                    "verification_status": "pending",
                    "error": "Missing delivery receipt for this transfer attempt.",
                    "updated_at": updated_ts,
                }
            )
            await asyncio.to_thread(bot_store.put_handoff_transfer, user_id, failed)
            return bot, failed, None
        lookup = find_attempt_receiver_summary(
            target_items, attempt_item_id=transfer.dispatched_item_id
        )
        if lookup.error is not None:
            failed = transfer.model_copy(
                update={
                    "status": "failed",
                    "delivery_status": "failed",
                    "verification_status": "pending",
                    "receiver_summary": None,
                    "missing_facts": list(transfer.required_facts),
                    "error": lookup.error,
                    "updated_at": updated_ts,
                }
            )
            await asyncio.to_thread(bot_store.put_handoff_transfer, user_id, failed)
            return bot, failed, None
        summary = lookup.summary
        if summary is not None:
            missing = compare_receiver_summary(summary, transfer.required_facts)
            if missing and not force_incomplete:
                mismatch = transfer.model_copy(
                    update={
                        "status": "mismatch",
                        "verification_status": "mismatch",
                        "receiver_summary": summary,
                        "missing_facts": missing,
                        "error": "The receiver summary did not match the transferred facts.",
                        "updated_at": updated_ts,
                    }
                )
                await asyncio.to_thread(bot_store.put_handoff_transfer, user_id, mismatch)
                return bot, mismatch, None
            base = transfer.model_copy(
                update={
                    "status": "verified",
                    "verification_status": "mismatch" if missing else "matched",
                    "receiver_summary": summary,
                    "missing_facts": missing,
                    "confirmed_incomplete": transfer.confirmed_incomplete or bool(missing),
                    "verified_at": updated_ts,
                    "updated_at": updated_ts,
                }
            )
        else:
            timeout_s = float(
                getattr(
                    request.app.state,
                    "handoff_verification_timeout_s",
                    _DEFAULT_HANDOFF_VERIFY_TIMEOUT_S,
                )
            )
            started = transfer.dispatched_at or transfer.created_at
            if now_ts - started < timeout_s:
                waiting = transfer.model_copy(
                    update={
                        "status": "delivered",
                        "verification_status": "pending",
                        "receiver_summary": None,
                        "missing_facts": [],
                        "updated_at": updated_ts,
                    }
                )
                await asyncio.to_thread(bot_store.put_handoff_transfer, user_id, waiting)
                return bot, waiting, None
            if not force_incomplete:
                timed_out = transfer.model_copy(
                    update={
                        "status": "timeout",
                        "verification_status": "timeout",
                        "receiver_summary": None,
                        "missing_facts": list(transfer.required_facts),
                        "error": "The receiver did not return a summary before the timeout.",
                        "updated_at": updated_ts,
                    }
                )
                await asyncio.to_thread(bot_store.put_handoff_transfer, user_id, timed_out)
                return bot, timed_out, None
            base = transfer.model_copy(
                update={
                    "status": "verified",
                    "verification_status": "timeout",
                    "receiver_summary": None,
                    "missing_facts": list(transfer.required_facts),
                    "confirmed_incomplete": True,
                    "updated_at": updated_ts,
                }
            )

        updated_bot, promoted = await _promote_transfer(
            request, user_id, bot, base, now_ts=updated_ts
        )
        if promoted.status != "promoted":
            return updated_bot, promoted, None
        exchange = _transfer_exchange(
            promoted,
            target_bot=updated_bot,
            status="completed",
            now_ts=updated_ts,
            response_summary=(
                "Promoted verified transfer"
                if not promoted.confirmed_incomplete
                else "Promoted transfer with incomplete context"
            ),
            refusal_reason=None,
        )
        return updated_bot, promoted, exchange

    async def _transfer_response(
        _request: Request,
        user_id: str | None,
        bot: BotRecord,
        transfer: BotHandoffTransferRecord,
        *,
        session_payload: dict[str, Any] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        home_conv, active_sessions = await asyncio.to_thread(_collect_bot_sessions, user_id, bot)
        target_conv = (
            await asyncio.to_thread(
                conversation_store.get_conversation, transfer.target_session_id
            )
            if transfer.target_session_id
            else None
        )
        payload: dict[str, Any] = {
            "bot": _serialize_bot_summary(bot, home_conv, active_sessions),
            "session": session_payload
            if session_payload is not None
            else (_serialize_session_summary(target_conv, bot) if target_conv else None),
            "session_id": transfer.target_session_id
            or (target_conv.id if target_conv is not None else None),
            "handoff_prompt": transfer.transfer_prompt,
            "transfer": transfer.model_dump(),
            "transfer_id": transfer.id,
            "transfer_status": transfer.status,
            "home_session_id": bot.home_session_id,
        }
        if extra:
            payload.update(extra)
        return payload

    async def _retry_transfer(
        request: Request,
        user_id: str | None,
        bot: BotRecord,
        transfer: BotHandoffTransferRecord,
        *,
        idempotency_key: str | None = None,
    ) -> BotHandoffTransferRecord:
        now_ts = int(time.time())
        if idempotency_key and transfer.last_action_key == idempotency_key:
            return transfer
        if transfer.status in ("promoted", "returned"):
            return transfer
        target_session_id = transfer.target_session_id
        if not target_session_id:
            return transfer
        # A pending accepted delivery already has a live turn; retry only verifies
        # instead of duplicating the receiver input.
        if transfer.status == "delivered":
            _, checked, _ = await _verify_transfer(request, user_id, bot, transfer)
            transfer = checked
            if transfer.status in ("delivered", "promoted", "returned"):
                return transfer
        source_conv: Conversation | None = None
        if transfer.source_session_id:
            source_conv = await asyncio.to_thread(
                conversation_store.get_conversation, transfer.source_session_id
            )
            if source_conv is None:
                return transfer.model_copy(
                    update={
                        "status": "stale_source",
                        "error": "Source session no longer exists.",
                        "updated_at": now_ts,
                    }
                )
            current_items, _ = await asyncio.to_thread(
                _scan_handoff_source_items, conversation_store, source_conv.id
            )
            current_revision = compute_source_revision(source_conv, current_items)
            if transfer.status == "stale_source" or current_revision != transfer.source_revision:
                task_text = (
                    transfer.follow_up_prompt if transfer.kind == "session_to_bot" else None
                )
                revision, structured, prompt, _ = await asyncio.to_thread(
                    _capture_transfer_context,
                    source_conv,
                    mode=transfer.context_mode,
                    task_text=task_text,
                )
                transfer = transfer.model_copy(
                    update={
                        "source_revision": revision,
                        "structured_transfer": structured.as_dict(),
                        "required_facts": list(structured.required_facts),
                        "transfer_prompt": prompt,
                        "updated_at": now_ts,
                    }
                )
        await asyncio.to_thread(
            conversation_store.set_labels,
            target_session_id,
            {HANDOFF_TOOL_FREE_LABEL_KEY: "1"},
        )
        attempt = transfer.attempt + 1
        delivery = await _dispatch_transfer_prompt(
            request,
            user_id,
            target_session_id,
            transfer.transfer_prompt,
            transfer_id=transfer.id,
            attempt=attempt,
        )
        updated = _apply_transfer_delivery(
            transfer.model_copy(update={"attempt": attempt}), delivery, now_ts=now_ts
        ).model_copy(
            update={
                "last_action_key": idempotency_key or transfer.last_action_key,
                "attempt": attempt,
            }
        )
        await asyncio.to_thread(bot_store.put_handoff_transfer, user_id, updated)
        if updated.status == "failed":
            exchange = _transfer_exchange(
                updated.model_copy(update={"attempt": attempt}),
                target_bot=bot,
                status="runner_unavailable"
                if updated.delivery_status == "unavailable"
                else "failed",
                now_ts=now_ts,
                response_summary=None,
                refusal_reason=updated.error,
            )
            await asyncio.to_thread(bot_store.record_exchange, user_id, exchange)
        return updated

    # ── 1. GET /bots ─────────────────────────────────────────────

    @router.get("/bots")
    async def list_bots(request: Request) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bots = await asyncio.to_thread(bot_store.list_bots, user_id)
        owned_convs = await asyncio.to_thread(_list_owned_conversations, user_id, limit=200)
        enriched = []
        for bot in bots:
            home_conv, active_sessions = await asyncio.to_thread(
                _collect_bot_sessions, user_id, bot, owned_convs=owned_convs
            )
            enriched.append(_serialize_bot_summary(bot, home_conv, active_sessions))
        return {"bots": enriched, "primary_bot_id": PRIMARY_BOT_ID}

    # ── 2. GET /bots/templates (MUST stay before /bots/{bot_id}) ─

    @router.get("/bots/templates")
    async def list_bot_templates(request: Request) -> dict[str, Any]:
        await asyncio.to_thread(require_user, request, auth_provider)
        return {"templates": BOT_TEMPLATES}

    # ── 2b. GET / PUT /bots/shared-profile (before /bots/{bot_id}) ─

    @router.get("/bots/shared-profile")
    async def get_shared_profile(request: Request) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        profile = await asyncio.to_thread(bot_store.get_shared_profile, user_id)
        return _serialize_curated_memory(profile, char_limit=SHARED_PROFILE_CHAR_LIMIT)

    @router.put("/bots/shared-profile")
    async def put_shared_profile(
        request: Request,
        body: BotCuratedMemoryWriteRequest,
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        entries = parse_curated_entries(entries=body.entries, content=body.content)
        profile = await asyncio.to_thread(bot_store.put_shared_profile, user_id, entries)
        return _serialize_curated_memory(profile, char_limit=SHARED_PROFILE_CHAR_LIMIT)

    # ── 3. POST /bots ────────────────────────────────────────────

    @router.post("/bots", status_code=201)
    async def create_bot(request: Request, body: BotCreateRequest) -> dict[str, Any]:
        user_id, source_session = await asyncio.to_thread(_resolve_caller, request)
        template = (
            next((t for t in BOT_TEMPLATES if t["id"] == body.template_id), None)
            if body.template_id
            else None
        )
        if body.template_id and template is None:
            raise OmnigentError(
                f"Unknown bot template {body.template_id!r}",
                code=ErrorCode.INVALID_INPUT,
            )
        slug = body.slug.strip() if body.slug and body.slug.strip() else _derive_slug(body.name)
        title = body.title if body.title is not None else (template["title"] if template else "")
        instructions = (
            body.instructions
            if body.instructions is not None
            else (template["instructions"] if template else "")
        )
        avatar_seed = (
            body.avatar_seed
            if body.avatar_seed is not None
            else (template["avatar_seed"] if template else "orbit")
        )
        default_agent_id = (
            await _validate_target_agent(user_id, body.default_agent_id)
            if body.default_agent_id
            else None
        )
        linked_projects = await asyncio.to_thread(
            _validate_linked_projects, user_id, body.linked_project_ids
        )
        created_by_bot_id: str | None = None
        if source_session is not None:
            raw_creator = (source_session.labels or {}).get(BOT_ID_LABEL_KEY)
            if isinstance(raw_creator, str) and BOT_ID_PATTERN.fullmatch(raw_creator):
                created_by_bot_id = raw_creator

        bot = await asyncio.to_thread(
            bot_store.create_bot,
            user_id,
            slug=slug,
            name=body.name,
            title=title,
            avatar_seed=avatar_seed,
            instructions=instructions,
            default_agent_id=default_agent_id,
            default_harness=body.default_harness,
            default_model=body.default_model,
            default_reasoning_effort=body.default_reasoning_effort,
            execution_mode=body.execution_mode or "local",
            default_host_id=body.default_host_id,
            default_host_type=body.default_host_type or "external",
            default_sandbox_provider=body.default_sandbox_provider,
            default_workspace=body.default_workspace,
            linked_project_ids=linked_projects,
            allowed_peer_bot_ids=body.allowed_peer_bot_ids,
            max_hop_depth=body.max_hop_depth,
            use_shared_profile=(
                True if body.use_shared_profile is None else body.use_shared_profile
            ),
            playbook_write_approval=(
                True if body.playbook_write_approval is None else body.playbook_write_approval
            ),
            budget=body.budget,
            created_by_bot_id=created_by_bot_id,
        )
        return _serialize_bot_summary(bot, None, [])

    # ── 4. GET /bots/{bot_id} ────────────────────────────────────

    @router.get("/bots/{bot_id}")
    async def get_bot(request: Request, bot_id: str) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        home_conv, active_sessions = await asyncio.to_thread(_collect_bot_sessions, user_id, bot)
        memory_entries = await asyncio.to_thread(bot_store.list_memory, user_id, bot.id)
        core_memory = await asyncio.to_thread(bot_store.get_core_memory_readonly, user_id, bot.id)
        shared_profile = await asyncio.to_thread(bot_store.get_shared_profile_readonly, user_id)
        home_snapshot = (
            await asyncio.to_thread(
                bot_store.get_session_snapshot_readonly, user_id, bot.home_session_id
            )
            if bot.home_session_id
            else None
        )
        exchanges = await asyncio.to_thread(bot_store.list_exchanges, user_id, bot_id=bot.id)
        linked_projects: list[dict[str, Any]] = []
        if project_store is not None and bot.linked_project_ids:
            for pid in bot.linked_project_ids:
                try:
                    digest = await asyncio.to_thread(
                        _build_project_digest_payload,
                        user_id,
                        bot,
                        pid,
                        memory_entries=memory_entries,
                    )
                except OmnigentError as exc:
                    if exc.code == ErrorCode.NOT_FOUND:
                        continue
                    raise
                linked_projects.append(digest)
        bot_session_ids = {c.id for c in active_sessions}
        if bot.home_session_id:
            bot_session_ids.add(bot.home_session_id)
        routines: list[dict[str, Any]] = []
        if scheduled_task_store is not None:
            tasks = await asyncio.to_thread(
                scheduled_task_store.list,
                owner_user_id=user_id,
                exclude_agent_ids=PROACTIVE_AGENT_IDS,
            )
            linked_project_set = set(bot.linked_project_ids)
            for task in tasks:
                if (
                    (task.session_id and task.session_id in bot_session_ids)
                    or (bot.default_agent_id and task.agent_id == bot.default_agent_id)
                    or (task.project_id and task.project_id in linked_project_set)
                ):
                    routines.append(
                        {
                            "id": task.id,
                            "name": task.name,
                            "rrule": task.rrule,
                            "timezone": task.timezone,
                            "state": task.state,
                            "agent_id": task.agent_id,
                            "session_id": task.session_id,
                            "project_id": task.project_id,
                            "last_run_at": task.last_run_at,
                            "last_run_conversation_id": task.last_run_conversation_id,
                        }
                    )
        threads = [
            _serialize_session_summary(conv, bot)
            for conv in active_sessions
            if conv.id != bot.home_session_id
        ]
        return {
            "bot": _serialize_bot_summary(bot, home_conv, active_sessions),
            "home_session": (
                _serialize_session_summary(home_conv, bot) if home_conv is not None else None
            ),
            "threads": threads,
            "memory": [entry.model_dump() for entry in memory_entries],
            "core_memory": _serialize_curated_memory(
                core_memory, char_limit=BOT_CORE_CHAR_LIMIT, bot_id=bot.id
            ),
            "shared_profile": _serialize_curated_memory(
                shared_profile, char_limit=SHARED_PROFILE_CHAR_LIMIT
            ),
            "snapshot": {
                "session_id": bot.home_session_id,
                "frozen_at": home_snapshot.frozen_at if home_snapshot is not None else None,
                "stale": compute_snapshot_stale(
                    home_snapshot,
                    bot=bot,
                    core_memory=core_memory,
                    shared_profile=shared_profile,
                    memory_entries=memory_entries,
                ),
            },
            "linked_projects": linked_projects,
            "recent_exchanges": [ex.model_dump() for ex in exchanges],
            "routines": routines,
        }

    # ── 4b. GET / PUT /bots/{bot_id}/core & POST /snapshot/refresh ─

    @router.get("/bots/{bot_id}/core")
    async def get_bot_core(request: Request, bot_id: str) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        core = await asyncio.to_thread(bot_store.get_core_memory_readonly, user_id, bot.id)
        return _serialize_curated_memory(core, char_limit=BOT_CORE_CHAR_LIMIT, bot_id=bot.id)

    @router.put("/bots/{bot_id}/core")
    async def put_bot_core(
        request: Request,
        bot_id: str,
        body: BotCuratedMemoryWriteRequest,
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        entries = parse_curated_entries(entries=body.entries, content=body.content)
        core = await asyncio.to_thread(bot_store.put_core_memory, user_id, bot.id, entries)
        return _serialize_curated_memory(core, char_limit=BOT_CORE_CHAR_LIMIT, bot_id=bot.id)

    @router.post("/bots/{bot_id}/snapshot/refresh")
    async def refresh_bot_snapshot(
        request: Request,
        bot_id: str,
        body: BotSnapshotRefreshRequest | None = None,
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        requested_sid = body.session_id.strip() if body and body.session_id else None
        target_sid = requested_sid or bot.home_session_id
        if not target_sid:
            raise OmnigentError(
                "Bot has no active session to refresh snapshot for",
                code=ErrorCode.INVALID_INPUT,
            )
        known_sids = set(bot.thread_session_ids)
        if bot.home_session_id:
            known_sids.add(bot.home_session_id)
        if target_sid not in known_sids:
            raise OmnigentError(
                f"Session {target_sid!r} does not belong to bot {bot.name!r}",
                code=ErrorCode.NOT_FOUND,
            )
        snap = await asyncio.to_thread(
            build_and_freeze_bot_snapshot,
            bot_store=bot_store,
            owner_id=user_id,
            bot=bot,
            session_id=target_sid,
            project_store=project_store,
            persist=True,
        )
        return {
            "session_id": snap.session_id,
            "frozen_at": snap.frozen_at,
            "stale": False,
        }

    # ── 5. PATCH /bots/{bot_id} ──────────────────────────────────

    @router.patch("/bots/{bot_id}")
    async def update_bot(
        request: Request,
        bot_id: str,
        body: BotUpdateRequest,
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        existing = await asyncio.to_thread(_require_bot, user_id, bot_id)
        fields_set = body.model_fields_set
        updates: dict[str, Any] = {}
        for non_null_field in (
            "slug",
            "name",
            "title",
            "avatar_seed",
            "instructions",
            "execution_mode",
            "default_host_type",
            "max_hop_depth",
            "use_shared_profile",
            "playbook_write_approval",
            "dream_enabled",
            "hindsight_recall_mode",
        ):
            if non_null_field in fields_set:
                value = getattr(body, non_null_field)
                if value is not None:
                    updates[non_null_field] = value
        for nullable_field in (
            "default_harness",
            "default_model",
            "default_reasoning_effort",
            "default_host_id",
            "default_sandbox_provider",
            "default_workspace",
            "allowed_peer_bot_ids",
        ):
            if nullable_field in fields_set:
                updates[nullable_field] = getattr(body, nullable_field)
        if body.session_policies is not None:
            if request_from_agent(request):
                raise OmnigentError(
                    "Only a person can change bot policies", code=ErrorCode.FORBIDDEN
                )
            if body.session_policies and getattr(request.app.state, "policy_store", None) is None:
                raise OmnigentError(
                    "Session policies are unavailable on this server", code=ErrorCode.INVALID_INPUT
                )
            names: set[str] = set()
            for policy in body.session_policies:
                if not policy.name.strip() or len(policy.name) > 128 or policy.name in names:
                    raise OmnigentError(
                        "Use unique policy names of 1 to 128 characters",
                        code=ErrorCode.INVALID_INPUT,
                    )
                names.add(policy.name)
                await require_registered_policy_handler(
                    policy.handler,
                    dict(policy.factory_params) if policy.factory_params is not None else None,
                )
            from omnigent.stores.scheduled_task_store import encode_task_policies

            await asyncio.to_thread(encode_task_policies, tuple(body.session_policies))
            updates["session_policies"] = body.session_policies
        if body.mcp_registry_services is not None:
            from omnigent.server.routes.session_mcp_servers import _require_registry_service

            for service_id in body.mcp_registry_services:
                _require_registry_service(request, service_id, user_id)
            updates["mcp_registry_services"] = list(dict.fromkeys(body.mcp_registry_services))
        if body.preferred_skills is not None:
            updates["preferred_skills"] = list(dict.fromkeys(body.preferred_skills))
        if "fallback_agent_id" in fields_set:
            updates["fallback_agent_id"] = (
                await _validate_target_agent(user_id, body.fallback_agent_id)
                if body.fallback_agent_id
                else None
            )
            updates["fallback_model"] = body.fallback_model if body.fallback_agent_id else None
        elif "fallback_model" in fields_set:
            updates["fallback_model"] = body.fallback_model if existing.fallback_agent_id else None
        if "default_agent_id" in fields_set:
            if body.default_agent_id is None:
                updates["default_agent_id"] = None
            else:
                updates["default_agent_id"] = await _validate_target_agent(
                    user_id, body.default_agent_id
                )
        if "linked_project_ids" in fields_set and body.linked_project_ids is not None:
            updates["linked_project_ids"] = await asyncio.to_thread(
                _validate_linked_projects, user_id, body.linked_project_ids
            )
        if "budget" in fields_set and body.budget is not None:
            if request_from_agent(request):
                raise OmnigentError(
                    "Only a person can change bot budgets", code=ErrorCode.FORBIDDEN
                )
            updates["budget"] = body.budget

        updated = await asyncio.to_thread(bot_store.update_bot, user_id, existing.id, **updates)

        model_changed = (
            "default_model" in updates and updated.default_model != existing.default_model
        )
        effort_changed = (
            "default_reasoning_effort" in updates
            and updated.default_reasoning_effort != existing.default_reasoning_effort
        )
        if (
            body.sync_active_session
            and updated.home_session_id
            and (model_changed or effort_changed)
        ):
            home, sessions = await asyncio.to_thread(_collect_bot_sessions, user_id, updated)
            if home is None or not _matches_default_agent(updated, home):
                return _serialize_bot_summary(updated, home, sessions)
            conv_kwargs: dict[str, Any] = {}
            if model_changed:
                if updated.default_model is None:
                    conv_kwargs["_unset_model_override"] = True
                else:
                    conv_kwargs["model_override"] = updated.default_model
            if effort_changed:
                if updated.default_reasoning_effort is None:
                    conv_kwargs["_unset_reasoning_effort"] = True
                else:
                    conv_kwargs["reasoning_effort"] = updated.default_reasoning_effort
            await asyncio.to_thread(
                conversation_store.update_conversation_with_changes,
                updated.home_session_id,
                **conv_kwargs,
            )

        home_conv, active_sessions = await asyncio.to_thread(
            _collect_bot_sessions, user_id, updated
        )
        return _serialize_bot_summary(updated, home_conv, active_sessions)

    # ── 6. DELETE /bots/{bot_id} ─────────────────────────────────

    @router.delete("/bots/{bot_id}")
    async def delete_bot(request: Request, bot_id: str) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        if bot.is_primary or bot.id == PRIMARY_BOT_ID:
            raise OmnigentError(
                "The primary bot cannot be deleted",
                code=ErrorCode.INVALID_INPUT,
            )
        await asyncio.to_thread(bot_store.delete_bot, user_id, bot.id)
        return {"deleted": True, "id": bot.id}

    # ── 7. POST /bots/{bot_id}/ensure-session ────────────────────

    @router.post("/bots/{bot_id}/ensure-session", status_code=201)
    async def ensure_bot_session(
        request: Request,
        bot_id: str,
        body: BotEnsureSessionRequest | None = None,
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        payload = body or BotEnsureSessionRequest()

        if not payload.create_topic_thread and bot.home_session_id:
            existing = await asyncio.to_thread(
                conversation_store.get_conversation, bot.home_session_id
            )
            if existing is not None and not existing.archived:
                can_bind_host = (
                    await asyncio.to_thread(
                        _resolve_online_external_host_id,
                        request,
                        user_id,
                        payload.host_id or bot.default_host_id,
                    )
                    is not None
                )
                if not (existing.host_id is None and existing.runner_id is None and can_bind_host):
                    _, active_sessions = await asyncio.to_thread(
                        _collect_bot_sessions, user_id, bot
                    )
                    return {
                        "bot": _serialize_bot_summary(bot, existing, active_sessions),
                        "session": _serialize_session_summary(existing, bot),
                        "session_id": existing.id,
                        "created": False,
                    }

        project_id: str | None = None
        if payload.project_id:
            validated = await asyncio.to_thread(
                _validate_linked_projects, user_id, [payload.project_id]
            )
            project_id = validated[0]

        thread_kind: Literal["home", "topic"] = "topic" if payload.create_topic_thread else "home"
        session_resp, resolved_agent_id = await _create_bot_session(
            request,
            user_id,
            bot,
            thread_kind=thread_kind,
            agent_id=payload.agent_id,
            model_override=payload.model_override
            if "model_override" in payload.model_fields_set
            else bot.default_model,
            reasoning_effort=payload.reasoning_effort
            if "reasoning_effort" in payload.model_fields_set
            else bot.default_reasoning_effort,
            host_type=payload.host_type,
            sandbox_provider=payload.sandbox_provider,
            host_id=payload.host_id,
            workspace=payload.workspace,
            project_id=project_id,
            title=payload.title
            or (f"{bot.name} thread" if payload.create_topic_thread else bot.name),
        )
        updates: dict[str, Any] = {}
        if payload.create_topic_thread:
            updates["thread_session_ids"] = _append_thread_id(
                bot.thread_session_ids, session_resp.id
            )
        else:
            updates["home_session_id"] = session_resp.id
            if not bot.default_agent_id:
                updates["default_agent_id"] = resolved_agent_id
        updated_bot = await asyncio.to_thread(bot_store.update_bot, user_id, bot.id, **updates)
        home_conv, active_sessions = await asyncio.to_thread(
            _collect_bot_sessions, user_id, updated_bot
        )
        return {
            "bot": _serialize_bot_summary(updated_bot, home_conv, active_sessions),
            "session": session_resp.model_dump(),
            "session_id": session_resp.id,
            "created": True,
        }

    @router.post("/bots/{bot_id}/recommend-runtime")
    async def recommend_bot_runtime(
        request: Request, bot_id: str, body: BotRouteRequest
    ) -> dict[str, str]:
        from omnigent.server.routes._host_launch import resolve_host_owner
        from omnigent.server.routes._sessions.orchestration import recommend_native_runtime

        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        if host_store is None:
            raise OmnigentError("Connect a host first.", code=ErrorCode.INVALID_INPUT)
        host = await asyncio.to_thread(
            resolve_host_owner, user_id=user_id, host_id=body.host_id, host_store=host_store
        )
        preferred = await asyncio.to_thread(_resolve_agent_harness, bot.default_agent_id)
        harness, model, reason = await recommend_native_runtime(
            request,
            host,
            user_id,
            conversation_store,
            body.task,
            (preferred or bot.default_harness, bot.default_model),
        )
        return {"harness": harness, "model": model, "rationale": reason}

    # ── 8. POST /bots/{bot_id}/switch-runtime ────────────────────

    @router.post("/bots/{bot_id}/switch-runtime", status_code=201)
    async def switch_bot_runtime(
        request: Request,
        bot_id: str,
        body: BotSwitchRuntimeRequest,
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        fields_set = body.model_fields_set
        now_ts = int(time.time())

        if body.agent_id:
            target_agent_id = await _validate_target_agent(user_id, body.agent_id)
        elif bot.default_agent_id:
            target_agent_id = await _validate_target_agent(user_id, bot.default_agent_id)
        else:
            target_agent_id = await asyncio.to_thread(_resolve_fallback_agent_id)

        target_harness = await asyncio.to_thread(_resolve_agent_harness, target_agent_id)
        home_conv = (
            await asyncio.to_thread(conversation_store.get_conversation, bot.home_session_id)
            if bot.home_session_id
            else None
        )
        open_home = home_conv if home_conv is not None and not home_conv.archived else None
        current_harness = (
            await asyncio.to_thread(
                resolve_continuation_harness,
                open_home,
                agent_store=agent_store,
                agent_cache=agent_cache,
            )
            if open_home is not None
            else None
        )

        next_model = (
            _normalize_optional_override(body.model_override)
            if "model_override" in fields_set
            else bot.default_model
        )
        next_effort = (
            _normalize_optional_override(body.reasoning_effort)
            if "reasoning_effort" in fields_set
            else bot.default_reasoning_effort
        )
        effective_host_type: Literal["external", "managed"] = (
            body.host_type or bot.default_host_type or "external"
        )
        harness_for_check = (target_harness or current_harness or "").lower()
        can_switch_in_place = (
            open_home is not None
            and open_home.agent_id == target_agent_id
            and harness_for_check not in ("antigravity-native", "hermes-native")
            and (body.host_type is None or body.host_type == bot.default_host_type)
            and body.host_id is None
            and body.workspace is None
            and body.sandbox_provider is None
        )

        bot_updates: dict[str, Any] = {"default_agent_id": target_agent_id}
        if target_harness is not None:
            bot_updates["default_harness"] = target_harness
        if "model_override" in fields_set:
            bot_updates["default_model"] = next_model
        if "reasoning_effort" in fields_set:
            bot_updates["default_reasoning_effort"] = next_effort
        if body.execution_mode is not None:
            bot_updates["execution_mode"] = body.execution_mode

        if can_switch_in_place and open_home is not None:
            conv_kwargs: dict[str, Any] = {}
            if "model_override" in fields_set:
                if next_model is None:
                    conv_kwargs["_unset_model_override"] = True
                else:
                    conv_kwargs["model_override"] = next_model
            if "reasoning_effort" in fields_set:
                if next_effort is None:
                    conv_kwargs["_unset_reasoning_effort"] = True
                else:
                    conv_kwargs["reasoning_effort"] = next_effort
            updated_conv = open_home
            if conv_kwargs:
                result = await asyncio.to_thread(
                    conversation_store.update_conversation_with_changes,
                    open_home.id,
                    **conv_kwargs,
                )
                if result is not None:
                    updated_conv = result.conversation
            updated_bot = await asyncio.to_thread(
                bot_store.update_bot, user_id, bot.id, **bot_updates
            )
            exchange = _exchange_record(
                kind="runtime_switch",
                initiator_kind="person",
                status="completed",
                now_ts=now_ts,
                source_session_id=open_home.id,
                target_bot=updated_bot,
                target_session_id=updated_conv.id,
                context_mode=body.context_mode,
                response_summary=f"Switched in place on {target_harness or target_agent_id}",
            )
            await asyncio.to_thread(bot_store.record_exchange, user_id, exchange)
            _, active_sessions = await asyncio.to_thread(
                _collect_bot_sessions, user_id, updated_bot
            )
            return {
                "bot": _serialize_bot_summary(updated_bot, updated_conv, active_sessions),
                "session": _serialize_session_summary(updated_conv, updated_bot),
                "session_id": updated_conv.id,
                "handoff_prompt": None,
                "switched_in_place": True,
                "exchange": exchange.model_dump(),
            }

        if body.idempotency_key:
            existing_transfer = await asyncio.to_thread(
                _find_transfer_by_idempotency, user_id, bot.id, body.idempotency_key
            )
            if existing_transfer is not None and existing_transfer.kind == "runtime_switch":
                response = await _transfer_response(request, user_id, bot, existing_transfer)
                response.update(
                    {
                        "switched_in_place": False,
                        "pre_flushed": existing_transfer.pre_flushed,
                        "exchange": _transfer_exchange(
                            existing_transfer,
                            target_bot=bot,
                            status="delivered"
                            if existing_transfer.status in ("delivered", "verified", "promoted")
                            else "failed",
                            now_ts=now_ts,
                        ).model_dump(),
                    }
                )
                return response

        handoff_prompt: str | None = None
        pre_flushed = False
        if open_home is None:
            session_resp, _ = await _create_bot_session(
                request,
                user_id,
                bot,
                thread_kind="home",
                agent_id=target_agent_id,
                model_override=next_model,
                reasoning_effort=next_effort,
                host_type=effective_host_type,
                sandbox_provider=body.sandbox_provider,
                host_id=body.host_id,
                workspace=body.workspace,
                title=bot.name,
            )
            desired_updates: dict[str, Any] = {
                "home_session_id": session_resp.id,
                "default_host_type": effective_host_type,
            }
            desired_updates.update(bot_updates)
            if body.sandbox_provider is not None:
                desired_updates["default_sandbox_provider"] = body.sandbox_provider
            if body.host_id is not None:
                desired_updates["default_host_id"] = body.host_id
            if body.workspace is not None:
                desired_updates["default_workspace"] = body.workspace
            updated_bot = await asyncio.to_thread(
                bot_store.update_bot, user_id, bot.id, **desired_updates
            )
            await asyncio.to_thread(
                build_and_freeze_bot_snapshot,
                bot_store=bot_store,
                owner_id=user_id,
                bot=updated_bot,
                session_id=session_resp.id,
                project_store=project_store,
                persist=True,
            )
            exchange = _exchange_record(
                kind="runtime_switch",
                initiator_kind="person",
                status="completed",
                now_ts=now_ts,
                target_bot=updated_bot,
                target_session_id=session_resp.id,
                context_mode=body.context_mode,
                response_summary=f"Switched runtime to {target_harness or target_agent_id}",
            )
            await asyncio.to_thread(bot_store.record_exchange, user_id, exchange)
            new_home_conv, active_sessions = await asyncio.to_thread(
                _collect_bot_sessions, user_id, updated_bot
            )
            return {
                "bot": _serialize_bot_summary(updated_bot, new_home_conv, active_sessions),
                "session": session_resp.model_dump(),
                "session_id": session_resp.id,
                "handoff_prompt": None,
                "switched_in_place": False,
                "pre_flushed": False,
                "exchange": exchange.model_dump(),
            }

        if not harness_enforces_tool_free_verification(target_harness):
            raise OmnigentError(
                f"Tool-free handoff verification is not supported for harness "
                f"{target_harness or target_agent_id!r}; choose a supported harness.",
                code=ErrorCode.INVALID_INPUT,
            )
        source_revision, structured, handoff_prompt, captured_harness = await asyncio.to_thread(
            _capture_transfer_context, open_home, mode=body.context_mode
        )
        if captured_harness is not None:
            current_harness = captured_harness
        if (open_home.labels or {}).get(BOT_NO_MEMORY_LABEL_KEY) != "1":

            def _pre_flush_runtime_memory() -> bool:
                items = conversation_store.list_items(
                    open_home.id, limit=MAX_HANDOFF_SCANNED_ITEMS
                )
                lines: list[str] = []
                for item in items.data:
                    if item.type != "message":
                        continue
                    text = extract_item_text(getattr(item.data, "content", None)).strip()
                    if not text:
                        continue
                    role = getattr(item.data, "role", None) or "message"
                    snippet = text.replace("\n", " ")[:320]
                    lines.append(f"- **{role}**: {snippet}")
                if not lines:
                    return False
                tail = lines[-6:]
                header = (
                    f"Pre-flush before runtime switch from "
                    f"{current_harness or 'previous'} to "
                    f"{target_harness or target_agent_id} "
                    f"(source session: {open_home.id})."
                )
                body_text = "\n".join([header, "", *tail])[:2_400]
                try:
                    bot_store.put_memory(
                        user_id,
                        bot.id,
                        "topics/runtime-handoff-latest.md",
                        body_text,
                        "Auto pre-flush captured before cross-harness runtime switch",
                    )
                    return True
                except OmnigentError:
                    # Never block a runtime switch if transcript text tripped the write guard.
                    return False

            pre_flushed = await asyncio.to_thread(_pre_flush_runtime_memory)

        transfer_id = f"htr_{uuid.uuid4().hex}"
        exchange_id = f"bex_{uuid.uuid4().hex}"
        session_resp, _ = await _create_bot_session(
            request,
            user_id,
            bot,
            thread_kind="home",
            agent_id=target_agent_id,
            model_override=next_model,
            reasoning_effort=next_effort,
            host_type=effective_host_type,
            sandbox_provider=body.sandbox_provider,
            host_id=body.host_id,
            workspace=body.workspace,
            title=bot.name,
            handoff_source_id=open_home.id,
            handoff_mode=body.context_mode,
            handoff_source_harness=current_harness,
            handoff_transfer_id=transfer_id,
            handoff_status="pending",
            additional_labels={HANDOFF_TOOL_FREE_LABEL_KEY: "1"},
        )
        desired_updates = dict(bot_updates)
        desired_updates["default_host_type"] = effective_host_type
        if body.sandbox_provider is not None:
            desired_updates["default_sandbox_provider"] = body.sandbox_provider
        if body.host_id is not None:
            desired_updates["default_host_id"] = body.host_id
        if body.workspace is not None:
            desired_updates["default_workspace"] = body.workspace
        transfer = BotHandoffTransferRecord(
            id=transfer_id,
            bot_id=bot.id,
            kind="runtime_switch",
            status="pending",
            idempotency_key=body.idempotency_key,
            source_session_id=open_home.id,
            target_session_id=session_resp.id,
            source_revision=source_revision,
            context_mode=body.context_mode,
            structured_transfer=structured.as_dict(),
            required_facts=list(structured.required_facts),
            transfer_prompt=handoff_prompt,
            exchange_id=exchange_id,
            bot_updates=desired_updates,
            target_action="home",
            pre_flushed=pre_flushed,
            created_at=now_ts,
            updated_at=now_ts,
        )
        delivery = await _dispatch_transfer_prompt(
            request,
            user_id,
            session_resp.id,
            handoff_prompt,
            transfer_id=transfer_id,
            attempt=1,
        )
        transfer = _apply_transfer_delivery(transfer, delivery, now_ts=now_ts)
        await asyncio.to_thread(bot_store.put_handoff_transfer, user_id, transfer)
        exchange_status: Literal[
            "delivered", "queued", "completed", "failed", "refused", "runner_unavailable"
        ] = (
            "queued"
            if transfer.delivery_status in ("accepted", "duplicate")
            else "runner_unavailable"
            if transfer.delivery_status == "unavailable"
            else "failed"
        )
        exchange = _transfer_exchange(
            transfer,
            target_bot=bot,
            status=exchange_status,
            now_ts=now_ts,
            response_summary=None,
            refusal_reason=transfer.error,
        )
        await asyncio.to_thread(bot_store.record_exchange, user_id, exchange)
        response = await _transfer_response(
            request,
            user_id,
            bot,
            transfer,
            session_payload=session_resp.model_dump(),
            extra={
                "switched_in_place": False,
                "pre_flushed": pre_flushed,
                "exchange": exchange.model_dump(),
                "delivered": transfer.delivery_status in ("accepted", "duplicate"),
            },
        )
        if transfer.status == "failed":
            response["message"] = (
                transfer.error or "Connect a host to deliver the handoff context."
            )
        return response

    # ── 9. POST /bots/{bot_id}/message ───────────────────────────

    @router.post("/bots/{bot_id}/message", status_code=201)
    async def message_bot(
        request: Request,
        bot_id: str,
        body: BotMessageRequest,
    ) -> dict[str, Any]:
        user_id, source_session = await asyncio.to_thread(_resolve_caller, request)
        target_bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        now_ts = int(time.time())
        constraints = _normalize_constraints(body.constraints)
        expected_output = (body.expected_output or "").strip()
        context_mode = body.context_mode or "none"

        source_session_id = source_session.id if source_session is not None else None
        source_bot: BotRecord | None = None
        initiator_kind: Literal["person", "bot"] = "person"
        next_hop_depth = 0

        if source_session is not None:
            raw_source_bot_id = (source_session.labels or {}).get(BOT_ID_LABEL_KEY)
            if raw_source_bot_id:
                source_bot = await asyncio.to_thread(bot_store.get_bot, user_id, raw_source_bot_id)
                if source_bot is not None:
                    initiator_kind = "bot"
                    recent_exchanges = await asyncio.to_thread(
                        bot_store.list_exchanges, user_id, limit=200
                    )
                    latest_human_ts = await asyncio.to_thread(
                        _latest_human_message_at, conversation_store, source_session_id
                    )
                    parent_depth = effective_parent_hop_depth(
                        source_session_id,
                        recent_exchanges,
                        latest_human_message_at=latest_human_ts,
                    )
                    next_hop_depth = parent_depth + 1
                    allowed, reason = validate_bot_hop(
                        source_bot=source_bot,
                        target_bot=target_bot,
                        next_hop_depth=next_hop_depth,
                        recent_exchanges=recent_exchanges,
                        now_ts=now_ts,
                    )
                    if not allowed:
                        refusal = _exchange_record(
                            kind="bot_to_bot",
                            initiator_kind="bot",
                            status="refused",
                            now_ts=now_ts,
                            source_bot=source_bot,
                            source_session_id=source_session_id,
                            target_bot=target_bot,
                            project_id=body.project_id,
                            hop_depth=next_hop_depth,
                            task=body.task,
                            constraints=constraints,
                            expected_output=expected_output,
                            context_mode=context_mode,
                            refusal_reason=reason,
                        )
                        await asyncio.to_thread(bot_store.record_exchange, user_id, refusal)
                        code = (
                            ErrorCode.RATE_LIMITED
                            if reason and "rate limit" in reason.lower()
                            else ErrorCode.INVALID_INPUT
                        )
                        raise OmnigentError(reason or "Bot delegation refused", code=code)

        project_digest: str | None = None
        project_name: str | None = None
        if body.project_id:
            target_memory = await asyncio.to_thread(bot_store.list_memory, user_id, target_bot.id)
            digest_payload = await asyncio.to_thread(
                _build_project_digest_payload,
                user_id,
                target_bot,
                body.project_id,
                memory_entries=target_memory,
            )
            project_digest = digest_payload["digest"]
            project_name = digest_payload["project_name"]

        handoff_context: str | None = None
        if context_mode in ("status", "transcript") and source_session is not None:
            handoff_context, _, _ = await asyncio.to_thread(
                _build_handoff_context, source_session, mode=context_mode
            )

        updated_target, target_session_id, _ = await _ensure_target_session(
            request,
            user_id,
            target_bot,
            create_topic_thread=body.create_topic_thread or body.isolated_worktree,
            isolated_worktree=body.isolated_worktree,
            title=f"{target_bot.name}: {body.task[:48].strip()}"
            if body.create_topic_thread or body.isolated_worktree
            else target_bot.name,
        )

        exchange_id = f"bex_{uuid.uuid4().hex}"
        from_name = (
            source_bot.name
            if source_bot is not None
            else ("Session" if source_session is not None else "User")
        )
        from_slug = (
            source_bot.slug
            if source_bot is not None
            else ("session" if source_session is not None else "user")
        )
        max_hop = (
            min(source_bot.max_hop_depth, MAX_BOT_HOP_DEPTH)
            if source_bot is not None
            else min(updated_target.max_hop_depth, MAX_BOT_HOP_DEPTH)
        )
        envelope = build_bot_delegation_envelope(
            exchange_id=exchange_id,
            correlation_id=exchange_id,
            from_bot_name=from_name,
            from_bot_slug=from_slug,
            to_bot_name=updated_target.name,
            initiator_kind=initiator_kind,
            hop_depth=next_hop_depth,
            max_hop_depth=max_hop,
            task=body.task,
            constraints=constraints,
            expected_output=expected_output,
            project_digest=project_digest,
            handoff_context=handoff_context,
        )

        delivered, failure_reason = await _dispatch_bot_envelope(
            request,
            user_id,
            target_session_id,
            envelope,
            exchange_id=exchange_id,
            budget_estimates={
                key: value
                for key, value in {
                    "estimated_cost_usd": body.estimated_cost_usd,
                    "estimated_tokens": body.estimated_tokens,
                    "current_model": body.current_model,
                    "candidate_models": body.candidate_models,
                }.items()
                if value is not None
            },
        )
        status: Literal["delivered", "runner_unavailable"] = (
            "delivered" if delivered else "runner_unavailable"
        )
        exchange = _exchange_record(
            exchange_id=exchange_id,
            correlation_id=exchange_id,
            kind="bot_to_bot" if source_bot is not None else "session_to_bot",
            initiator_kind=initiator_kind,
            status=status,
            now_ts=now_ts,
            source_bot=source_bot,
            source_bot_name=None if source_bot is not None else from_name,
            source_session_id=source_session_id,
            target_bot=updated_target,
            target_session_id=target_session_id,
            project_id=body.project_id,
            project_name=project_name,
            hop_depth=next_hop_depth,
            task=body.task,
            constraints=constraints,
            expected_output=expected_output,
            context_mode=context_mode,
            refusal_reason=failure_reason,
        )
        saved_exchange = await asyncio.to_thread(bot_store.record_exchange, user_id, exchange)
        result: dict[str, Any] = {
            "exchange": saved_exchange.model_dump(),
            "delivered": delivered,
            "status": status,
            "target_session_id": target_session_id,
            "handoff_prompt": envelope,
        }
        if not delivered:
            result["message"] = "Attach a host or sandbox to this bot to deliver the message."
        return result

    # ── 10. POST /bots/{bot_id}/handoff-session ──────────────────

    @router.post("/bots/{bot_id}/handoff-session", status_code=201)
    async def handoff_bot_session(
        request: Request,
        bot_id: str,
        body: BotHandoffSessionRequest,
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        now_ts = int(time.time())

        if body.direction == "session_to_bot":
            if not body.source_session_id:
                raise OmnigentError(
                    "source_session_id is required for session_to_bot handoff",
                    code=ErrorCode.INVALID_INPUT,
                )
            source_conv = await require_access(
                user_id,
                body.source_session_id,
                LEVEL_READ,
                permission_store,
                conversation_store,
                read_conversation=True,
            )
            if source_conv is None:
                source_conv = await asyncio.to_thread(
                    conversation_store.get_conversation, body.source_session_id
                )
                if source_conv is None:
                    raise OmnigentError(
                        f"Session {body.source_session_id!r} not found",
                        code=ErrorCode.NOT_FOUND,
                    )
            if body.idempotency_key:
                existing_transfer = await asyncio.to_thread(
                    _find_transfer_by_idempotency, user_id, bot.id, body.idempotency_key
                )
                if existing_transfer is not None and existing_transfer.kind == "session_to_bot":
                    send_existing = (
                        "send_immediately" not in body.model_fields_set or body.send_immediately
                    )
                    status_existing: Literal["queued", "delivered", "runner_unavailable"] = (
                        "queued"
                        if not send_existing
                        else "delivered"
                        if existing_transfer.delivery_status in ("accepted", "duplicate")
                        else "runner_unavailable"
                    )
                    exchange_existing = _transfer_exchange(
                        existing_transfer,
                        target_bot=bot,
                        status=status_existing,
                        now_ts=now_ts,
                        refusal_reason=existing_transfer.error,
                    )
                    response_existing = await _transfer_response(
                        request, user_id, bot, existing_transfer
                    )
                    response_existing.update(
                        {
                            "delivered": status_existing == "delivered",
                            "status": status_existing,
                            "exchange": exchange_existing.model_dump(),
                        }
                    )
                    if status_existing == "runner_unavailable":
                        response_existing["message"] = (
                            existing_transfer.error or "Connect a host to deliver the message."
                        )
                    return response_existing

            task_text = (
                body.task.strip()
                if body.task and body.task.strip()
                else f"Continue work handed off from session {source_conv.title or source_conv.id}"
            )
            target_agent_for_check = bot.default_agent_id
            if not target_agent_for_check:
                try:
                    target_agent_for_check = await asyncio.to_thread(_resolve_fallback_agent_id)
                except OmnigentError:
                    target_agent_for_check = source_conv.agent_id
            target_harness_for_check = await asyncio.to_thread(
                _resolve_agent_harness, target_agent_for_check
            )
            if not harness_enforces_tool_free_verification(target_harness_for_check):
                raise OmnigentError(
                    f"Tool-free handoff verification is not supported for harness "
                    f"{target_harness_for_check or target_agent_for_check!r}; "
                    "choose a supported harness.",
                    code=ErrorCode.INVALID_INPUT,
                )
            source_revision, structured, transfer_prompt, source_harness = await asyncio.to_thread(
                _capture_transfer_context,
                source_conv,
                mode=body.context_mode,
                task_text=task_text,
            )
            send = "send_immediately" not in body.model_fields_set or body.send_immediately
            transfer_id = f"htr_{uuid.uuid4().hex}"
            exchange_id = f"bex_{uuid.uuid4().hex}"

            thread_kind: Literal["home", "topic"] = "topic" if body.create_topic_thread else "home"
            session_resp, resolved_agent_id = await _create_bot_session(
                request,
                user_id,
                bot,
                thread_kind=thread_kind,
                model_override=bot.default_model,
                reasoning_effort=bot.default_reasoning_effort,
                title=body.title
                or (
                    f"Handoff: {source_conv.title or source_conv.id}"
                    if body.create_topic_thread
                    else bot.name
                ),
                handoff_source_id=source_conv.id,
                handoff_mode=body.context_mode,
                handoff_source_harness=source_harness,
                handoff_transfer_id=transfer_id,
                handoff_status="pending",
                additional_labels={HANDOFF_TOOL_FREE_LABEL_KEY: "1"},
                fallback_agent_id=source_conv.agent_id,
            )
            target_session_id = session_resp.id
            target_action: Literal["home", "topic", "existing", "none"] = (
                "topic" if body.create_topic_thread else "home"
            )
            desired_updates: dict[str, Any] = {}
            if not body.create_topic_thread and not bot.default_agent_id:
                desired_updates["default_agent_id"] = resolved_agent_id
            updated_bot = bot
            session_payload = session_resp.model_dump()

            transfer = BotHandoffTransferRecord(
                id=transfer_id,
                bot_id=bot.id,
                kind="session_to_bot",
                status="pending",
                idempotency_key=body.idempotency_key,
                source_session_id=source_conv.id,
                target_session_id=target_session_id,
                source_revision=source_revision,
                context_mode=body.context_mode,
                structured_transfer=structured.as_dict(),
                required_facts=list(structured.required_facts),
                transfer_prompt=transfer_prompt,
                follow_up_prompt=task_text if send else None,
                exchange_id=exchange_id,
                bot_updates=desired_updates,
                target_action=target_action,
                created_at=now_ts,
                updated_at=now_ts,
            )
            delivered = False
            failure_reason: str | None = None
            if send:
                delivery = await _dispatch_transfer_prompt(
                    request,
                    user_id,
                    target_session_id,
                    transfer_prompt,
                    transfer_id=transfer_id,
                    attempt=1,
                    budget_estimates={
                        key: value
                        for key, value in {
                            "estimated_cost_usd": body.estimated_cost_usd,
                            "estimated_tokens": body.estimated_tokens,
                            "current_model": body.current_model,
                            "candidate_models": body.candidate_models,
                        }.items()
                        if value is not None
                    },
                )
                transfer = _apply_transfer_delivery(transfer, delivery, now_ts=now_ts)
                delivered = transfer.delivery_status in ("accepted", "duplicate")
                failure_reason = transfer.error
            await asyncio.to_thread(bot_store.put_handoff_transfer, user_id, transfer)
            status: Literal["queued", "delivered", "runner_unavailable"] = (
                "queued" if not send else "delivered" if delivered else "runner_unavailable"
            )
            exchange = _exchange_record(
                exchange_id=exchange_id,
                correlation_id=exchange_id,
                kind="session_to_bot",
                initiator_kind="person",
                status=status,
                now_ts=now_ts,
                source_bot_name="Session",
                source_session_id=source_conv.id,
                target_bot=updated_bot,
                target_session_id=target_session_id,
                project_id=source_conv.project_id,
                hop_depth=0,
                task=task_text,
                context_mode=body.context_mode,
                refusal_reason=failure_reason,
            )
            saved_exchange = await asyncio.to_thread(bot_store.record_exchange, user_id, exchange)
            response = await _transfer_response(
                request,
                user_id,
                updated_bot,
                transfer,
                session_payload=session_payload,
                extra={
                    "delivered": delivered,
                    "status": status,
                    "exchange": saved_exchange.model_dump(),
                },
            )
            if send and not delivered:
                response["message"] = failure_reason or "Connect a host to deliver the message."
            return response

        # direction == "bot_to_session"
        project_id: str | None = None
        if body.project_id:
            validated = await asyncio.to_thread(
                _validate_linked_projects, user_id, [body.project_id]
            )
            project_id = validated[0]

        source_conv: Conversation | None = None
        source_session_id = body.source_session_id or bot.home_session_id
        if body.source_session_id:
            source_conv = await require_access(
                user_id,
                body.source_session_id,
                LEVEL_READ,
                permission_store,
                conversation_store,
                read_conversation=True,
            )
        elif bot.home_session_id:
            source_conv = await asyncio.to_thread(
                conversation_store.get_conversation, bot.home_session_id
            )

        sections: list[str] = []
        if body.task and body.task.strip():
            sections.append(f"## Task\n{body.task.strip()}")
        if source_conv is not None:
            handoff_text, _, _ = await asyncio.to_thread(
                _build_handoff_context, source_conv, mode=body.context_mode
            )
            sections.append(handoff_text)
        memory_entries = await asyncio.to_thread(bot_store.list_memory, user_id, bot.id)
        mem_summary = _format_memory_summary(memory_entries)
        if mem_summary:
            sections.append(mem_summary)
        handoff_prompt = "\n\n".join(sections)

        effective_host_type: Literal["external", "managed"] = (
            body.host_type or bot.default_host_type or "external"
        )
        initial_input = (
            SessionStartupInput(
                type="message",
                data={
                    "role": "user",
                    "content": [{"type": "input_text", "text": handoff_prompt}],
                },
            )
            if effective_host_type == "managed" and body.send_immediately and handoff_prompt
            else None
        )
        source_harness = (
            await asyncio.to_thread(
                resolve_continuation_harness,
                source_conv,
                agent_store=agent_store,
                agent_cache=agent_cache,
            )
            if source_conv is not None
            else None
        )
        worker_title = body.title or (
            f"{bot.name}: {body.task[:48].strip()}"
            if body.task and body.task.strip()
            else f"{bot.name} worker"
        )
        session_resp, _ = await _create_bot_session(
            request,
            user_id,
            bot,
            thread_kind="worker",
            agent_id=body.agent_id,
            model_override=body.model_override
            if "model_override" in body.model_fields_set
            else bot.default_model,
            reasoning_effort=body.reasoning_effort
            if "reasoning_effort" in body.model_fields_set
            else bot.default_reasoning_effort,
            host_type=effective_host_type,
            sandbox_provider=body.sandbox_provider,
            host_id=body.host_id,
            workspace=body.workspace,
            project_id=project_id,
            title=worker_title,
            initial_input=initial_input,
            handoff_source_id=source_conv.id if source_conv is not None else None,
            handoff_mode=body.context_mode if source_conv is not None else None,
            handoff_source_harness=source_harness,
        )
        updated_bot = await asyncio.to_thread(
            bot_store.update_bot,
            user_id,
            bot.id,
            thread_session_ids=_append_thread_id(bot.thread_session_ids, session_resp.id),
        )
        exchange = _exchange_record(
            kind="bot_to_session",
            initiator_kind="person",
            status="delivered",
            now_ts=now_ts,
            source_bot=updated_bot,
            source_session_id=source_session_id,
            target_session_id=session_resp.id,
            project_id=project_id,
            task=(body.task or "").strip(),
            context_mode=body.context_mode,
        )
        saved_exchange = await asyncio.to_thread(bot_store.record_exchange, user_id, exchange)
        home_conv, active_sessions = await asyncio.to_thread(
            _collect_bot_sessions, user_id, updated_bot
        )
        return {
            "bot": _serialize_bot_summary(updated_bot, home_conv, active_sessions),
            "session": session_resp.model_dump(),
            "session_id": session_resp.id,
            "handoff_prompt": handoff_prompt,
            "exchange": saved_exchange.model_dump(),
        }

    # ── 10b. Verified handoff transfer endpoints ─────────────────

    def _require_transfer(user_id: str | None, bot: BotRecord, transfer_id: str):
        transfer = bot_store.get_handoff_transfer_readonly(user_id, transfer_id)
        if transfer is None or transfer.bot_id != bot.id:
            raise OmnigentError(
                f"Handoff transfer {transfer_id!r} not found", code=ErrorCode.NOT_FOUND
            )
        return transfer

    @router.get("/bots/{bot_id}/handoffs/{transfer_id}")
    async def get_bot_handoff_transfer(
        request: Request, bot_id: str, transfer_id: str
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        transfer = await asyncio.to_thread(_require_transfer, user_id, bot, transfer_id)
        return await _transfer_response(request, user_id, bot, transfer)

    @router.post("/bots/{bot_id}/handoffs/{transfer_id}/verify")
    async def verify_bot_handoff_transfer(
        request: Request, bot_id: str, transfer_id: str
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        transfer = await asyncio.to_thread(_require_transfer, user_id, bot, transfer_id)
        updated_bot, updated_transfer, exchange = await _verify_transfer(
            request, user_id, bot, transfer
        )
        response = await _transfer_response(request, user_id, updated_bot, updated_transfer)
        response["verified"] = updated_transfer.status == "promoted"
        response["missing_facts"] = list(updated_transfer.missing_facts)
        if exchange is not None:
            response["exchange"] = exchange.model_dump()
        return response

    @router.post("/bots/{bot_id}/handoffs/{transfer_id}/retry")
    async def retry_bot_handoff_transfer(
        request: Request,
        bot_id: str,
        transfer_id: str,
        body: BotHandoffTransferActionRequest | None = None,
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        transfer = await asyncio.to_thread(_require_transfer, user_id, bot, transfer_id)
        action = body or BotHandoffTransferActionRequest()
        updated = await _retry_transfer(
            request, user_id, bot, transfer, idempotency_key=action.idempotency_key
        )
        return await _transfer_response(request, user_id, bot, updated)

    @router.post("/bots/{bot_id}/handoffs/{transfer_id}/return-to-source")
    async def return_bot_handoff_transfer_to_source(
        request: Request,
        bot_id: str,
        transfer_id: str,
        body: BotHandoffTransferActionRequest | None = None,
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        transfer = await asyncio.to_thread(_require_transfer, user_id, bot, transfer_id)
        action = body or BotHandoffTransferActionRequest()
        now_ts = int(time.time())
        if transfer.status == "returned":
            return await _transfer_response(request, user_id, bot, transfer)
        fresh_bot = await asyncio.to_thread(bot_store.get_bot, user_id, bot.id) or bot
        source_id = transfer.source_session_id
        source = (
            await asyncio.to_thread(conversation_store.get_conversation, source_id)
            if source_id
            else None
        )
        if transfer.status == "promoted":
            if source is None or source.archived:
                raise OmnigentError(
                    "The original source session is no longer available to return to.",
                    code=ErrorCode.INVALID_INPUT,
                )
            updates: dict[str, Any] = {"home_session_id": source.id}
            if transfer.target_action == "home" and transfer.target_session_id:
                threads = [sid for sid in fresh_bot.thread_session_ids if sid != source.id]
                updates["thread_session_ids"] = _append_thread_id(
                    threads, transfer.target_session_id
                )
            fresh_bot = await asyncio.to_thread(
                bot_store.update_bot, user_id, fresh_bot.id, **updates
            )
        if transfer.target_session_id:
            await asyncio.to_thread(
                conversation_store.update_conversation_with_changes,
                transfer.target_session_id,
                label_updates={
                    HANDOFF_TRANSFER_LABEL_KEY: transfer.id,
                    HANDOFF_STATUS_LABEL_KEY: "returned",
                    HANDOFF_TOOL_FREE_LABEL_KEY: "0",
                },
            )
        returned = transfer.model_copy(
            update={
                "status": "returned",
                "last_action_key": action.idempotency_key or transfer.last_action_key,
                "updated_at": now_ts,
            }
        )
        await asyncio.to_thread(bot_store.put_handoff_transfer, user_id, returned)
        exchange = _transfer_exchange(
            returned,
            target_bot=fresh_bot,
            status="failed",
            now_ts=now_ts,
            response_summary=f"Returned to source session {source_id}",
        )
        await asyncio.to_thread(bot_store.record_exchange, user_id, exchange)
        response = await _transfer_response(request, user_id, fresh_bot, returned)
        response["exchange"] = exchange.model_dump()
        return response

    @router.post("/bots/{bot_id}/handoffs/{transfer_id}/confirm")
    async def confirm_bot_handoff_transfer(
        request: Request,
        bot_id: str,
        transfer_id: str,
        body: BotHandoffTransferActionRequest,
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        transfer = await asyncio.to_thread(_require_transfer, user_id, bot, transfer_id)
        if not body.confirm_incomplete:
            raise OmnigentError(
                "Explicit confirmation is required to continue with incomplete context.",
                code=ErrorCode.INVALID_INPUT,
            )
        if body.idempotency_key and transfer.last_action_key == body.idempotency_key:
            return await _transfer_response(request, user_id, bot, transfer)
        if transfer.status not in ("mismatch", "timeout"):
            raise OmnigentError(
                "Only a mismatched or timed-out transfer can be confirmed as incomplete.",
                code=ErrorCode.CONFLICT,
            )
        updated_bot, updated_transfer, exchange = await _verify_transfer(
            request, user_id, bot, transfer, force_incomplete=True
        )
        updated_transfer = updated_transfer.model_copy(
            update={
                "last_action_key": body.idempotency_key or transfer.last_action_key,
                "updated_at": updated_transfer.updated_at,
            }
        )
        await asyncio.to_thread(bot_store.put_handoff_transfer, user_id, updated_transfer)
        response = await _transfer_response(request, user_id, updated_bot, updated_transfer)
        response["verified"] = updated_transfer.status == "promoted"
        response["missing_facts"] = list(updated_transfer.missing_facts)
        if exchange is not None:
            response["exchange"] = exchange.model_dump()
        return response

    # ── 11. GET /bots/{bot_id}/projects/{project_id}/context ─────

    @router.get("/bots/{bot_id}/projects/{project_id}/context")
    async def get_bot_project_context(
        request: Request,
        bot_id: str,
        project_id: str,
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        memory_entries = await asyncio.to_thread(bot_store.list_memory, user_id, bot.id)
        return await asyncio.to_thread(
            _build_project_digest_payload,
            user_id,
            bot,
            project_id,
            memory_entries=memory_entries,
        )

    # ── 12. GET / PUT / DELETE /bots/{bot_id}/memory ─────────────

    @router.get("/bots/{bot_id}/memory")
    async def get_bot_memory(
        request: Request,
        bot_id: str,
        path: str | None = Query(default=None, max_length=_MAX_MEMORY_PATH_CHARS),
    ) -> dict[str, Any]:
        user_id, source_session = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        entries = await asyncio.to_thread(bot_store.list_memory, user_id, bot.id)
        if source_session is not None:
            entries = [
                entry
                for entry in entries
                if not (entry.kind == "playbook" and entry.status == "staged")
            ]
        if path is not None:
            normalized = path.strip()
            match = next((e for e in entries if e.path == normalized), None)
            if match is None:
                raise OmnigentError(f"Memory entry {path!r} not found", code=ErrorCode.NOT_FOUND)
            return match.model_dump()
        return {"entries": [entry.model_dump() for entry in entries]}

    @router.put("/bots/{bot_id}/memory")
    async def put_bot_memory(
        request: Request,
        bot_id: str,
        body: BotMemoryWriteRequest,
    ) -> dict[str, Any]:
        user_id, source_session = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        clamped_desc = (body.description or "").strip()[:_MAX_MEMORY_DESC_STORE_CHARS]
        is_bot_caller = source_session is not None
        norm_prefix = body.path.strip().lstrip("/")
        inferred_kind = (
            body.kind
            if body.kind is not None
            else ("playbook" if norm_prefix.startswith("playbooks/") else "topic")
        )
        effective_status = body.status
        if inferred_kind == "playbook" and is_bot_caller and bot.playbook_write_approval:
            effective_status = "staged"
        entry = await asyncio.to_thread(
            bot_store.put_memory,
            user_id,
            bot.id,
            body.path,
            body.content,
            clamped_desc,
            kind=inferred_kind,
            status=effective_status,
            source_kind="bot" if is_bot_caller else "user",
            source_session_id=source_session.id if source_session is not None else None,
            pinned=body.pinned,
        )
        return entry.model_dump()

    @router.delete("/bots/{bot_id}/memory")
    async def delete_bot_memory(
        request: Request,
        bot_id: str,
        path: str = Query(min_length=1, max_length=_MAX_MEMORY_PATH_CHARS),
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        deleted = await asyncio.to_thread(bot_store.delete_memory, user_id, bot.id, path)
        return {"deleted": deleted}

    @router.get("/bots/{bot_id}/playbooks")
    async def list_bot_playbooks(request: Request, bot_id: str) -> dict[str, Any]:
        user_id, source_session = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        entries = await asyncio.to_thread(bot_store.list_memory, user_id, bot.id)
        playbooks = [entry for entry in entries if entry.kind == "playbook"]
        if source_session is not None:
            playbooks = [entry for entry in playbooks if entry.status != "staged"]
        return {
            "playbooks": [entry.model_dump() for entry in playbooks],
            "drafts": [entry.model_dump() for entry in playbooks if entry.status == "staged"],
            "active": [entry.model_dump() for entry in playbooks if entry.status == "active"],
        }

    @router.post("/bots/{bot_id}/playbooks/generate")
    @router.post("/bots/{bot_id}/playbooks/suggest")
    async def generate_bot_playbooks(
        request: Request,
        bot_id: str,
        body: BotPlaybookGenerateRequest | None = None,
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        owned_convs = await asyncio.to_thread(_list_owned_conversations, user_id, limit=200)
        home_conv, active_sessions = await asyncio.to_thread(
            _collect_bot_sessions, user_id, bot, owned_convs=owned_convs
        )
        bot_sessions = list(active_sessions)
        if home_conv is not None and all(conv.id != home_conv.id for conv in bot_sessions):
            bot_sessions.append(home_conv)
        sessions = bot_sessions
        if body is not None and body.session_ids is not None:
            by_id = {conv.id: conv for conv in owned_convs}
            for conv in bot_sessions:
                by_id.setdefault(conv.id, conv)
            selected = []
            for session_id in dict.fromkeys(body.session_ids):
                conv = by_id.get(session_id)
                if conv is None:
                    raise OmnigentError(
                        f"Session {session_id!r} not found", code=ErrorCode.NOT_FOUND
                    )
                belongs = (
                    conv.id == bot.home_session_id
                    or conv.id in bot.thread_session_ids
                    or (conv.labels or {}).get(BOT_ID_LABEL_KEY) == bot.id
                )
                if not belongs:
                    raise OmnigentError(
                        f"Session {session_id!r} does not belong to bot {bot.name!r}",
                        code=ErrorCode.NOT_FOUND,
                    )
                selected.append(conv)
            sessions = selected
        synthesizer = BotPlaybookSynthesizer(
            bot_store=bot_store,
            conversation_store=conversation_store,
        )
        return await asyncio.to_thread(
            synthesizer.generate,
            user_id,
            bot.id,
            conversations=sessions,
            min_runs=body.min_runs if body is not None else 2,
        )

    @router.post("/bots/{bot_id}/playbooks/review")
    async def review_bot_playbook(
        request: Request,
        bot_id: str,
        body: BotPlaybookReviewRequest,
    ) -> dict[str, Any]:
        user_id, source_session = await asyncio.to_thread(_resolve_caller, request)
        if source_session is not None:
            raise OmnigentError(
                "Playbook review requires a human reviewer", code=ErrorCode.FORBIDDEN
            )
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        reviewer = user_id or RESERVED_USER_LOCAL
        if body.decision == "share":
            entry = await asyncio.to_thread(
                bot_store.share_playbook,
                user_id,
                bot.id,
                body.path,
                target_bot_ids=body.shared_with_bot_ids or [],
                reviewer=reviewer,
            )
            return entry.model_dump()
        entry = await asyncio.to_thread(
            bot_store.apply_playbook_review,
            user_id,
            bot.id,
            body.path,
            decision=body.decision,
            reviewer=reviewer,
            content=body.content,
            description=body.description,
            target_version=body.version,
        )
        return entry.model_dump()

    @router.post("/bots/{bot_id}/playbooks/share")
    async def share_bot_playbook(
        request: Request,
        bot_id: str,
        body: BotPlaybookShareRequest,
    ) -> dict[str, Any]:
        user_id, source_session = await asyncio.to_thread(_resolve_caller, request)
        if source_session is not None:
            raise OmnigentError(
                "Playbook sharing requires a human reviewer", code=ErrorCode.FORBIDDEN
            )
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        entry = await asyncio.to_thread(
            bot_store.share_playbook,
            user_id,
            bot.id,
            body.path,
            target_bot_ids=body.shared_with_bot_ids,
            reviewer=user_id or RESERVED_USER_LOCAL,
        )
        return entry.model_dump()

    @router.post("/bots/{bot_id}/playbooks/outcomes")
    async def record_bot_playbook_outcome(
        request: Request,
        bot_id: str,
        body: BotPlaybookOutcomeRequest,
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        entry = await asyncio.to_thread(
            bot_store.record_playbook_outcome,
            user_id,
            bot.id,
            body.path,
            success=body.success,
            tools_used=body.tools_used,
            session_id=body.session_id,
            note=body.note,
            recorded_by=user_id or RESERVED_USER_LOCAL,
        )
        return entry.model_dump()

    @router.post("/bots/{bot_id}/memory/pin")
    async def pin_bot_memory(
        request: Request,
        bot_id: str,
        body: BotMemoryPinRequest,
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        entry = await asyncio.to_thread(
            bot_store.set_memory_pinned, user_id, bot.id, body.path, body.pinned
        )
        return entry.model_dump()

    @router.post("/bots/{bot_id}/memory/undo")
    async def undo_bot_memory(
        request: Request,
        bot_id: str,
        body: BotMemoryUndoRequest,
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        entry = await asyncio.to_thread(bot_store.undo_memory_entry, user_id, bot.id, body.path)
        return entry.model_dump()

    @router.post("/bots/{bot_id}/memory/patch")
    async def patch_bot_memory(
        request: Request,
        bot_id: str,
        body: BotMemoryPatchRequest,
    ) -> dict[str, Any]:
        user_id, source_session = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        if body.target == "core":
            updated = await asyncio.to_thread(
                bot_store.patch_core_memory,
                user_id,
                bot.id,
                action=body.action,
                content=body.content,
                old_text=body.old_text,
            )
            result = _serialize_curated_memory(
                updated, char_limit=BOT_CORE_CHAR_LIMIT, bot_id=bot.id
            )
            return {"target": "core", "action": body.action, **result}
        if body.target == "user_profile":
            updated = await asyncio.to_thread(
                bot_store.patch_shared_profile,
                user_id,
                action=body.action,
                content=body.content,
                old_text=body.old_text,
            )
            result = _serialize_curated_memory(updated, char_limit=SHARED_PROFILE_CHAR_LIMIT)
            return {"target": "user_profile", "action": body.action, **result}
        if not body.path or not body.path.strip():
            raise OmnigentError(
                f"path is required when target={body.target!r}",
                code=ErrorCode.INVALID_INPUT,
            )
        clamped_desc = (
            body.description.strip()[:_MAX_MEMORY_DESC_STORE_CHARS]
            if body.description is not None
            else None
        )
        is_bot_caller = source_session is not None
        target_kind: Literal["topic", "playbook"] = (
            "playbook" if body.target == "playbook" else "topic"
        )
        effective_status: Literal["active", "staged", "archived"] | None = (
            "staged"
            if target_kind == "playbook" and is_bot_caller and bot.playbook_write_approval
            else None
        )
        entry = await asyncio.to_thread(
            bot_store.patch_memory,
            user_id,
            bot.id,
            path=body.path,
            action=body.action,
            content=body.content,
            old_text=body.old_text,
            description=clamped_desc,
            kind=target_kind,
            status=effective_status,
            source_kind="bot" if is_bot_caller else "user",
            source_session_id=source_session.id if source_session is not None else None,
        )
        return {
            "target": body.target,
            "action": body.action,
            "deleted": entry is None,
            "entry": entry.model_dump() if entry is not None else None,
        }

    @router.get("/bots/{bot_id}/recall")
    async def recall_bot_memory_get(
        request: Request,
        bot_id: str,
        query: str = Query(min_length=1, max_length=400),
        include_projects: bool = Query(default=False),
        limit: int = Query(default=8, ge=1, le=20),
    ) -> dict[str, Any]:
        return await recall_bot_memory(
            request,
            bot_id,
            BotRecallRequest(query=query, include_projects=include_projects, limit=limit),
        )

    @router.post("/bots/{bot_id}/recall")
    async def recall_bot_memory(
        request: Request,
        bot_id: str,
        body: BotRecallRequest,
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        query = body.query.strip()
        if not query:
            raise OmnigentError("query must not be empty", code=ErrorCode.INVALID_INPUT)

        def _run_recall() -> dict[str, Any]:
            owned_convs = _list_owned_conversations(user_id, limit=250)
            by_id = {c.id: c for c in owned_convs}
            bot_session_ids: list[str] = []
            seen: set[str] = set()
            for sid in [bot.home_session_id, *bot.thread_session_ids]:
                if sid and sid not in seen:
                    seen.add(sid)
                    bot_session_ids.append(sid)
            for conv in owned_convs:
                if (conv.labels or {}).get(BOT_ID_LABEL_KEY) == bot.id and conv.id not in seen:
                    seen.add(conv.id)
                    bot_session_ids.append(conv.id)

            scope_by_sid: dict[str, Literal["bot", "project"]] = dict.fromkeys(
                bot_session_ids, "bot"
            )
            if body.include_projects and bot.linked_project_ids:
                linked_set = set(bot.linked_project_ids)
                for conv in owned_convs:
                    if conv.project_id in linked_set and conv.id not in scope_by_sid:
                        scope_by_sid[conv.id] = "project"

            if not scope_by_sid:
                return {"query": query, "matches": [], "searched_session_count": 0}

            tokens = [t.casefold() for t in re.findall(r"[A-Za-z0-9_]+", query) if t]
            fts_query = " ".join(f'"{t}"' for t in tokens) if tokens else ""

            raw_hits: list[tuple[str, Any]] = []
            if user_id and fts_query:
                from sqlalchemy.exc import SQLAlchemyError

                for sid in scope_by_sid:
                    try:
                        found = conversation_store.search(
                            fts_query,
                            conversation_id=sid,
                            limit=body.limit,
                            accessible_by=user_id,
                        )
                    except (OmnigentError, SQLAlchemyError, ValueError):
                        found = []
                    for item in found:
                        raw_hits.append((sid, item))
            if not raw_hits:
                # Fallback scan over already-authorized scoped transcripts (e.g. local single-user
                # mode, punctuation-only query, or unindexed items).
                q_lower = query.casefold()
                for sid in scope_by_sid:
                    page = conversation_store.list_items(sid, limit=150)
                    for item in reversed(page.data):
                        if item.type != "message":
                            continue
                        text = extract_item_text(getattr(item.data, "content", None))
                        if not text:
                            continue
                        t_lower = text.casefold()
                        if (tokens and all(tok in t_lower for tok in tokens)) or (
                            q_lower in t_lower
                        ):
                            raw_hits.append((sid, item))
                            if len(raw_hits) >= body.limit * 2:
                                break

            matches: list[dict[str, Any]] = []
            seen_items: set[str] = set()
            for sid, item in raw_hits:
                if item.id in seen_items:
                    continue
                seen_items.add(item.id)
                text = extract_item_text(getattr(item.data, "content", None)).strip()
                if not text:
                    continue
                conv = by_id.get(sid) or conversation_store.get_conversation(sid)
                safe_snippet = re.sub(
                    r"<\s*/\s*omnigent_bot_envelope\s*>",
                    "&lt;/omnigent_bot_envelope&gt;",
                    text.replace("\n", " "),
                    flags=re.IGNORECASE,
                ).replace("```", "` ` `")[:600]
                role = getattr(item.data, "role", None) or item.type
                matches.append(
                    {
                        "session_id": sid,
                        "session_title": conv.title if conv is not None else None,
                        "item_id": item.id,
                        "role": role,
                        "snippet": safe_snippet,
                        "created_at": item.created_at,
                        "scope": scope_by_sid[sid],
                    }
                )
                if len(matches) >= body.limit:
                    break
            return {
                "query": query,
                "matches": matches,
                "searched_session_count": len(scope_by_sid),
            }

        return await asyncio.to_thread(_run_recall)

    @router.put("/bots/{bot_id}/sessions/{session_id}/no-memory")
    async def set_bot_session_no_memory(
        request: Request,
        bot_id: str,
        session_id: str,
        body: BotSessionNoMemoryRequest,
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        known_sids = set(bot.thread_session_ids)
        if bot.home_session_id:
            known_sids.add(bot.home_session_id)
        if conv is None or (
            conv.id not in known_sids and (conv.labels or {}).get(BOT_ID_LABEL_KEY) != bot.id
        ):
            raise OmnigentError(
                f"Session {session_id!r} does not belong to bot {bot.name!r}",
                code=ErrorCode.NOT_FOUND,
            )
        await asyncio.to_thread(
            conversation_store.set_labels,
            conv.id,
            {BOT_NO_MEMORY_LABEL_KEY: "1" if body.enabled else "0"},
        )
        return {"session_id": conv.id, "no_memory": body.enabled}

    # ── 13. GET /bots/{bot_id}/exchanges ─────────────────────────

    @router.get("/bots/{bot_id}/exchanges")
    async def list_bot_exchanges(
        request: Request,
        bot_id: str,
        scope: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        filter_bot_id = None if (bot.is_primary and scope == "all") else bot.id
        exchanges = await asyncio.to_thread(
            bot_store.list_exchanges, user_id, bot_id=filter_bot_id, limit=limit
        )
        return {"exchanges": [ex.model_dump() for ex in exchanges]}

    # ── 14. Offline /dream consolidation & audit log (Phase 3) ───

    @router.post("/bots/{bot_id}/dream")
    async def run_bot_dream(
        request: Request,
        bot_id: str,
        trigger: Literal["manual", "scheduled"] = Query(default="manual"),
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        consolidator = BotDreamConsolidator(
            bot_store=bot_store,
            conversation_store=conversation_store,
        )
        run_record = await asyncio.to_thread(consolidator.run, user_id, bot.id, trigger=trigger)
        suggestions: list[dict[str, Any]] = []
        if trigger == "manual":
            owned_convs = await asyncio.to_thread(_list_owned_conversations, user_id, limit=200)
            home_conv, active_sessions = await asyncio.to_thread(
                _collect_bot_sessions, user_id, bot, owned_convs=owned_convs
            )
            sessions = list(active_sessions)
            if home_conv is not None and all(conv.id != home_conv.id for conv in sessions):
                sessions.append(home_conv)
            synthesizer = BotPlaybookSynthesizer(
                bot_store=bot_store,
                conversation_store=conversation_store,
            )
            suggestion_result = await asyncio.to_thread(
                synthesizer.generate, user_id, bot.id, conversations=sessions
            )
            suggestions = suggestion_result["drafts"]
        return {
            "run": run_record.model_dump(),
            "drafts": suggestions,
            "suggestions": suggestions,
        }

    @router.get("/bots/{bot_id}/dream-runs")
    async def list_bot_dream_runs(
        request: Request,
        bot_id: str,
        limit: int = Query(default=20, ge=1, le=30),
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        runs = await asyncio.to_thread(bot_store.list_dream_runs, user_id, bot.id, limit=limit)
        return {"runs": [run.model_dump() for run in runs]}

    @router.post("/bots/{bot_id}/dream-runs/{run_id}/undo")
    async def undo_bot_dream_run(
        request: Request,
        bot_id: str,
        run_id: str,
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        undone = await asyncio.to_thread(bot_store.undo_dream_run, user_id, bot.id, run_id)
        if undone is None:
            raise OmnigentError(
                f"Dream run {run_id!r} not found or already undone",
                code=ErrorCode.NOT_FOUND,
            )
        return {"run": undone.model_dump()}

    # ── 15. Export, Import & Observability Metrics (Phase 4) ─────

    memory_provider = BotMemoryProvider()

    @router.get("/bots/{bot_id}/memory/export")
    async def export_bot_memory(
        request: Request,
        bot_id: str,
        format: Literal["json", "markdown"] = Query(default="json"),
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        bundle = await asyncio.to_thread(bot_store.export_bot_memory_bundle, user_id, bot.id)
        if format == "markdown":
            return {
                "format": "markdown",
                "filename": f"{bot.slug}-memory.md",
                "markdown": render_bot_memory_markdown(bundle),
            }
        return {
            "format": "json",
            "filename": f"{bot.slug}-memory.json",
            "bundle": bundle,
        }

    @router.post("/bots/{bot_id}/memory/import")
    async def import_bot_memory(
        request: Request,
        bot_id: str,
        body: BotMemoryImportRequest,
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        return await asyncio.to_thread(
            bot_store.import_bot_memory_bundle,
            user_id,
            bot.id,
            body.bundle,
            replace_existing=body.replace_existing,
        )

    @router.get("/bots/{bot_id}/memory/metrics")
    async def get_bot_memory_metrics(
        request: Request,
        bot_id: str,
    ) -> dict[str, Any]:
        user_id, _ = await asyncio.to_thread(_resolve_caller, request)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)

        def _collect_metrics() -> dict[str, Any]:
            core = bot_store.get_core_memory_readonly(user_id, bot.id)
            profile = bot_store.get_shared_profile_readonly(user_id)
            entries = bot_store.list_memory_readonly(user_id, bot.id)
            dream_runs = bot_store.list_dream_runs(user_id, bot.id, limit=30)

            core_chars = curated_char_count(core.entries)
            profile_chars = curated_char_count(profile.entries)

            snap = (
                bot_store.get_session_snapshot_readonly(user_id, bot.home_session_id)
                if bot.home_session_id
                else None
            )
            snap_stale = (
                compute_snapshot_stale(
                    snap,
                    bot=bot,
                    core_memory=core,
                    shared_profile=profile if bot.use_shared_profile else BotCuratedMemory(),
                    memory_entries=entries,
                )
                if snap is not None
                else False
            )

            return {
                "bot_id": bot.id,
                "core_memory": {
                    "count": len(core.entries),
                    "char_count": core_chars,
                    "char_limit": BOT_CORE_CHAR_LIMIT,
                    "usage_percent": curated_usage_percent(core_chars, BOT_CORE_CHAR_LIMIT),
                },
                "shared_profile": {
                    "enabled": bot.use_shared_profile,
                    "count": len(profile.entries),
                    "char_count": profile_chars,
                    "char_limit": SHARED_PROFILE_CHAR_LIMIT,
                    "usage_percent": curated_usage_percent(
                        profile_chars, SHARED_PROFILE_CHAR_LIMIT
                    ),
                },
                "entries": {
                    "total": len(entries),
                    "active": sum(1 for e in entries if e.status == "active"),
                    "staged": sum(1 for e in entries if e.status == "staged"),
                    "archived": sum(1 for e in entries if e.status == "archived"),
                    "pinned": sum(1 for e in entries if e.pinned),
                    "playbooks": sum(1 for e in entries if e.kind == "playbook"),
                    "working": sum(1 for e in entries if e.kind == "working"),
                },
                "snapshot": {
                    "session_id": bot.home_session_id,
                    "frozen_at": snap.frozen_at if snap is not None else None,
                    "stale": snap_stale,
                    "prefix_cached": snap is not None and not snap_stale,
                },
                "dream": {
                    "enabled": bot.dream_enabled,
                    "total_runs": len(dream_runs),
                    "total_mutations": sum(len(r.mutations) for r in dream_runs),
                    "total_undos": sum(1 for r in dream_runs if r.undone_at is not None),
                    "last_run_at": dream_runs[0].finished_at if dream_runs else None,
                },
                "provider": memory_provider.status(user_id, bot.id, bot.hindsight_recall_mode),
            }

        return await asyncio.to_thread(_collect_metrics)

    # ── Universal messaging channels, pairing and delivery ledger ───────────

    async def _messaging_create_session(
        request: Request,
        user_id: str | None,
        bot: BotRecord,
        event: VerifiedInboundEvent,
        channel: ChannelRecord,
        pairing: PairingRecord,
        session_scope: str,
    ) -> str:
        del pairing
        if session_scope == "home":
            if channel.channel_type != "dm" or event.channel_type is not ChannelType.DM:
                raise WebhookRejected(
                    403,
                    "home_scope_forbidden",
                    "Private Home Chat is available only for explicit 1:1 owner DMs",
                )
            home_id = bot.home_session_id
            if not home_id:
                raise WebhookRejected(
                    403,
                    "home_scope_unavailable",
                    "This bot has no private Home Chat session to continue",
                )
            home = await asyncio.to_thread(conversation_store.get_conversation, home_id)
            if (
                home is None
                or home.archived
                or (home.labels or {}).get(BOT_ID_LABEL_KEY) != bot.id
            ):
                raise WebhookRejected(
                    403,
                    "home_scope_unavailable",
                    "This bot's private Home Chat session is unavailable",
                )
            if permission_store is not None:
                from omnigent.server.session_orchestration import require_owned_session

                try:
                    await asyncio.to_thread(
                        require_owned_session,
                        home_id,
                        user_id or RESERVED_USER_LOCAL,
                        conversation_store,
                        permission_store,
                        private=True,
                        owner_private=True,
                    )
                except OmnigentError as exc:
                    raise WebhookRejected(
                        403,
                        "home_scope_denied",
                        "The owner does not have private access to this Home Chat session",
                    ) from exc
            return home_id
        isolated_labels = {
            BOT_NO_MEMORY_LABEL_KEY: "1",
            REMOTE_CHANNEL_SESSION_LABEL_KEY: "1",
            MESSAGING_REPLY_SESSION_LABEL_KEY: "1",
        }
        session_resp, _resolved_agent = await _create_bot_session(
            request,
            user_id,
            bot,
            thread_kind="topic",
            title=f"{bot.name} · {event.provider.value} {event.external_channel_id}",
            extra_labels=isolated_labels,
        )
        await asyncio.to_thread(
            bot_store.update_bot,
            user_id,
            bot.id,
            thread_session_ids=_append_thread_id(bot.thread_session_ids, session_resp.id),
        )
        return str(session_resp.id)

    async def _messaging_bind_thread(
        request: Request,
        session_id: str,
        thread_id: str,
    ) -> None:
        del request
        await asyncio.to_thread(
            conversation_store.set_labels,
            session_id,
            {
                MESSAGING_REPLY_SESSION_LABEL_KEY: "1",
                MESSAGING_REPLY_THREAD_LABEL_KEY: thread_id,
            },
        )

    async def _messaging_dispatch(
        request: Request,
        user_id: str | None,
        session_id: str,
        envelope: str,
        event: VerifiedInboundEvent,
        channel: ChannelRecord,
        pairing: PairingRecord,
    ) -> bool:
        del channel, pairing, event
        delivered, _failure = await _dispatch_bot_envelope(
            request,
            user_id,
            session_id,
            envelope,
            exchange_id=f"msg_{uuid.uuid4().hex}",
        )
        return delivered

    messaging_location = getattr(conversation_store, "storage_location", None)
    if isinstance(messaging_location, str) and messaging_location:
        messaging_store = MessagingStore(messaging_location)
        router.include_router(
            create_messaging_router(
                messaging_store,
                bot_store=bot_store,
                conversation_store=conversation_store,
                auth_provider=auth_provider,
                permission_store=permission_store,
                session_bridge=_messaging_create_session,
                dispatch_bridge=_messaging_dispatch,
                thread_binder=_messaging_bind_thread,
            )
        )

    return router
