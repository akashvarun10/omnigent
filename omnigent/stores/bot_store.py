"""Per-user bot roster, configuration, memory, and delegation exchange storage.

Records live in the ``preferences`` table beside session metadata, mirroring
:mod:`omnigent.stores.user_settings_store`. Account deletion already removes a
user's ``preferences`` rows.
"""

from __future__ import annotations

import difflib
import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from typing import Any, Literal

import zstandard
from pydantic import BaseModel, Field, ValidationError, field_validator
from sqlalchemy import LargeBinary, delete, select, type_coerce
from sqlalchemy.orm import Session

from omnigent.db.account_authority import require_active_account
from omnigent.db.compression import decode
from omnigent.db.db_models import SqlPreference, current_workspace_id
from omnigent.db.preference_rows import insert_preference_row_if_missing, upsert_preference_row
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)
from omnigent.entities.bot_budget import BotBudgetConfig
from omnigent.entities.scheduled_task import ScheduledTaskPolicy
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.bot_memory_guard import (
    BOT_CORE_CHAR_LIMIT,
    SHARED_PROFILE_CHAR_LIMIT,
    validate_curated_entries,
    validate_memory_text,
    validate_playbook_template,
)

_logger = logging.getLogger(__name__)

PRIMARY_BOT_ID = "bot_jarvis"
PRIMARY_BOT_SLUG = "jarvis"
MAX_BOTS_PER_USER = 50
MAX_MEMORY_ENTRIES_PER_BOT = 100
MAX_MEMORY_CONTENT_BYTES = 16_000
MAX_EXCHANGES_PER_USER = 200
MAX_HANDOFF_TRANSFERS_PER_USER = 50
MAX_THREAD_SESSION_IDS = 100
MAX_LINKED_PROJECT_IDS = 50

BOT_ID_PATTERN = re.compile(r"^[a-z0-9_-]{1,64}$")
BOT_SLUG_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")

_BOT_LOCK_KEY = "bots.v1.lock"
_BOT_ROSTER_KEY = "bots.v1.roster"
_BOT_KEY_PREFIX = "bots.v1.bot."
_BOT_MEMORY_KEY_PREFIX = "bots.v1.memory."
_BOT_SHARED_PROFILE_KEY = "bots.v1.shared_profile"
_BOT_CORE_KEY_PREFIX = "bots.v1.core."
_BOT_SNAPSHOT_KEY_PREFIX = "bots.v1.snapshot."
_BOT_DREAM_RUNS_KEY_PREFIX = "bots.v1.dream_runs."
_BOT_EXCHANGES_KEY = "bots.v1.exchanges"
_BOT_HANDOFFS_KEY = "bots.v1.handoffs"

_MAX_DREAM_RUNS_PER_BOT = 30
_MAX_PLAYBOOK_REVISIONS = 10
_MAX_PLAYBOOK_OUTCOMES = 20
_MAX_ROSTER_DECODED_BYTES = 64 * 1024
_MAX_BOT_DECODED_BYTES = 512 * 1024
_MAX_MEMORY_DECODED_BYTES = MAX_MEMORY_ENTRIES_PER_BOT * (MAX_MEMORY_CONTENT_BYTES * 2 + 2_048)
_MAX_CURATED_DECODED_BYTES = 64 * 1024
_MAX_SNAPSHOT_DECODED_BYTES = 128 * 1024
_MAX_DREAM_RUNS_DECODED_BYTES = 512 * 1024
_MAX_EXCHANGES_DECODED_BYTES = 8 * 1024 * 1024
_MAX_HANDOFFS_DECODED_BYTES = 8 * 1024 * 1024
_MAX_BOT_NAME_CHARS = 120
_MAX_BOT_TITLE_CHARS = 200
_MAX_BOT_INSTRUCTIONS_CHARS = 32_000
_MAX_MEMORY_PATH_CHARS = 200
_MAX_MEMORY_DESCRIPTION_CHARS = 500
_MAX_EXCHANGE_TASK_CHARS = 4_000
_MAX_EXCHANGE_DETAIL_CHARS = 2_000

_JARVIS_DEFAULT_INSTRUCTIONS = (
    "You are Jarvis, the user's primary Chief of Staff bot in Omnigent.\n\n"
    "Responsibilities:\n"
    "- Coordinate work across the user's projects, active sessions, and specialist bots.\n"
    "- Keep responses concise, structured, and grounded in observed state.\n"
    "- Track durable user preferences, decisions, and standing context in your bot memory.\n\n"
    "Anti-sprawl discipline:\n"
    "- Always inspect your current `<bot_roster>` and existing sessions before creating a new "
    "specialist.\n"
    "- Prefer delegating to or extending an existing specialist over spawning duplicate bots.\n"
    "- Keep the specialist roster small, focused, and clearly differentiated.\n\n"
    "Delegation & specialist creation:\n"
    "- Use the typed `sys_bot_*` tools for all bot, project, and session coordination.\n"
    "- When delegating, include a crisp `task`, explicit `constraints`, and concrete "
    "`expected_output`.\n"
    "- Only call `sys_bot_create` when a durable, recurring workflow genuinely lacks a matching "
    "specialist on the roster. Give each new specialist a focused slug, title, clear "
    "instructions, and least-privilege peer allowlist / hop depth.\n"
    "- Respect hop-depth caps and peer allowlists; synthesize specialist outputs before replying "
    "to the user."
)

_IMMUTABLE_BOT_FIELDS = frozenset({"id", "is_primary", "created_at", "created_by_bot_id"})
_UPDATABLE_BOT_FIELDS = frozenset(
    {
        "slug",
        "name",
        "title",
        "avatar_seed",
        "instructions",
        "default_agent_id",
        "default_harness",
        "session_policies",
        "preferred_skills",
        "mcp_registry_services",
        "fallback_agent_id",
        "fallback_model",
        "default_model",
        "default_reasoning_effort",
        "execution_mode",
        "default_host_id",
        "default_host_type",
        "default_sandbox_provider",
        "default_workspace",
        "home_session_id",
        "thread_session_ids",
        "linked_project_ids",
        "allowed_peer_bot_ids",
        "max_hop_depth",
        "use_shared_profile",
        "playbook_write_approval",
        "dream_enabled",
        "hindsight_recall_mode",
        "budget",
    }
)


class BotRecord(BaseModel):
    """Persistent definition and defaults for one user-owned bot."""

    id: str
    slug: str
    name: str
    title: str = ""
    avatar_seed: str = "orbit"
    instructions: str = ""
    is_primary: bool = False
    default_agent_id: str | None = None
    default_harness: str | None = None
    default_model: str | None = None
    default_reasoning_effort: str | None = None
    execution_mode: Literal["local", "auto", "cloud"] = "local"
    default_host_id: str | None = None
    default_host_type: Literal["external", "managed"] = "external"
    default_sandbox_provider: str | None = None
    default_workspace: str | None = None
    home_session_id: str | None = None
    thread_session_ids: list[str] = Field(default_factory=list)
    session_policies: list[ScheduledTaskPolicy] = Field(default_factory=list)
    preferred_skills: list[str] = Field(default_factory=list)
    mcp_registry_services: list[str] = Field(default_factory=list)
    fallback_agent_id: str | None = None
    fallback_model: str | None = None
    linked_project_ids: list[str] = Field(default_factory=list)
    allowed_peer_bot_ids: list[str] | None = None
    max_hop_depth: int = Field(default=2, ge=0, le=10)
    use_shared_profile: bool = True
    playbook_write_approval: bool = True
    dream_enabled: bool = True
    hindsight_recall_mode: Literal["off", "tools", "prefetch", "hybrid"] = "off"
    budget: BotBudgetConfig = Field(default_factory=BotBudgetConfig)
    created_by_bot_id: str | None = None
    created_at: int
    updated_at: int

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        if not BOT_ID_PATTERN.fullmatch(value):
            raise ValueError(f"Invalid bot id {value!r}")
        return value

    @field_validator("slug")
    @classmethod
    def _validate_slug(cls, value: str) -> str:
        if not BOT_SLUG_PATTERN.fullmatch(value):
            raise ValueError(f"Invalid bot slug {value!r}")
        return value


class BotPlaybookSourceRef(BaseModel):
    """One distinct successful run that contributed evidence to a draft skill."""

    session_id: str
    turn_index: int = 0
    item_ids: list[str] = Field(default_factory=list)
    goal: str = ""
    observed_at: int = 0
    tool_sequence: list[str] = Field(default_factory=list)


class BotPlaybookRevision(BaseModel):
    """Snapshotted approved playbook revision preserved for version rollback."""

    version: int
    content: str
    description: str = ""
    inputs: list[str] = Field(default_factory=list)
    steps: list[str] = Field(default_factory=list)
    required_tools: list[str] = Field(default_factory=list)
    success_criteria: list[str] = Field(default_factory=list)
    source_refs: list[BotPlaybookSourceRef] = Field(default_factory=list)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    proposed_diff: str | None = None
    reviewer: str | None = None
    reviewed_at: int | None = None
    created_at: int = 0


class BotPlaybookOutcome(BaseModel):
    """Recorded reuse outcome for an approved playbook."""

    success: bool
    tools_used: list[str] = Field(default_factory=list)
    unexpected_tools: list[str] = Field(default_factory=list)
    session_id: str | None = None
    note: str = ""
    recorded_by: str | None = None
    recorded_at: int = 0


class BotMemoryEntry(BaseModel):
    """One named markdown/text memory entry or procedural playbook belonging to a bot."""

    path: str
    description: str = ""
    content: str
    updated_at: int
    kind: Literal["topic", "fact", "playbook", "working"] = "topic"
    status: Literal["active", "staged", "archived"] = "active"
    source_kind: Literal["user", "bot", "capture", "dream"] = "bot"
    source_session_id: str | None = None
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    pinned: bool = False
    last_verified_at: int | None = None
    expires_at: int | None = None
    prev_content: str | None = None
    # Procedural skill metadata and review/version state.
    version: int = 1
    base_version: int | None = None
    target_path: str | None = None
    goal: str = ""
    goal_signature: str = ""
    fingerprint: str = ""
    inputs: list[str] = Field(default_factory=list)
    steps: list[str] = Field(default_factory=list)
    required_tools: list[str] = Field(default_factory=list)
    success_criteria: list[str] = Field(default_factory=list)
    source_refs: list[BotPlaybookSourceRef] = Field(default_factory=list)
    proposed_diff: str | None = None
    reviewed_by: str | None = None
    reviewed_at: int | None = None
    revisions: list[BotPlaybookRevision] = Field(default_factory=list)
    shared_with_bot_ids: list[str] = Field(default_factory=list)
    shared_from_bot_id: str | None = None
    shared_from_path: str | None = None
    reuse_count: int = 0
    success_count: int = 0
    failure_count: int = 0
    consecutive_failures: int = 0
    last_used_at: int | None = None
    retirement_suggested: bool = False
    outcomes: list[BotPlaybookOutcome] = Field(default_factory=list)


class BotCuratedMemory(BaseModel):
    """Bounded curated memory entries (per-bot core memory or shared user profile)."""

    entries: list[str] = Field(default_factory=list)
    updated_at: int = 0


class BotSessionSnapshot(BaseModel):
    """Frozen resident prompt snapshot bound to one bot session for prefix caching."""

    session_id: str
    bot_id: str
    rendered: str
    core_updated_at: int = 0
    shared_profile_updated_at: int = 0
    memory_updated_at: int = 0
    use_shared_profile: bool = True
    frozen_at: int = 0
    fingerprint: str = ""


class BotDreamMutation(BaseModel):
    """Single reversible change applied by an offline /dream consolidation run."""

    path: str
    action: Literal["verified", "folded", "promoted", "demoted", "pruned", "corrected"]
    summary: str = ""
    before_content: str | None = None
    after_content: str | None = None
    before_status: Literal["active", "staged", "archived"] | None = None
    after_status: Literal["active", "staged", "archived"] | None = None


class BotDreamRunRecord(BaseModel):
    """Audit record for one offline /dream consolidation pass (supports 1-click Undo)."""

    id: str
    bot_id: str
    trigger: Literal["manual", "scheduled", "hook"] = "manual"
    started_at: int
    finished_at: int
    entries_checked: int = 0
    entries_changed: int = 0
    mutations: list[BotDreamMutation] = Field(default_factory=list)
    undone_at: int | None = None


class BotExchangeRecord(BaseModel):
    """Audit record of a typed delegation, handoff, or runtime switch."""

    id: str
    correlation_id: str
    kind: Literal[
        "bot_to_bot",
        "bot_to_project",
        "bot_to_session",
        "session_to_bot",
        "runtime_switch",
    ]
    initiator_kind: Literal["person", "bot", "routine"]
    source_bot_id: str | None = None
    source_bot_name: str | None = None
    source_session_id: str | None = None
    target_bot_id: str | None = None
    target_bot_name: str | None = None
    target_session_id: str | None = None
    project_id: str | None = None
    project_name: str | None = None
    hop_depth: int = 0
    task: str = ""
    constraints: str = ""
    expected_output: str = ""
    context_mode: str | None = None
    status: Literal[
        "delivered",
        "queued",
        "completed",
        "failed",
        "refused",
        "runner_unavailable",
    ]
    refusal_reason: str | None = None
    response_summary: str | None = None
    created_at: int
    updated_at: int


class BotHandoffTransferRecord(BaseModel):
    """Verified handoff transfer between a source session and a pending target."""

    id: str
    bot_id: str
    kind: Literal["runtime_switch", "session_to_bot", "bot_to_session", "session_handoff"]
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
    delivery_status: Literal["pending", "accepted", "duplicate", "failed", "unavailable"] = (
        "pending"
    )
    delivery_receipt_id: str | None = None
    verification_status: Literal["pending", "matched", "mismatch", "timeout"] = "pending"
    idempotency_key: str | None = None
    last_action_key: str | None = None
    attempt: int = 1
    source_session_id: str | None = None
    target_session_id: str | None = None
    source_revision: str = ""
    context_mode: Literal["status", "transcript"] = "status"
    structured_transfer: dict[str, Any] = Field(default_factory=dict)
    required_facts: list[str] = Field(default_factory=list)
    transfer_prompt: str = ""
    follow_up_prompt: str | None = None
    receiver_summary: str | None = None
    missing_facts: list[str] = Field(default_factory=list)
    confirmed_incomplete: bool = False
    dispatched_item_id: str | None = None
    baseline_item_count: int = 0
    dispatched_at: int | None = None
    verified_at: int | None = None
    promoted_at: int | None = None
    error: str | None = None
    exchange_id: str | None = None
    bot_updates: dict[str, Any] = Field(default_factory=dict)
    target_action: Literal["home", "topic", "existing", "none"] = "none"
    pre_flushed: bool = False
    created_at: int
    updated_at: int


def _pref_user_id(user_id: str | None) -> str:
    return RESERVED_USER_LOCAL if user_id is None else user_id


def _bot_key(bot_id: str) -> str:
    return f"{_BOT_KEY_PREFIX}{bot_id}"


def _memory_key(bot_id: str) -> str:
    return f"{_BOT_MEMORY_KEY_PREFIX}{bot_id}"


def _core_key(bot_id: str) -> str:
    return f"{_BOT_CORE_KEY_PREFIX}{bot_id}"


def _snapshot_key(session_id: str) -> str:
    return f"{_BOT_SNAPSHOT_KEY_PREFIX}{session_id}"


def _dream_runs_key(bot_id: str) -> str:
    return f"{_BOT_DREAM_RUNS_KEY_PREFIX}{bot_id}"


def _decode_dream_runs(raw: bytes | str | memoryview | None) -> list[BotDreamRunRecord]:
    parsed = _decode_json(raw, max_decoded_bytes=_MAX_DREAM_RUNS_DECODED_BYTES)
    if not isinstance(parsed, list):
        return []
    runs: list[BotDreamRunRecord] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        try:
            runs.append(BotDreamRunRecord.model_validate(item))
        except ValidationError:
            continue
    return runs


def _dedupe_strings(values: Iterable[str], *, limit: int, label: str) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for item in values:
        if not isinstance(item, str):
            raise OmnigentError(f"{label} entries must be strings", code=ErrorCode.INVALID_INPUT)
        cleaned = item.strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        result.append(cleaned)
    if len(result) > limit:
        raise OmnigentError(
            f"{label} cannot contain more than {limit} entries",
            code=ErrorCode.INVALID_INPUT,
        )
    return result


def _validate_slug(slug: str) -> str:
    if not isinstance(slug, str):
        raise OmnigentError("Bot slug must be a string", code=ErrorCode.INVALID_INPUT)
    cleaned = slug.strip()
    if not BOT_SLUG_PATTERN.fullmatch(cleaned):
        raise OmnigentError(
            f"Invalid bot slug {slug!r}; expected lowercase alphanumeric and hyphens (1-48 chars)",
            code=ErrorCode.INVALID_INPUT,
        )
    return cleaned


def _validate_name(name: str) -> str:
    if not isinstance(name, str):
        raise OmnigentError("Bot name must be a string", code=ErrorCode.INVALID_INPUT)
    cleaned = name.strip()
    if not cleaned:
        raise OmnigentError("Bot name cannot be empty", code=ErrorCode.INVALID_INPUT)
    if len(cleaned) > _MAX_BOT_NAME_CHARS:
        raise OmnigentError(
            f"Bot name cannot exceed {_MAX_BOT_NAME_CHARS} characters",
            code=ErrorCode.INVALID_INPUT,
        )
    return cleaned


def _validate_title(title: str) -> str:
    if not isinstance(title, str):
        raise OmnigentError("Bot title must be a string", code=ErrorCode.INVALID_INPUT)
    cleaned = title.strip()
    if len(cleaned) > _MAX_BOT_TITLE_CHARS:
        raise OmnigentError(
            f"Bot title cannot exceed {_MAX_BOT_TITLE_CHARS} characters",
            code=ErrorCode.INVALID_INPUT,
        )
    return cleaned


def _validate_instructions(instructions: str) -> str:
    if not isinstance(instructions, str):
        raise OmnigentError("Bot instructions must be a string", code=ErrorCode.INVALID_INPUT)
    if len(instructions) > _MAX_BOT_INSTRUCTIONS_CHARS:
        raise OmnigentError(
            f"Bot instructions cannot exceed {_MAX_BOT_INSTRUCTIONS_CHARS} characters",
            code=ErrorCode.INVALID_INPUT,
        )
    return instructions


def _validate_allowed_peer_bot_ids(values: list[str] | None) -> list[str] | None:
    if values is None:
        return None
    cleaned = _dedupe_strings(values, limit=MAX_BOTS_PER_USER, label="allowed_peer_bot_ids")
    for peer_id in cleaned:
        if not BOT_ID_PATTERN.fullmatch(peer_id):
            raise OmnigentError(f"Invalid peer bot id {peer_id!r}", code=ErrorCode.INVALID_INPUT)
    return cleaned


def _validate_max_hop_depth(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > 10:
        raise OmnigentError(
            "max_hop_depth must be an integer between 0 and 10",
            code=ErrorCode.INVALID_INPUT,
        )
    return value


def _normalize_memory_path(path: str) -> str:
    if not isinstance(path, str):
        raise OmnigentError("Memory path must be a string", code=ErrorCode.INVALID_INPUT)
    cleaned = path.strip()
    if (
        not cleaned
        or len(cleaned) > _MAX_MEMORY_PATH_CHARS
        or "\x00" in cleaned
        or "\\" in cleaned
        or cleaned.startswith("/")
    ):
        raise OmnigentError(f"Invalid memory path {path!r}", code=ErrorCode.INVALID_INPUT)
    parts = cleaned.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise OmnigentError(f"Invalid memory path {path!r}", code=ErrorCode.INVALID_INPUT)
    return "/".join(parts)


def _cap_text(value: str | None, max_chars: int) -> str | None:
    if value is None or len(value) <= max_chars:
        return value
    return value[:max_chars]


def _default_jarvis_record(now_ts: int) -> BotRecord:
    return BotRecord(
        id=PRIMARY_BOT_ID,
        slug=PRIMARY_BOT_SLUG,
        name="Jarvis",
        title="Chief of Staff",
        avatar_seed="otto",
        instructions=_JARVIS_DEFAULT_INSTRUCTIONS,
        is_primary=True,
        created_at=now_ts,
        updated_at=now_ts,
    )


def _decode_json(raw: bytes | str | memoryview | None, *, max_decoded_bytes: int) -> Any:
    if raw is None:
        return None
    try:
        text = decode(raw, max_decoded_bytes=max_decoded_bytes)
        if text is None:
            return None
        return json.loads(text)
    except (ValueError, TypeError, zstandard.ZstdError):
        return None


def _decode_roster(raw: bytes | str | memoryview | None) -> list[str]:
    parsed = _decode_json(raw, max_decoded_bytes=_MAX_ROSTER_DECODED_BYTES)
    if not isinstance(parsed, dict):
        return []
    raw_order = parsed.get("order")
    if not isinstance(raw_order, list):
        return []
    order: list[str] = []
    seen: set[str] = set()
    for item in raw_order:
        if isinstance(item, str) and BOT_ID_PATTERN.fullmatch(item) and item not in seen:
            seen.add(item)
            order.append(item)
    return order


def _encode_roster(order: list[str]) -> str:
    deduped: list[str] = []
    seen: set[str] = set()
    for bot_id in order:
        if bot_id not in seen:
            seen.add(bot_id)
            deduped.append(bot_id)
    if PRIMARY_BOT_ID in deduped:
        deduped.remove(PRIMARY_BOT_ID)
        deduped.insert(0, PRIMARY_BOT_ID)
    return json.dumps(
        {"order": deduped, "primary_bot_id": PRIMARY_BOT_ID},
        separators=(",", ":"),
    )


def _decode_bot(raw: bytes | str | memoryview | None) -> BotRecord | None:
    parsed = _decode_json(raw, max_decoded_bytes=_MAX_BOT_DECODED_BYTES)
    if not isinstance(parsed, dict):
        return None
    try:
        return BotRecord.model_validate(parsed)
    except ValidationError:
        _logger.warning("Stored bot record is unreadable; ignoring it")
        return None


def _revision_from_entry(
    entry: BotMemoryEntry,
    *,
    reviewer: str | None = None,
    reviewed_at: int | None = None,
) -> BotPlaybookRevision:
    return BotPlaybookRevision(
        version=entry.version,
        content=entry.content,
        description=entry.description,
        inputs=list(entry.inputs),
        steps=list(entry.steps),
        required_tools=list(entry.required_tools),
        success_criteria=list(entry.success_criteria),
        source_refs=list(entry.source_refs),
        confidence=entry.confidence,
        proposed_diff=entry.proposed_diff,
        reviewer=reviewer if reviewer is not None else entry.reviewed_by,
        reviewed_at=reviewed_at if reviewed_at is not None else entry.reviewed_at,
        created_at=entry.updated_at,
    )


def _playbook_diff(old_content: str, new_content: str, *, old_label: str, new_label: str) -> str:
    if old_content == new_content:
        return ""
    lines = difflib.unified_diff(
        old_content.splitlines(),
        new_content.splitlines(),
        fromfile=old_label,
        tofile=new_label,
        lineterm="",
    )
    return "\n".join(lines)


def _persist_memory_entries(
    session: Session,
    pref_uid: str,
    bot_id: str,
    entries: list[BotMemoryEntry],
) -> None:
    ordered = sorted(entries, key=lambda entry: entry.path)
    if ordered:
        upsert_preference_row(
            session,
            user_id=pref_uid,
            key=_memory_key(bot_id),
            value=json.dumps([entry.model_dump() for entry in ordered], separators=(",", ":")),
        )
    else:
        session.execute(
            delete(SqlPreference).where(
                SqlPreference.workspace_id == current_workspace_id(),
                SqlPreference.user_id == pref_uid,
                SqlPreference.key == _memory_key(bot_id),
            )
        )


def _decode_memory_entries(raw: bytes | str | memoryview | None) -> list[BotMemoryEntry]:
    parsed = _decode_json(raw, max_decoded_bytes=_MAX_MEMORY_DECODED_BYTES)
    if not isinstance(parsed, list):
        return []
    entries: list[BotMemoryEntry] = []
    seen: set[str] = set()
    for item in parsed:
        if not isinstance(item, dict):
            continue
        try:
            entry = BotMemoryEntry.model_validate(item)
        except ValidationError:
            continue
        if entry.path not in seen:
            seen.add(entry.path)
            entries.append(entry)
    entries.sort(key=lambda entry: entry.path)
    return entries


def _apply_curated_patch(
    entries: list[str],
    *,
    action: Literal["add", "replace", "remove"],
    content: str | None,
    old_text: str | None,
    char_limit: int,
    store_label: str,
) -> list[str]:
    """Apply an atomic Hermes-style add/replace/remove patch to curated memory entries."""
    next_entries = list(entries)
    if action == "add":
        if not isinstance(content, str) or not content.strip():
            raise OmnigentError(
                "content is required for action='add'", code=ErrorCode.INVALID_INPUT
            )
        next_entries.append(content.strip())
    elif action in ("replace", "remove"):
        if not isinstance(old_text, str) or not old_text.strip():
            raise OmnigentError(
                f"old_text is required for action={action!r}", code=ErrorCode.INVALID_INPUT
            )
        needle = old_text.strip().casefold()
        matches = [idx for idx, item in enumerate(next_entries) if needle in item.casefold()]
        if not matches:
            raise OmnigentError(
                f"{store_label}: no entry matched old_text {old_text.strip()!r}",
                code=ErrorCode.INVALID_INPUT,
            )
        if len(matches) > 1:
            raise OmnigentError(
                f"{store_label}: old_text matched {len(matches)} entries; provide a more specific "
                "substring",
                code=ErrorCode.INVALID_INPUT,
            )
        target_idx = matches[0]
        if action == "remove":
            next_entries.pop(target_idx)
        else:
            if not isinstance(content, str) or not content.strip():
                raise OmnigentError(
                    "content is required for action='replace'", code=ErrorCode.INVALID_INPUT
                )
            next_entries[target_idx] = content.strip()
    else:
        raise OmnigentError(f"Unsupported patch action {action!r}", code=ErrorCode.INVALID_INPUT)

    return validate_curated_entries(
        next_entries,
        char_limit=char_limit,
        store_label=store_label,
    )


def _decode_exchanges(raw: bytes | str | memoryview | None) -> list[BotExchangeRecord]:
    parsed = _decode_json(raw, max_decoded_bytes=_MAX_EXCHANGES_DECODED_BYTES)
    if not isinstance(parsed, list):
        return []
    exchanges: list[BotExchangeRecord] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        try:
            exchanges.append(BotExchangeRecord.model_validate(item))
        except ValidationError:
            continue
    return exchanges


def _decode_handoff_transfers(
    raw: bytes | str | memoryview | None,
) -> list[BotHandoffTransferRecord]:
    parsed = _decode_json(raw, max_decoded_bytes=_MAX_HANDOFFS_DECODED_BYTES)
    if not isinstance(parsed, list):
        return []
    transfers: list[BotHandoffTransferRecord] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        try:
            transfers.append(BotHandoffTransferRecord.model_validate(item))
        except ValidationError:
            continue
    return transfers


def _decode_curated_memory(raw: bytes | str | memoryview | None) -> BotCuratedMemory:
    parsed = _decode_json(raw, max_decoded_bytes=_MAX_CURATED_DECODED_BYTES)
    if not isinstance(parsed, dict):
        return BotCuratedMemory()
    try:
        return BotCuratedMemory.model_validate(parsed)
    except ValidationError:
        _logger.warning("Stored curated bot memory is unreadable; ignoring it")
        return BotCuratedMemory()


def _decode_session_snapshot(raw: bytes | str | memoryview | None) -> BotSessionSnapshot | None:
    parsed = _decode_json(raw, max_decoded_bytes=_MAX_SNAPSHOT_DECODED_BYTES)
    if not isinstance(parsed, dict):
        return None
    try:
        return BotSessionSnapshot.model_validate(parsed)
    except ValidationError:
        _logger.warning("Stored bot session snapshot is unreadable; ignoring it")
        return None


def _encode_curated_memory(curated: BotCuratedMemory) -> str:
    return json.dumps(curated.model_dump(), separators=(",", ":"))


def _read_raw(
    session: Session,
    pref_uid: str,
    key: str,
    *,
    for_update: bool = False,
) -> bytes | str | memoryview | None:
    stmt = select(type_coerce(SqlPreference.value, LargeBinary)).where(
        SqlPreference.workspace_id == current_workspace_id(),
        SqlPreference.user_id == pref_uid,
        SqlPreference.key == key,
    )
    if for_update:
        stmt = stmt.with_for_update()
    return session.scalar(stmt)


def _read_raw_many(
    session: Session,
    pref_uid: str,
    keys: Iterable[str],
    *,
    for_update: bool = False,
) -> dict[str, bytes | str | memoryview]:
    key_list = list(keys)
    if not key_list:
        return {}
    stmt = select(SqlPreference.key, type_coerce(SqlPreference.value, LargeBinary)).where(
        SqlPreference.workspace_id == current_workspace_id(),
        SqlPreference.user_id == pref_uid,
        SqlPreference.key.in_(key_list),
    )
    if for_update:
        stmt = stmt.with_for_update()
    rows = session.execute(stmt).all()
    return dict(rows)  # type: ignore[arg-type]


def _lock_user(session: Session, user_id: str | None, pref_uid: str) -> None:
    # Account checks must always receive the raw user_id (None in single-user mode).
    require_active_account(session, user_id)
    insert_preference_row_if_missing(session, user_id=pref_uid, key=_BOT_LOCK_KEY, value="{}")
    session.get(
        SqlPreference,
        (current_workspace_id(), pref_uid, _BOT_LOCK_KEY),
        with_for_update=True,
    )


def _ensure_jarvis_in_tx(
    session: Session, pref_uid: str, now_ts: int
) -> tuple[BotRecord, list[str]]:
    roster_raw = _read_raw(session, pref_uid, _BOT_ROSTER_KEY, for_update=True)
    roster_parsed = _decode_json(roster_raw, max_decoded_bytes=_MAX_ROSTER_DECODED_BYTES)
    order = _decode_roster(roster_raw)
    jarvis_raw = _read_raw(session, pref_uid, _bot_key(PRIMARY_BOT_ID), for_update=True)
    jarvis = _decode_bot(jarvis_raw)
    if jarvis is None:
        jarvis = _default_jarvis_record(now_ts)
        upsert_preference_row(
            session,
            user_id=pref_uid,
            key=_bot_key(PRIMARY_BOT_ID),
            value=jarvis.model_dump_json(),
        )
    desired_order = [PRIMARY_BOT_ID, *[bid for bid in order if bid != PRIMARY_BOT_ID]]
    roster_valid = (
        isinstance(roster_parsed, dict)
        and roster_parsed.get("primary_bot_id") == PRIMARY_BOT_ID
        and order == desired_order
    )
    if not roster_valid:
        upsert_preference_row(
            session,
            user_id=pref_uid,
            key=_BOT_ROSTER_KEY,
            value=_encode_roster(desired_order),
        )
    return jarvis, desired_order


def _load_bots_in_session(
    session: Session,
    pref_uid: str,
    order: list[str],
    *,
    for_update: bool = False,
) -> list[BotRecord]:
    raw_by_key = _read_raw_many(
        session, pref_uid, [_bot_key(bot_id) for bot_id in order], for_update=for_update
    )
    bots: list[BotRecord] = []
    for bot_id in order:
        bot = _decode_bot(raw_by_key.get(_bot_key(bot_id)))
        if bot is not None:
            bots.append(bot)
    bots.sort(key=lambda b: 0 if b.is_primary or b.id == PRIMARY_BOT_ID else 1)
    return bots


def _find_bot_in_session(
    session: Session,
    pref_uid: str,
    identifier: str,
    *,
    for_update: bool = False,
) -> BotRecord | None:
    if BOT_ID_PATTERN.fullmatch(identifier):
        direct = _decode_bot(
            _read_raw(session, pref_uid, _bot_key(identifier), for_update=for_update)
        )
        if direct is not None:
            return direct
    order = _decode_roster(_read_raw(session, pref_uid, _BOT_ROSTER_KEY, for_update=for_update))
    if not order:
        return None
    for bot in _load_bots_in_session(session, pref_uid, order, for_update=for_update):
        if bot.id == identifier or bot.slug == identifier:
            return bot
    return None


class BotStore:
    """Read and write one user's bots, bot memory, and delegation exchanges.

    ``user_id=None`` is single-user mode and maps to the reserved ``local``
    namespace for ``preferences`` rows while passing raw ``user_id`` to
    :func:`require_active_account`.
    """

    def __init__(self, storage_location: str) -> None:
        """
        :param storage_location: SQLAlchemy database URI of the Omnigent DB,
            e.g. ``"sqlite:///chat.db"``.
        """
        self._engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.bot_store"
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.bot_store", immediate=True
        )

    def ensure_jarvis(self, user_id: str | None) -> BotRecord:
        """Ensure the primary Jarvis bot exists in storage and heads the roster."""
        pref_uid = _pref_user_id(user_id)
        with self._session("ensure_jarvis_read") as session:
            roster_raw = _read_raw(session, pref_uid, _BOT_ROSTER_KEY)
            roster_parsed = _decode_json(roster_raw, max_decoded_bytes=_MAX_ROSTER_DECODED_BYTES)
            order = _decode_roster(roster_raw)
            jarvis = _decode_bot(_read_raw(session, pref_uid, _bot_key(PRIMARY_BOT_ID)))
        if (
            jarvis is not None
            and isinstance(roster_parsed, dict)
            and roster_parsed.get("primary_bot_id") == PRIMARY_BOT_ID
            and bool(order)
            and order[0] == PRIMARY_BOT_ID
        ):
            return jarvis

        now_ts = int(time.time())

        def write(session: Session) -> BotRecord:
            _lock_user(session, user_id, pref_uid)
            record, _ = _ensure_jarvis_in_tx(session, pref_uid, now_ts)
            return record

        return run_write_transaction(self._session_immediate, "ensure_jarvis", write)

    def list_bots(self, user_id: str | None) -> list[BotRecord]:
        """Return the user's bots in roster order with Jarvis first (ensures Jarvis)."""
        self.ensure_jarvis(user_id)
        return self.list_bots_readonly(user_id)

    def list_bots_readonly(self, user_id: str | None) -> list[BotRecord]:
        """Return stored bots in roster order without performing any writes."""
        pref_uid = _pref_user_id(user_id)
        with self._session("list_bots_readonly") as session:
            order = _decode_roster(_read_raw(session, pref_uid, _BOT_ROSTER_KEY))
            if not order:
                jarvis = _decode_bot(_read_raw(session, pref_uid, _bot_key(PRIMARY_BOT_ID)))
                return [jarvis] if jarvis is not None else []
            return _load_bots_in_session(session, pref_uid, order)

    def get_bot(self, user_id: str | None, bot_id: str) -> BotRecord | None:
        """Look up a bot by exact ``id`` or ``slug`` (ensuring Jarvis when requested)."""
        if bot_id in (PRIMARY_BOT_ID, PRIMARY_BOT_SLUG):
            return self.ensure_jarvis(user_id)
        return self.get_bot_readonly(user_id, bot_id)

    def get_bot_readonly(self, user_id: str | None, bot_id: str) -> BotRecord | None:
        """Look up a bot by exact ``id`` or ``slug`` without performing any writes."""
        pref_uid = _pref_user_id(user_id)
        with self._session("get_bot_readonly") as session:
            return _find_bot_in_session(session, pref_uid, bot_id)

    def create_bot(
        self,
        user_id: str | None,
        *,
        slug: str,
        name: str,
        title: str = "",
        avatar_seed: str = "orbit",
        instructions: str = "",
        default_agent_id: str | None = None,
        default_harness: str | None = None,
        default_model: str | None = None,
        default_reasoning_effort: str | None = None,
        execution_mode: Literal["local", "auto", "cloud"] = "local",
        default_host_id: str | None = None,
        default_host_type: Literal["external", "managed"] = "external",
        default_sandbox_provider: str | None = None,
        default_workspace: str | None = None,
        home_session_id: str | None = None,
        thread_session_ids: list[str] | None = None,
        linked_project_ids: list[str] | None = None,
        allowed_peer_bot_ids: list[str] | None = None,
        max_hop_depth: int = 2,
        use_shared_profile: bool = True,
        playbook_write_approval: bool = True,
        budget: BotBudgetConfig | None = None,
        created_by_bot_id: str | None = None,
    ) -> BotRecord:
        """Create a new specialist bot enforcing slug uniqueness and the per-user cap."""
        cleaned_slug = _validate_slug(slug)
        cleaned_name = _validate_name(name)
        cleaned_title = _validate_title(title)
        cleaned_instructions = _validate_instructions(instructions)
        cleaned_avatar = (avatar_seed.strip() if isinstance(avatar_seed, str) else "") or "orbit"
        cleaned_threads = _dedupe_strings(
            thread_session_ids or [], limit=MAX_THREAD_SESSION_IDS, label="thread_session_ids"
        )
        cleaned_projects = _dedupe_strings(
            linked_project_ids or [], limit=MAX_LINKED_PROJECT_IDS, label="linked_project_ids"
        )
        cleaned_peers = _validate_allowed_peer_bot_ids(allowed_peer_bot_ids)
        cleaned_hop_depth = _validate_max_hop_depth(max_hop_depth)
        if execution_mode not in ("local", "auto", "cloud"):
            raise OmnigentError(
                f"Invalid execution_mode {execution_mode!r}", code=ErrorCode.INVALID_INPUT
            )
        if default_host_type not in ("external", "managed"):
            raise OmnigentError(
                f"Invalid default_host_type {default_host_type!r}", code=ErrorCode.INVALID_INPUT
            )
        if created_by_bot_id is not None and not BOT_ID_PATTERN.fullmatch(created_by_bot_id):
            raise OmnigentError(
                f"Invalid created_by_bot_id {created_by_bot_id!r}", code=ErrorCode.INVALID_INPUT
            )

        pref_uid = _pref_user_id(user_id)
        now_ts = int(time.time())
        bot_id = f"bot_{uuid.uuid4().hex}"
        try:
            record = BotRecord(
                id=bot_id,
                slug=cleaned_slug,
                name=cleaned_name,
                title=cleaned_title,
                avatar_seed=cleaned_avatar,
                instructions=cleaned_instructions,
                is_primary=False,
                default_agent_id=default_agent_id,
                default_harness=default_harness,
                default_model=default_model,
                default_reasoning_effort=default_reasoning_effort,
                execution_mode=execution_mode,
                default_host_id=default_host_id,
                default_host_type=default_host_type,
                default_sandbox_provider=default_sandbox_provider,
                default_workspace=default_workspace,
                home_session_id=home_session_id,
                thread_session_ids=cleaned_threads,
                linked_project_ids=cleaned_projects,
                allowed_peer_bot_ids=cleaned_peers,
                max_hop_depth=cleaned_hop_depth,
                use_shared_profile=bool(use_shared_profile),
                playbook_write_approval=bool(playbook_write_approval),
                budget=budget if budget is not None else BotBudgetConfig(),
                created_by_bot_id=created_by_bot_id,
                created_at=now_ts,
                updated_at=now_ts,
            )
        except ValidationError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc

        def write(session: Session) -> BotRecord:
            _lock_user(session, user_id, pref_uid)
            _, order = _ensure_jarvis_in_tx(session, pref_uid, now_ts)
            existing = _load_bots_in_session(session, pref_uid, order, for_update=True)
            if len(existing) >= MAX_BOTS_PER_USER:
                raise OmnigentError(
                    f"Cannot create more than {MAX_BOTS_PER_USER} bots per user",
                    code=ErrorCode.INVALID_INPUT,
                )
            if any(b.slug == cleaned_slug for b in existing):
                raise OmnigentError(
                    f"A bot with slug {cleaned_slug!r} already exists",
                    code=ErrorCode.ALREADY_EXISTS,
                )
            upsert_preference_row(
                session,
                user_id=pref_uid,
                key=_bot_key(record.id),
                value=record.model_dump_json(),
            )
            upsert_preference_row(
                session,
                user_id=pref_uid,
                key=_BOT_ROSTER_KEY,
                value=_encode_roster([*order, record.id]),
            )
            return record

        return run_write_transaction(self._session_immediate, "create_bot", write)

    def update_bot(self, user_id: str | None, bot_id: str, **updates: Any) -> BotRecord:
        """Update mutable fields on an existing bot identified by ``id`` or ``slug``."""
        if not updates:
            existing = self.get_bot(user_id, bot_id)
            if existing is None:
                raise OmnigentError(f"Bot {bot_id!r} not found", code=ErrorCode.NOT_FOUND)
            return existing

        bad_fields = sorted(set(updates) - _UPDATABLE_BOT_FIELDS)
        if bad_fields:
            immutable = sorted(set(bad_fields) & _IMMUTABLE_BOT_FIELDS)
            if immutable:
                raise OmnigentError(
                    f"Cannot modify immutable bot fields: {', '.join(immutable)}",
                    code=ErrorCode.INVALID_INPUT,
                )
            raise OmnigentError(
                f"Unknown bot fields: {', '.join(bad_fields)}",
                code=ErrorCode.INVALID_INPUT,
            )

        sanitized: dict[str, Any] = dict(updates)
        if "slug" in sanitized:
            sanitized["slug"] = _validate_slug(sanitized["slug"])
        if "name" in sanitized:
            sanitized["name"] = _validate_name(sanitized["name"])
        if "title" in sanitized:
            sanitized["title"] = _validate_title(sanitized["title"])
        if "avatar_seed" in sanitized:
            raw_seed = sanitized["avatar_seed"]
            sanitized["avatar_seed"] = (
                raw_seed.strip() if isinstance(raw_seed, str) else ""
            ) or "orbit"
        if "instructions" in sanitized:
            sanitized["instructions"] = _validate_instructions(sanitized["instructions"])
        if "thread_session_ids" in sanitized:
            sanitized["thread_session_ids"] = _dedupe_strings(
                sanitized["thread_session_ids"],
                limit=MAX_THREAD_SESSION_IDS,
                label="thread_session_ids",
            )
        if "linked_project_ids" in sanitized:
            sanitized["linked_project_ids"] = _dedupe_strings(
                sanitized["linked_project_ids"],
                limit=MAX_LINKED_PROJECT_IDS,
                label="linked_project_ids",
            )
        if "allowed_peer_bot_ids" in sanitized:
            sanitized["allowed_peer_bot_ids"] = _validate_allowed_peer_bot_ids(
                sanitized["allowed_peer_bot_ids"]
            )
        if "max_hop_depth" in sanitized:
            sanitized["max_hop_depth"] = _validate_max_hop_depth(sanitized["max_hop_depth"])
        if "budget" in sanitized:
            raw_budget = sanitized["budget"]
            try:
                sanitized["budget"] = (
                    raw_budget
                    if isinstance(raw_budget, BotBudgetConfig)
                    else BotBudgetConfig.model_validate(raw_budget)
                )
            except ValidationError as exc:
                raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc

        pref_uid = _pref_user_id(user_id)
        now_ts = int(time.time())

        def write(session: Session) -> BotRecord:
            _lock_user(session, user_id, pref_uid)
            _, order = _ensure_jarvis_in_tx(session, pref_uid, now_ts)
            all_bots = _load_bots_in_session(session, pref_uid, order, for_update=True)
            target = next((b for b in all_bots if b.id == bot_id or b.slug == bot_id), None)
            if target is None:
                raise OmnigentError(f"Bot {bot_id!r} not found", code=ErrorCode.NOT_FOUND)
            if target.is_primary and "slug" in sanitized and sanitized["slug"] != PRIMARY_BOT_SLUG:
                raise OmnigentError(
                    "The primary bot's slug cannot be changed",
                    code=ErrorCode.INVALID_INPUT,
                )
            if "slug" in sanitized and any(
                b.id != target.id and b.slug == sanitized["slug"] for b in all_bots
            ):
                raise OmnigentError(
                    f"A bot with slug {sanitized['slug']!r} already exists",
                    code=ErrorCode.ALREADY_EXISTS,
                )
            merged = target.model_dump()
            merged.update(sanitized)
            merged["updated_at"] = now_ts
            try:
                updated = BotRecord.model_validate(merged)
            except ValidationError as exc:
                raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
            upsert_preference_row(
                session,
                user_id=pref_uid,
                key=_bot_key(updated.id),
                value=updated.model_dump_json(),
            )
            return updated

        return run_write_transaction(self._session_immediate, "update_bot", write)

    def delete_bot(self, user_id: str | None, bot_id: str) -> None:
        """Delete a specialist bot, its memory row, and its roster entry atomically."""
        if bot_id in (PRIMARY_BOT_ID, PRIMARY_BOT_SLUG):
            raise OmnigentError("The primary bot cannot be deleted", code=ErrorCode.INVALID_INPUT)
        pref_uid = _pref_user_id(user_id)

        def write(session: Session) -> None:
            _lock_user(session, user_id, pref_uid)
            roster_raw = _read_raw(session, pref_uid, _BOT_ROSTER_KEY, for_update=True)
            order = _decode_roster(roster_raw)
            target = _find_bot_in_session(session, pref_uid, bot_id, for_update=True)
            if target is None:
                raise OmnigentError(f"Bot {bot_id!r} not found", code=ErrorCode.NOT_FOUND)
            if target.is_primary or target.id == PRIMARY_BOT_ID:
                raise OmnigentError(
                    "The primary bot cannot be deleted", code=ErrorCode.INVALID_INPUT
                )
            keys_to_delete = [
                _bot_key(target.id),
                _memory_key(target.id),
                _core_key(target.id),
                _dream_runs_key(target.id),
            ]
            if target.home_session_id:
                keys_to_delete.append(_snapshot_key(target.home_session_id))
            for sid in target.thread_session_ids:
                keys_to_delete.append(_snapshot_key(sid))
            session.execute(
                delete(SqlPreference).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == pref_uid,
                    SqlPreference.key.in_(keys_to_delete),
                )
            )
            new_order = [bid for bid in order if bid != target.id]
            upsert_preference_row(
                session,
                user_id=pref_uid,
                key=_BOT_ROSTER_KEY,
                value=_encode_roster(new_order),
            )

        run_write_transaction(self._session_immediate, "delete_bot", write)

    def get_shared_profile(self, user_id: str | None) -> BotCuratedMemory:
        """Return the user's shared cross-bot profile memory."""
        return self.get_shared_profile_readonly(user_id)

    def get_shared_profile_readonly(self, user_id: str | None) -> BotCuratedMemory:
        """Return the user's shared cross-bot profile memory without performing any writes."""
        pref_uid = _pref_user_id(user_id)
        with self._session("get_bot_shared_profile_readonly") as session:
            return _decode_curated_memory(_read_raw(session, pref_uid, _BOT_SHARED_PROFILE_KEY))

    def put_shared_profile(self, user_id: str | None, entries: list[str]) -> BotCuratedMemory:
        """Validate and replace the user's shared cross-bot profile entries."""
        cleaned = validate_curated_entries(
            entries,
            char_limit=SHARED_PROFILE_CHAR_LIMIT,
            store_label="Shared profile",
        )
        pref_uid = _pref_user_id(user_id)
        updated = BotCuratedMemory(entries=cleaned, updated_at=int(time.time()))

        def write(session: Session) -> BotCuratedMemory:
            _lock_user(session, user_id, pref_uid)
            if cleaned:
                upsert_preference_row(
                    session,
                    user_id=pref_uid,
                    key=_BOT_SHARED_PROFILE_KEY,
                    value=_encode_curated_memory(updated),
                )
            else:
                session.execute(
                    delete(SqlPreference).where(
                        SqlPreference.workspace_id == current_workspace_id(),
                        SqlPreference.user_id == pref_uid,
                        SqlPreference.key == _BOT_SHARED_PROFILE_KEY,
                    )
                )
            return updated

        return run_write_transaction(self._session_immediate, "put_bot_shared_profile", write)

    def get_core_memory(self, user_id: str | None, bot_id: str) -> BotCuratedMemory:
        """Return curated core memory for ``bot_id``."""
        bot = self.get_bot(user_id, bot_id)
        if bot is None:
            return BotCuratedMemory()
        return self.get_core_memory_readonly(user_id, bot.id)

    def get_core_memory_readonly(self, user_id: str | None, bot_id: str) -> BotCuratedMemory:
        """Return curated core memory for ``bot_id`` without performing any writes."""
        pref_uid = _pref_user_id(user_id)
        with self._session("get_bot_core_memory_readonly") as session:
            target = _find_bot_in_session(session, pref_uid, bot_id)
            resolved_id = target.id if target is not None else bot_id
            if not BOT_ID_PATTERN.fullmatch(resolved_id):
                return BotCuratedMemory()
            return _decode_curated_memory(_read_raw(session, pref_uid, _core_key(resolved_id)))

    def put_core_memory(
        self,
        user_id: str | None,
        bot_id: str,
        entries: list[str],
    ) -> BotCuratedMemory:
        """Validate and replace curated core memory entries for ``bot_id``."""
        cleaned = validate_curated_entries(
            entries,
            char_limit=BOT_CORE_CHAR_LIMIT,
            store_label="Core memory",
        )
        pref_uid = _pref_user_id(user_id)
        now_ts = int(time.time())
        updated = BotCuratedMemory(entries=cleaned, updated_at=now_ts)

        def write(session: Session) -> BotCuratedMemory:
            _lock_user(session, user_id, pref_uid)
            if bot_id in (PRIMARY_BOT_ID, PRIMARY_BOT_SLUG):
                target, _ = _ensure_jarvis_in_tx(session, pref_uid, now_ts)
            else:
                target = _find_bot_in_session(session, pref_uid, bot_id, for_update=True)
            if target is None:
                raise OmnigentError(f"Bot {bot_id!r} not found", code=ErrorCode.NOT_FOUND)
            if cleaned:
                upsert_preference_row(
                    session,
                    user_id=pref_uid,
                    key=_core_key(target.id),
                    value=_encode_curated_memory(updated),
                )
            else:
                session.execute(
                    delete(SqlPreference).where(
                        SqlPreference.workspace_id == current_workspace_id(),
                        SqlPreference.user_id == pref_uid,
                        SqlPreference.key == _core_key(target.id),
                    )
                )
            return updated

        return run_write_transaction(self._session_immediate, "put_bot_core_memory", write)

    def get_session_snapshot_readonly(
        self, user_id: str | None, session_id: str
    ) -> BotSessionSnapshot | None:
        """Return the frozen prompt snapshot for ``session_id``, if any."""
        if not session_id or not isinstance(session_id, str):
            return None
        key = _snapshot_key(session_id.strip())
        if len(key) > 128:
            return None
        pref_uid = _pref_user_id(user_id)
        with self._session("get_bot_session_snapshot_readonly") as session:
            return _decode_session_snapshot(_read_raw(session, pref_uid, key))

    def save_session_snapshot(
        self, user_id: str | None, snapshot: BotSessionSnapshot
    ) -> BotSessionSnapshot:
        """Persist or replace the frozen prompt snapshot for ``snapshot.session_id``."""
        key = _snapshot_key(snapshot.session_id.strip())
        if len(key) > 128:
            raise OmnigentError(
                "Session ID exceeds snapshot key limit", code=ErrorCode.INVALID_INPUT
            )
        pref_uid = _pref_user_id(user_id)
        payload = json.dumps(snapshot.model_dump(), separators=(",", ":"))

        def write(session: Session) -> BotSessionSnapshot:
            _lock_user(session, user_id, pref_uid)
            upsert_preference_row(session, user_id=pref_uid, key=key, value=payload)
            return snapshot

        return run_write_transaction(self._session_immediate, "save_bot_session_snapshot", write)

    def delete_session_snapshot(self, user_id: str | None, session_id: str) -> bool:
        """Delete the frozen prompt snapshot for ``session_id``; return ``True`` if deleted."""
        if not session_id or not isinstance(session_id, str):
            return False
        key = _snapshot_key(session_id.strip())
        if len(key) > 128:
            return False
        pref_uid = _pref_user_id(user_id)

        def write(session: Session) -> bool:
            _lock_user(session, user_id, pref_uid)
            result = session.execute(
                delete(SqlPreference).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == pref_uid,
                    SqlPreference.key == key,
                )
            )
            return bool(getattr(result, "rowcount", 0))

        return run_write_transaction(self._session_immediate, "delete_bot_session_snapshot", write)

    def list_memory(self, user_id: str | None, bot_id: str) -> list[BotMemoryEntry]:
        """Return memory entries for ``bot_id`` sorted by path."""
        bot = self.get_bot(user_id, bot_id)
        if bot is None:
            return []
        return self.list_memory_readonly(user_id, bot.id)

    def list_memory_readonly(self, user_id: str | None, bot_id: str) -> list[BotMemoryEntry]:
        """Return memory entries for ``bot_id`` sorted by path without any writes."""
        pref_uid = _pref_user_id(user_id)
        with self._session("list_bot_memory_readonly") as session:
            target = _find_bot_in_session(session, pref_uid, bot_id)
            resolved_id = target.id if target is not None else bot_id
            if not BOT_ID_PATTERN.fullmatch(resolved_id):
                return []
            return _decode_memory_entries(_read_raw(session, pref_uid, _memory_key(resolved_id)))

    def put_memory(
        self,
        user_id: str | None,
        bot_id: str,
        path: str,
        content: str,
        description: str = "",
        *,
        kind: Literal["topic", "fact", "playbook", "working"] | None = None,
        status: Literal["active", "staged", "archived"] | None = None,
        source_kind: Literal["user", "bot", "capture", "dream"] | None = None,
        source_session_id: str | None = None,
        confidence: float | None = None,
        pinned: bool | None = None,
        last_verified_at: int | None = None,
        expires_at: int | None = None,
        version: int | None = None,
        base_version: int | None = None,
        target_path: str | None = None,
        goal: str | None = None,
        goal_signature: str | None = None,
        fingerprint: str | None = None,
        inputs: list[str] | None = None,
        steps: list[str] | None = None,
        required_tools: list[str] | None = None,
        success_criteria: list[str] | None = None,
        source_refs: list[BotPlaybookSourceRef] | None = None,
        proposed_diff: str | None = None,
    ) -> BotMemoryEntry:
        """Create or replace one memory entry or playbook for ``bot_id``."""
        norm_path = _normalize_memory_path(path)
        if not isinstance(content, str):
            raise OmnigentError("Memory content must be a string", code=ErrorCode.INVALID_INPUT)
        if len(content.encode("utf-8")) > MAX_MEMORY_CONTENT_BYTES:
            raise OmnigentError(
                f"Memory content cannot exceed {MAX_MEMORY_CONTENT_BYTES} UTF-8 bytes",
                code=ErrorCode.INVALID_INPUT,
            )
        inferred_kind: Literal["topic", "fact", "playbook", "working"] = (
            kind
            if kind is not None
            else ("playbook" if norm_path.startswith("playbooks/") else "topic")
        )
        cleaned_content = (
            validate_playbook_template(content)
            if inferred_kind == "playbook"
            else validate_memory_text(content, field_name="content")
        )
        if not isinstance(description, str):
            raise OmnigentError(
                "Memory description must be a string", code=ErrorCode.INVALID_INPUT
            )
        cleaned_desc = validate_memory_text(
            description.strip(),
            field_name="description",
            allow_empty=True,
        )
        if len(cleaned_desc) > _MAX_MEMORY_DESCRIPTION_CHARS:
            raise OmnigentError(
                f"Memory description cannot exceed {_MAX_MEMORY_DESCRIPTION_CHARS} characters",
                code=ErrorCode.INVALID_INPUT,
            )

        pref_uid = _pref_user_id(user_id)
        now_ts = int(time.time())

        def write(session: Session) -> BotMemoryEntry:
            _lock_user(session, user_id, pref_uid)
            if bot_id in (PRIMARY_BOT_ID, PRIMARY_BOT_SLUG):
                target, _ = _ensure_jarvis_in_tx(session, pref_uid, now_ts)
            else:
                target = _find_bot_in_session(session, pref_uid, bot_id, for_update=True)
            if target is None:
                raise OmnigentError(f"Bot {bot_id!r} not found", code=ErrorCode.NOT_FOUND)
            entries = _decode_memory_entries(
                _read_raw(session, pref_uid, _memory_key(target.id), for_update=True)
            )
            by_path = {entry.path: entry for entry in entries}
            existing = by_path.get(norm_path)
            if existing is None and len(by_path) >= MAX_MEMORY_ENTRIES_PER_BOT:
                raise OmnigentError(
                    f"Bot memory cannot exceed {MAX_MEMORY_ENTRIES_PER_BOT} entries",
                    code=ErrorCode.INVALID_INPUT,
                )
            resolved_kind = (
                kind
                if kind is not None
                else (existing.kind if existing is not None else inferred_kind)
            )
            if resolved_kind == "playbook":
                validate_playbook_template(cleaned_content)
            prev_content = (
                existing.content
                if existing is not None and existing.content != cleaned_content
                else (existing.prev_content if existing is not None else None)
            )
            updates: dict[str, Any] = {
                "description": cleaned_desc,
                "content": cleaned_content,
                "updated_at": now_ts,
                "kind": resolved_kind,
                "status": (
                    status if status is not None else (existing.status if existing else "active")
                ),
                "source_kind": (
                    source_kind
                    if source_kind is not None
                    else (existing.source_kind if existing else "bot")
                ),
                "source_session_id": (
                    source_session_id
                    if source_session_id is not None
                    else (existing.source_session_id if existing else None)
                ),
                "confidence": (
                    confidence
                    if confidence is not None
                    else (existing.confidence if existing else 1.0)
                ),
                "pinned": pinned
                if pinned is not None
                else (existing.pinned if existing else False),
                "last_verified_at": (
                    last_verified_at
                    if last_verified_at is not None
                    else (existing.last_verified_at if existing else None)
                ),
                "expires_at": (
                    expires_at
                    if expires_at is not None
                    else (existing.expires_at if existing else None)
                ),
                "prev_content": prev_content,
            }
            optional_updates: dict[str, Any] = {
                "version": version,
                "base_version": base_version,
                "target_path": target_path,
                "goal": goal,
                "goal_signature": goal_signature,
                "fingerprint": fingerprint,
                "inputs": inputs,
                "steps": steps,
                "required_tools": required_tools,
                "success_criteria": success_criteria,
                "source_refs": source_refs,
                "proposed_diff": proposed_diff,
            }
            updates.update(
                {key: value for key, value in optional_updates.items() if value is not None}
            )
            new_entry = (
                existing.model_copy(update=updates)
                if existing is not None
                else BotMemoryEntry(path=norm_path, **updates)
            )
            by_path[norm_path] = new_entry
            _persist_memory_entries(session, pref_uid, target.id, list(by_path.values()))
            return new_entry

        return run_write_transaction(self._session_immediate, "put_bot_memory", write)

    def patch_shared_profile(
        self,
        user_id: str | None,
        *,
        action: Literal["add", "replace", "remove"],
        content: str | None = None,
        old_text: str | None = None,
    ) -> BotCuratedMemory:
        """Atomically add, replace, or remove one entry in the shared cross-bot profile."""
        pref_uid = _pref_user_id(user_id)
        now_ts = int(time.time())

        def write(session: Session) -> BotCuratedMemory:
            _lock_user(session, user_id, pref_uid)
            current = _decode_curated_memory(
                _read_raw(session, pref_uid, _BOT_SHARED_PROFILE_KEY, for_update=True)
            )
            next_entries = _apply_curated_patch(
                current.entries,
                action=action,
                content=content,
                old_text=old_text,
                char_limit=SHARED_PROFILE_CHAR_LIMIT,
                store_label="Shared profile",
            )
            updated = BotCuratedMemory(entries=next_entries, updated_at=now_ts)
            if next_entries:
                upsert_preference_row(
                    session,
                    user_id=pref_uid,
                    key=_BOT_SHARED_PROFILE_KEY,
                    value=_encode_curated_memory(updated),
                )
            else:
                session.execute(
                    delete(SqlPreference).where(
                        SqlPreference.workspace_id == current_workspace_id(),
                        SqlPreference.user_id == pref_uid,
                        SqlPreference.key == _BOT_SHARED_PROFILE_KEY,
                    )
                )
            return updated

        return run_write_transaction(self._session_immediate, "patch_bot_shared_profile", write)

    def patch_core_memory(
        self,
        user_id: str | None,
        bot_id: str,
        *,
        action: Literal["add", "replace", "remove"],
        content: str | None = None,
        old_text: str | None = None,
    ) -> BotCuratedMemory:
        """Atomically add, replace, or remove one entry in ``bot_id``'s core memory."""
        pref_uid = _pref_user_id(user_id)
        now_ts = int(time.time())

        def write(session: Session) -> BotCuratedMemory:
            _lock_user(session, user_id, pref_uid)
            if bot_id in (PRIMARY_BOT_ID, PRIMARY_BOT_SLUG):
                target, _ = _ensure_jarvis_in_tx(session, pref_uid, now_ts)
            else:
                target = _find_bot_in_session(session, pref_uid, bot_id, for_update=True)
            if target is None:
                raise OmnigentError(f"Bot {bot_id!r} not found", code=ErrorCode.NOT_FOUND)
            current = _decode_curated_memory(
                _read_raw(session, pref_uid, _core_key(target.id), for_update=True)
            )
            next_entries = _apply_curated_patch(
                current.entries,
                action=action,
                content=content,
                old_text=old_text,
                char_limit=BOT_CORE_CHAR_LIMIT,
                store_label="Core memory",
            )
            updated = BotCuratedMemory(entries=next_entries, updated_at=now_ts)
            if next_entries:
                upsert_preference_row(
                    session,
                    user_id=pref_uid,
                    key=_core_key(target.id),
                    value=_encode_curated_memory(updated),
                )
            else:
                session.execute(
                    delete(SqlPreference).where(
                        SqlPreference.workspace_id == current_workspace_id(),
                        SqlPreference.user_id == pref_uid,
                        SqlPreference.key == _core_key(target.id),
                    )
                )
            return updated

        return run_write_transaction(self._session_immediate, "patch_bot_core_memory", write)

    def patch_memory(
        self,
        user_id: str | None,
        bot_id: str,
        *,
        path: str,
        action: Literal["add", "replace", "remove"],
        content: str | None = None,
        old_text: str | None = None,
        description: str | None = None,
        kind: Literal["topic", "fact", "playbook", "working"] | None = None,
        status: Literal["active", "staged", "archived"] | None = None,
        source_kind: Literal["user", "bot", "capture", "dream"] | None = None,
        source_session_id: str | None = None,
    ) -> BotMemoryEntry | None:
        """Atomically patch one topic/playbook memory entry by path (returns None if removed)."""
        norm_path = _normalize_memory_path(path)
        pref_uid = _pref_user_id(user_id)
        now_ts = int(time.time())

        def write(session: Session) -> BotMemoryEntry | None:
            _lock_user(session, user_id, pref_uid)
            if bot_id in (PRIMARY_BOT_ID, PRIMARY_BOT_SLUG):
                target, _ = _ensure_jarvis_in_tx(session, pref_uid, now_ts)
            else:
                target = _find_bot_in_session(session, pref_uid, bot_id, for_update=True)
            if target is None:
                raise OmnigentError(f"Bot {bot_id!r} not found", code=ErrorCode.NOT_FOUND)
            entries = _decode_memory_entries(
                _read_raw(session, pref_uid, _memory_key(target.id), for_update=True)
            )
            by_path = {entry.path: entry for entry in entries}
            existing = by_path.get(norm_path)

            if action == "add":
                if not isinstance(content, str) or not content.strip():
                    raise OmnigentError(
                        "content is required for action='add'", code=ErrorCode.INVALID_INPUT
                    )
                addition = validate_memory_text(content, field_name="content")
                next_content = (
                    f"{existing.content.rstrip()}\n\n{addition}" if existing else addition
                )
            elif action == "replace":
                if not isinstance(content, str) or not content.strip():
                    raise OmnigentError(
                        "content is required for action='replace'", code=ErrorCode.INVALID_INPUT
                    )
                replacement = validate_memory_text(content, field_name="content")
                if old_text is not None and old_text.strip():
                    if existing is None:
                        raise OmnigentError(
                            f"Memory entry {norm_path!r} not found", code=ErrorCode.NOT_FOUND
                        )
                    needle = old_text.strip()
                    count = existing.content.count(needle)
                    if count == 0:
                        raise OmnigentError(
                            f"old_text was not found in {norm_path!r}",
                            code=ErrorCode.INVALID_INPUT,
                        )
                    if count > 1:
                        raise OmnigentError(
                            f"old_text matched {count} times in {norm_path!r}; pass a more "
                            "specific substring",
                            code=ErrorCode.INVALID_INPUT,
                        )
                    next_content = existing.content.replace(needle, replacement, 1)
                else:
                    next_content = replacement
            elif action == "remove":
                if existing is None:
                    raise OmnigentError(
                        f"Memory entry {norm_path!r} not found", code=ErrorCode.NOT_FOUND
                    )
                if old_text is not None and old_text.strip():
                    needle = old_text.strip()
                    count = existing.content.count(needle)
                    if count == 0:
                        raise OmnigentError(
                            f"old_text was not found in {norm_path!r}",
                            code=ErrorCode.INVALID_INPUT,
                        )
                    if count > 1:
                        raise OmnigentError(
                            f"old_text matched {count} times in {norm_path!r}; pass a more "
                            "specific substring",
                            code=ErrorCode.INVALID_INPUT,
                        )
                    next_content = existing.content.replace(needle, "", 1).strip()
                else:
                    next_content = ""
                if not next_content:
                    del by_path[norm_path]
                    remaining = [by_path[p] for p in sorted(by_path)]
                    if remaining:
                        upsert_preference_row(
                            session,
                            user_id=pref_uid,
                            key=_memory_key(target.id),
                            value=json.dumps(
                                [entry.model_dump() for entry in remaining],
                                separators=(",", ":"),
                            ),
                        )
                    else:
                        session.execute(
                            delete(SqlPreference).where(
                                SqlPreference.workspace_id == current_workspace_id(),
                                SqlPreference.user_id == pref_uid,
                                SqlPreference.key == _memory_key(target.id),
                            )
                        )
                    return None
            else:
                raise OmnigentError(
                    f"Unsupported patch action {action!r}", code=ErrorCode.INVALID_INPUT
                )

            cleaned_content = validate_memory_text(next_content, field_name="content")
            if len(cleaned_content.encode("utf-8")) > MAX_MEMORY_CONTENT_BYTES:
                raise OmnigentError(
                    f"Memory content cannot exceed {MAX_MEMORY_CONTENT_BYTES} UTF-8 bytes",
                    code=ErrorCode.INVALID_INPUT,
                )
            raw_desc = (
                description.strip()
                if description is not None
                else (existing.description if existing is not None else "")
            )
            cleaned_desc = validate_memory_text(
                raw_desc, field_name="description", allow_empty=True
            )
            if len(cleaned_desc) > _MAX_MEMORY_DESCRIPTION_CHARS:
                raise OmnigentError(
                    f"Memory description cannot exceed {_MAX_MEMORY_DESCRIPTION_CHARS} characters",
                    code=ErrorCode.INVALID_INPUT,
                )
            if norm_path not in by_path and len(by_path) >= MAX_MEMORY_ENTRIES_PER_BOT:
                raise OmnigentError(
                    f"Bot memory cannot exceed {MAX_MEMORY_ENTRIES_PER_BOT} entries",
                    code=ErrorCode.INVALID_INPUT,
                )
            resolved_kind: Literal["topic", "fact", "playbook", "working"] = (
                kind
                if kind is not None
                else (
                    existing.kind
                    if existing is not None
                    else ("playbook" if norm_path.startswith("playbooks/") else "topic")
                )
            )
            if resolved_kind == "playbook":
                validate_playbook_template(cleaned_content)
            prev_content = (
                existing.content
                if existing is not None and existing.content != cleaned_content
                else (existing.prev_content if existing is not None else None)
            )
            updates: dict[str, Any] = {
                "description": cleaned_desc,
                "content": cleaned_content,
                "updated_at": now_ts,
                "kind": resolved_kind,
                "status": (
                    status if status is not None else (existing.status if existing else "active")
                ),
                "source_kind": (
                    source_kind
                    if source_kind is not None
                    else (existing.source_kind if existing else "bot")
                ),
                "source_session_id": (
                    source_session_id
                    if source_session_id is not None
                    else (existing.source_session_id if existing else None)
                ),
                "confidence": existing.confidence if existing else 1.0,
                "pinned": existing.pinned if existing else False,
                "last_verified_at": existing.last_verified_at if existing else None,
                "expires_at": existing.expires_at if existing else None,
                "prev_content": prev_content,
            }
            updated_entry = (
                existing.model_copy(update=updates)
                if existing is not None
                else BotMemoryEntry(path=norm_path, **updates)
            )
            by_path[norm_path] = updated_entry
            _persist_memory_entries(session, pref_uid, target.id, list(by_path.values()))
            return updated_entry

        return run_write_transaction(self._session_immediate, "patch_bot_memory", write)

    def set_memory_status(
        self,
        user_id: str | None,
        bot_id: str,
        path: str,
        status: Literal["active", "staged", "archived"],
    ) -> BotMemoryEntry:
        """Transition a memory entry or playbook between active, staged, and archived."""
        norm_path = _normalize_memory_path(path)
        pref_uid = _pref_user_id(user_id)
        now_ts = int(time.time())

        def write(session: Session) -> BotMemoryEntry:
            _lock_user(session, user_id, pref_uid)
            target = _find_bot_in_session(session, pref_uid, bot_id, for_update=True)
            if target is None:
                raise OmnigentError(f"Bot {bot_id!r} not found", code=ErrorCode.NOT_FOUND)
            entries = _decode_memory_entries(
                _read_raw(session, pref_uid, _memory_key(target.id), for_update=True)
            )
            by_path = {entry.path: entry for entry in entries}
            existing = by_path.get(norm_path)
            if existing is None:
                raise OmnigentError(
                    f"Memory entry {norm_path!r} not found", code=ErrorCode.NOT_FOUND
                )
            updated = existing.model_copy(update={"status": status, "updated_at": now_ts})
            by_path[norm_path] = updated
            ordered = [by_path[p] for p in sorted(by_path)]
            upsert_preference_row(
                session,
                user_id=pref_uid,
                key=_memory_key(target.id),
                value=json.dumps([entry.model_dump() for entry in ordered], separators=(",", ":")),
            )
            return updated

        return run_write_transaction(self._session_immediate, "set_bot_memory_status", write)

    def set_memory_pinned(
        self,
        user_id: str | None,
        bot_id: str,
        path: str,
        pinned: bool,
    ) -> BotMemoryEntry:
        """Pin or unpin a bot memory entry (pinned entries are immune to dream pruning)."""
        norm_path = _normalize_memory_path(path)
        pref_uid = _pref_user_id(user_id)
        now_ts = int(time.time())

        def write(session: Session) -> BotMemoryEntry:
            _lock_user(session, user_id, pref_uid)
            target = _find_bot_in_session(session, pref_uid, bot_id, for_update=True)
            if target is None:
                raise OmnigentError(f"Bot {bot_id!r} not found", code=ErrorCode.NOT_FOUND)
            entries = _decode_memory_entries(
                _read_raw(session, pref_uid, _memory_key(target.id), for_update=True)
            )
            by_path = {entry.path: entry for entry in entries}
            existing = by_path.get(norm_path)
            if existing is None:
                raise OmnigentError(
                    f"Memory entry {norm_path!r} not found", code=ErrorCode.NOT_FOUND
                )
            updated = existing.model_copy(update={"pinned": bool(pinned), "updated_at": now_ts})
            by_path[norm_path] = updated
            ordered = [by_path[p] for p in sorted(by_path)]
            upsert_preference_row(
                session,
                user_id=pref_uid,
                key=_memory_key(target.id),
                value=json.dumps([entry.model_dump() for entry in ordered], separators=(",", ":")),
            )
            return updated

        return run_write_transaction(self._session_immediate, "set_bot_memory_pinned", write)

    def undo_memory_entry(
        self,
        user_id: str | None,
        bot_id: str,
        path: str,
    ) -> BotMemoryEntry:
        """Restore a memory entry's ``prev_content`` snapshot (1-click Undo)."""
        norm_path = _normalize_memory_path(path)
        pref_uid = _pref_user_id(user_id)
        now_ts = int(time.time())

        def write(session: Session) -> BotMemoryEntry:
            _lock_user(session, user_id, pref_uid)
            target = _find_bot_in_session(session, pref_uid, bot_id, for_update=True)
            if target is None:
                raise OmnigentError(f"Bot {bot_id!r} not found", code=ErrorCode.NOT_FOUND)
            entries = _decode_memory_entries(
                _read_raw(session, pref_uid, _memory_key(target.id), for_update=True)
            )
            by_path = {entry.path: entry for entry in entries}
            existing = by_path.get(norm_path)
            if existing is None:
                raise OmnigentError(
                    f"Memory entry {norm_path!r} not found", code=ErrorCode.NOT_FOUND
                )
            if existing.prev_content is None:
                raise OmnigentError(
                    f"Memory entry {norm_path!r} has no previous snapshot to undo",
                    code=ErrorCode.INVALID_INPUT,
                )
            updated = existing.model_copy(
                update={
                    "content": existing.prev_content,
                    "prev_content": existing.content,
                    "status": "active",
                    "updated_at": now_ts,
                }
            )
            by_path[norm_path] = updated
            ordered = [by_path[p] for p in sorted(by_path)]
            upsert_preference_row(
                session,
                user_id=pref_uid,
                key=_memory_key(target.id),
                value=json.dumps([entry.model_dump() for entry in ordered], separators=(",", ":")),
            )
            return updated

        return run_write_transaction(self._session_immediate, "undo_bot_memory_entry", write)

    def delete_memory(self, user_id: str | None, bot_id: str, path: str) -> bool:
        """Delete one memory entry for ``bot_id``; return ``True`` when it existed."""
        norm_path = _normalize_memory_path(path)
        pref_uid = _pref_user_id(user_id)

        def write(session: Session) -> bool:
            _lock_user(session, user_id, pref_uid)
            target = _find_bot_in_session(session, pref_uid, bot_id, for_update=True)
            if target is None:
                return False
            entries = _decode_memory_entries(
                _read_raw(session, pref_uid, _memory_key(target.id), for_update=True)
            )
            remaining = [entry for entry in entries if entry.path != norm_path]
            if len(remaining) == len(entries):
                return False
            if remaining:
                upsert_preference_row(
                    session,
                    user_id=pref_uid,
                    key=_memory_key(target.id),
                    value=json.dumps(
                        [entry.model_dump() for entry in remaining],
                        separators=(",", ":"),
                    ),
                )
            else:
                session.execute(
                    delete(SqlPreference).where(
                        SqlPreference.workspace_id == current_workspace_id(),
                        SqlPreference.user_id == pref_uid,
                        SqlPreference.key == _memory_key(target.id),
                    )
                )
            return True

        return run_write_transaction(self._session_immediate, "delete_bot_memory", write)

    def _load_memory_for_update(
        self,
        session: Session,
        user_id: str | None,
        pref_uid: str,
        bot_id: str,
        now_ts: int,
    ) -> tuple[BotRecord, list[BotMemoryEntry]]:
        _lock_user(session, user_id, pref_uid)
        if bot_id in (PRIMARY_BOT_ID, PRIMARY_BOT_SLUG):
            target, _ = _ensure_jarvis_in_tx(session, pref_uid, now_ts)
        else:
            target = _find_bot_in_session(session, pref_uid, bot_id, for_update=True)
        if target is None:
            raise OmnigentError(f"Bot {bot_id!r} not found", code=ErrorCode.NOT_FOUND)
        entries = _decode_memory_entries(
            _read_raw(session, pref_uid, _memory_key(target.id), for_update=True)
        )
        return target, entries

    def _sync_shared_copies_in_tx(
        self,
        session: Session,
        pref_uid: str,
        source_bot_id: str,
        source_entry: BotMemoryEntry,
        now_ts: int,
    ) -> None:
        if source_entry.status != "active" or not source_entry.shared_with_bot_ids:
            return
        order = _decode_roster(_read_raw(session, pref_uid, _BOT_ROSTER_KEY))
        if not order:
            return
        target_ids = {bot.id for bot in _load_bots_in_session(session, pref_uid, order)}
        for target_id in source_entry.shared_with_bot_ids:
            if target_id == source_bot_id or target_id not in target_ids:
                continue
            entries = _decode_memory_entries(
                _read_raw(session, pref_uid, _memory_key(target_id), for_update=True)
            )
            by_path = {entry.path: entry for entry in entries}
            existing_copy = next(
                (
                    entry
                    for entry in entries
                    if entry.shared_from_bot_id == source_bot_id
                    and entry.shared_from_path == source_entry.path
                ),
                None,
            )
            if existing_copy is not None:
                copy_path = existing_copy.path
            else:
                copy_path = source_entry.path
                if copy_path in by_path:
                    stem, dot, extension = copy_path.rpartition(".")
                    if not dot:
                        stem, extension = copy_path, ""
                    copy_path = (
                        f"{stem}.from-{source_bot_id}.{extension}"
                        if extension
                        else f"{copy_path}.from-{source_bot_id}"
                    )
                if copy_path not in by_path and len(by_path) >= MAX_MEMORY_ENTRIES_PER_BOT:
                    continue
            base = existing_copy or source_entry.model_copy(
                update={
                    "outcomes": [],
                    "reuse_count": 0,
                    "success_count": 0,
                    "failure_count": 0,
                    "consecutive_failures": 0,
                    "last_used_at": None,
                    "retirement_suggested": False,
                    "shared_from_bot_id": source_bot_id,
                    "shared_from_path": source_entry.path,
                    "shared_with_bot_ids": [],
                }
            )
            updated_copy = base.model_copy(
                update={
                    "path": copy_path,
                    "description": source_entry.description,
                    "content": source_entry.content,
                    "updated_at": now_ts,
                    "kind": "playbook",
                    "status": "active",
                    "confidence": source_entry.confidence,
                    "version": source_entry.version,
                    "base_version": source_entry.base_version,
                    "target_path": None,
                    "goal": source_entry.goal,
                    "goal_signature": source_entry.goal_signature,
                    "fingerprint": source_entry.fingerprint,
                    "inputs": list(source_entry.inputs),
                    "steps": list(source_entry.steps),
                    "required_tools": list(source_entry.required_tools),
                    "success_criteria": list(source_entry.success_criteria),
                    "source_refs": list(source_entry.source_refs),
                    "proposed_diff": None,
                    "reviewed_by": source_entry.reviewed_by,
                    "reviewed_at": source_entry.reviewed_at,
                    "revisions": list(source_entry.revisions),
                    "shared_from_bot_id": source_bot_id,
                    "shared_from_path": source_entry.path,
                    "shared_with_bot_ids": [],
                }
            )
            by_path[copy_path] = updated_copy
            _persist_memory_entries(session, pref_uid, target_id, list(by_path.values()))

    def apply_playbook_review(
        self,
        user_id: str | None,
        bot_id: str,
        path: str,
        *,
        decision: Literal["approve", "reject", "dismiss", "restore", "edit", "rollback"],
        reviewer: str | None,
        content: str | None = None,
        description: str | None = None,
        target_version: int | None = None,
    ) -> BotMemoryEntry:
        """Apply human review actions while preserving playbook revision history."""
        norm_path = _normalize_memory_path(path)
        pref_uid = _pref_user_id(user_id)
        now_ts = int(time.time())
        cleaned_content = validate_playbook_template(content) if content is not None else None
        cleaned_desc: str | None = None
        if description is not None:
            cleaned_desc = validate_memory_text(
                description.strip(), field_name="description", allow_empty=True
            )
            if len(cleaned_desc) > _MAX_MEMORY_DESCRIPTION_CHARS:
                raise OmnigentError(
                    f"Memory description cannot exceed {_MAX_MEMORY_DESCRIPTION_CHARS} characters",
                    code=ErrorCode.INVALID_INPUT,
                )

        def write(session: Session) -> BotMemoryEntry:
            source_bot, entries = self._load_memory_for_update(
                session, user_id, pref_uid, bot_id, now_ts
            )
            by_path = {entry.path: entry for entry in entries}
            existing = by_path.get(norm_path)
            if existing is None:
                raise OmnigentError(
                    f"Memory entry {norm_path!r} not found", code=ErrorCode.NOT_FOUND
                )
            if existing.kind != "playbook":
                raise OmnigentError(
                    f"Memory entry {norm_path!r} is not a playbook",
                    code=ErrorCode.INVALID_INPUT,
                )

            def persist(entry: BotMemoryEntry, *, propagate: bool = False) -> BotMemoryEntry:
                by_path[entry.path] = entry
                _persist_memory_entries(session, pref_uid, source_bot.id, list(by_path.values()))
                if propagate:
                    self._sync_shared_copies_in_tx(session, pref_uid, source_bot.id, entry, now_ts)
                return entry

            if decision in ("reject", "dismiss"):
                updated = existing.model_copy(
                    update={
                        "status": "archived",
                        "reviewed_by": reviewer,
                        "reviewed_at": now_ts,
                        "updated_at": now_ts,
                    }
                )
                return persist(updated)

            if decision == "restore":
                updated = existing.model_copy(
                    update={
                        "status": "active",
                        "reviewed_by": reviewer,
                        "reviewed_at": now_ts,
                        "updated_at": now_ts,
                    }
                )
                revisions = list(updated.revisions)
                if not any(
                    revision.version == updated.version and revision.content == updated.content
                    for revision in revisions
                ):
                    revisions.append(
                        _revision_from_entry(updated, reviewer=reviewer, reviewed_at=now_ts)
                    )
                    updated = updated.model_copy(
                        update={"revisions": revisions[-_MAX_PLAYBOOK_REVISIONS:]}
                    )
                return persist(updated, propagate=True)

            if decision == "edit":
                new_content = cleaned_content if cleaned_content is not None else existing.content
                new_desc = cleaned_desc if cleaned_desc is not None else existing.description
                if existing.status == "active":
                    revisions = list(existing.revisions)
                    if new_content != existing.content or new_desc != existing.description:
                        if not any(
                            revision.version == existing.version
                            and revision.content == existing.content
                            for revision in revisions
                        ):
                            revisions.append(_revision_from_entry(existing))
                        next_version = (
                            max([existing.version, *[revision.version for revision in revisions]])
                            + 1
                        )
                        if next_version <= existing.version:
                            next_version = existing.version + 1
                        updated = existing.model_copy(
                            update={
                                "content": new_content,
                                "description": new_desc,
                                "version": next_version,
                                "prev_content": existing.content,
                                "status": "active",
                                "proposed_diff": None,
                                "reviewed_by": reviewer,
                                "reviewed_at": now_ts,
                                "updated_at": now_ts,
                            }
                        )
                        revisions.append(
                            _revision_from_entry(updated, reviewer=reviewer, reviewed_at=now_ts)
                        )
                        updated = updated.model_copy(
                            update={"revisions": revisions[-_MAX_PLAYBOOK_REVISIONS:]}
                        )
                    else:
                        updated = existing.model_copy(
                            update={
                                "reviewed_by": reviewer,
                                "reviewed_at": now_ts,
                                "updated_at": now_ts,
                            }
                        )
                    return persist(updated, propagate=True)
                diff = existing.proposed_diff
                if existing.status == "staged" and existing.target_path:
                    base_entry = by_path.get(existing.target_path)
                    if base_entry is not None and base_entry.kind == "playbook":
                        diff = _playbook_diff(
                            base_entry.content,
                            new_content,
                            old_label=f"{base_entry.path}@v{base_entry.version}",
                            new_label=f"{existing.target_path}@v{existing.version}",
                        )
                updated = existing.model_copy(
                    update={
                        "content": new_content,
                        "description": new_desc,
                        "proposed_diff": diff,
                        "reviewed_by": reviewer,
                        "reviewed_at": now_ts,
                        "updated_at": now_ts,
                    }
                )
                return persist(updated)

            if decision == "rollback":
                if existing.status != "active":
                    raise OmnigentError(
                        "Only active playbooks can be rolled back", code=ErrorCode.INVALID_INPUT
                    )
                revisions = list(existing.revisions)
                chosen: BotPlaybookRevision | None = None
                if target_version is not None:
                    chosen = next(
                        (revision for revision in revisions if revision.version == target_version),
                        None,
                    )
                    if chosen is None and existing.prev_content is not None:
                        if target_version < existing.version:
                            chosen = _revision_from_entry(
                                existing.model_copy(
                                    update={
                                        "version": target_version,
                                        "content": existing.prev_content,
                                    }
                                )
                            )
                    if chosen is None:
                        raise OmnigentError(
                            f"Revision {target_version} not found for {norm_path!r}",
                            code=ErrorCode.NOT_FOUND,
                        )
                else:
                    earlier = [
                        revision for revision in revisions if revision.version < existing.version
                    ]
                    if earlier:
                        chosen = max(earlier, key=lambda revision: revision.version)
                    else:
                        others = [
                            revision
                            for revision in revisions
                            if revision.version != existing.version
                        ]
                        if others:
                            chosen = max(others, key=lambda revision: revision.version)
                    if chosen is None and existing.prev_content is not None:
                        chosen = BotPlaybookRevision(
                            version=max(1, existing.version - 1),
                            content=existing.prev_content,
                            description=existing.description,
                            inputs=list(existing.inputs),
                            steps=list(existing.steps),
                            required_tools=list(existing.required_tools),
                            success_criteria=list(existing.success_criteria),
                            source_refs=list(existing.source_refs),
                            confidence=existing.confidence,
                            created_at=existing.updated_at,
                        )
                if chosen is None:
                    raise OmnigentError(
                        f"Playbook {norm_path!r} has no previous approved revision "
                        "to roll back to",
                        code=ErrorCode.INVALID_INPUT,
                    )
                updated = existing.model_copy(
                    update={
                        "content": chosen.content,
                        "description": chosen.description,
                        "inputs": list(chosen.inputs),
                        "steps": list(chosen.steps),
                        "required_tools": list(chosen.required_tools),
                        "success_criteria": list(chosen.success_criteria),
                        "source_refs": list(chosen.source_refs),
                        "confidence": chosen.confidence,
                        "version": chosen.version,
                        "prev_content": existing.content,
                        "status": "active",
                        "proposed_diff": _playbook_diff(
                            existing.content,
                            chosen.content,
                            old_label=f"{existing.path}@v{existing.version}",
                            new_label=f"{existing.path}@v{chosen.version}",
                        ),
                        "reviewed_by": reviewer,
                        "reviewed_at": now_ts,
                        "updated_at": now_ts,
                    }
                )
                if not any(
                    revision.version == chosen.version and revision.content == chosen.content
                    for revision in revisions
                ):
                    revisions.append(chosen)
                    updated = updated.model_copy(
                        update={"revisions": revisions[-_MAX_PLAYBOOK_REVISIONS:]}
                    )
                return persist(updated, propagate=True)

            if decision == "approve":
                if existing.status != "staged":
                    raise OmnigentError(
                        "Only staged playbook drafts can be approved",
                        code=ErrorCode.INVALID_INPUT,
                    )
                if existing.target_path and existing.target_path != existing.path:
                    target_path = existing.target_path
                    base_entry = by_path.get(target_path)
                    if base_entry is not None and base_entry.kind != "playbook":
                        raise OmnigentError(
                            f"Target {target_path!r} is not a playbook",
                            code=ErrorCode.INVALID_INPUT,
                        )
                    revisions = (
                        list(base_entry.revisions)
                        if base_entry is not None
                        else list(existing.revisions)
                    )
                    if base_entry is not None and not any(
                        revision.version == base_entry.version
                        and revision.content == base_entry.content
                        for revision in revisions
                    ):
                        revisions.append(_revision_from_entry(base_entry))
                    previous_version = base_entry.version if base_entry is not None else 0
                    next_version = max(
                        previous_version,
                        existing.version,
                        *[revision.version for revision in revisions],
                    )
                    if next_version <= previous_version:
                        next_version = previous_version + 1
                    promoted = existing.model_copy(
                        update={
                            "path": target_path,
                            "status": "active",
                            "version": next_version,
                            "base_version": (
                                previous_version
                                if base_entry is not None
                                else existing.base_version
                            ),
                            "target_path": None,
                            "prev_content": (
                                base_entry.content
                                if base_entry is not None
                                else existing.prev_content
                            ),
                            "proposed_diff": None,
                            "reviewed_by": reviewer,
                            "reviewed_at": now_ts,
                            "updated_at": now_ts,
                        }
                    )
                    revisions.append(
                        _revision_from_entry(promoted, reviewer=reviewer, reviewed_at=now_ts)
                    )
                    promoted = promoted.model_copy(
                        update={"revisions": revisions[-_MAX_PLAYBOOK_REVISIONS:]}
                    )
                    by_path.pop(norm_path, None)
                    by_path[target_path] = promoted
                    _persist_memory_entries(
                        session, pref_uid, source_bot.id, list(by_path.values())
                    )
                    self._sync_shared_copies_in_tx(
                        session, pref_uid, source_bot.id, promoted, now_ts
                    )
                    return promoted
                revisions = list(existing.revisions)
                next_version = max(
                    [existing.version, *[revision.version for revision in revisions]]
                )
                if next_version <= 0:
                    next_version = 1
                approved = existing.model_copy(
                    update={
                        "status": "active",
                        "version": next_version,
                        "target_path": None,
                        "proposed_diff": None,
                        "reviewed_by": reviewer,
                        "reviewed_at": now_ts,
                        "updated_at": now_ts,
                    }
                )
                if not any(
                    revision.version == approved.version and revision.content == approved.content
                    for revision in revisions
                ):
                    revisions.append(
                        _revision_from_entry(approved, reviewer=reviewer, reviewed_at=now_ts)
                    )
                approved = approved.model_copy(
                    update={"revisions": revisions[-_MAX_PLAYBOOK_REVISIONS:]}
                )
                return persist(approved, propagate=True)

            raise OmnigentError(
                f"Unsupported playbook review decision {decision!r}",
                code=ErrorCode.INVALID_INPUT,
            )

        return run_write_transaction(self._session_immediate, "apply_bot_playbook_review", write)

    def share_playbook(
        self,
        user_id: str | None,
        bot_id: str,
        path: str,
        *,
        target_bot_ids: list[str],
        reviewer: str | None,
    ) -> BotMemoryEntry:
        """Actively approve-scoped sharing of an approved playbook to selected bots."""
        norm_path = _normalize_memory_path(path)
        pref_uid = _pref_user_id(user_id)
        now_ts = int(time.time())
        requested = [
            item.strip() for item in target_bot_ids if isinstance(item, str) and item.strip()
        ]

        def write(session: Session) -> BotMemoryEntry:
            source_bot, entries = self._load_memory_for_update(
                session, user_id, pref_uid, bot_id, now_ts
            )
            by_path = {entry.path: entry for entry in entries}
            source_entry = by_path.get(norm_path)
            if source_entry is None:
                raise OmnigentError(
                    f"Memory entry {norm_path!r} not found", code=ErrorCode.NOT_FOUND
                )
            if source_entry.kind != "playbook":
                raise OmnigentError(
                    f"Memory entry {norm_path!r} is not a playbook",
                    code=ErrorCode.INVALID_INPUT,
                )
            if source_entry.status != "active":
                raise OmnigentError(
                    "Approve a playbook before sharing it with other bots",
                    code=ErrorCode.INVALID_INPUT,
                )
            order = _decode_roster(_read_raw(session, pref_uid, _BOT_ROSTER_KEY))
            bots = _load_bots_in_session(session, pref_uid, order) if order else [source_bot]
            by_identifier: dict[str, BotRecord] = {}
            for candidate in bots:
                by_identifier[candidate.id] = candidate
                by_identifier[candidate.slug] = candidate
            resolved_ids: list[str] = []
            for identifier in requested:
                candidate = by_identifier.get(identifier)
                if candidate is None:
                    raise OmnigentError(f"Bot {identifier!r} not found", code=ErrorCode.NOT_FOUND)
                if candidate.id != source_bot.id and candidate.id not in resolved_ids:
                    resolved_ids.append(candidate.id)
            previous_ids = set(source_entry.shared_with_bot_ids)
            updated_source = source_entry.model_copy(
                update={
                    "shared_with_bot_ids": resolved_ids,
                    "reviewed_by": reviewer if reviewer is not None else source_entry.reviewed_by,
                    "reviewed_at": now_ts,
                    "updated_at": now_ts,
                }
            )
            by_path[norm_path] = updated_source
            _persist_memory_entries(session, pref_uid, source_bot.id, list(by_path.values()))
            self._sync_shared_copies_in_tx(
                session, pref_uid, source_bot.id, updated_source, now_ts
            )
            for removed_id in previous_ids - set(resolved_ids):
                if removed_id == source_bot.id:
                    continue
                target_entries = _decode_memory_entries(
                    _read_raw(session, pref_uid, _memory_key(removed_id), for_update=True)
                )
                kept = [
                    entry
                    for entry in target_entries
                    if not (
                        entry.shared_from_bot_id == source_bot.id
                        and entry.shared_from_path == source_entry.path
                    )
                ]
                if len(kept) != len(target_entries):
                    _persist_memory_entries(session, pref_uid, removed_id, kept)
            return updated_source

        return run_write_transaction(self._session_immediate, "share_bot_playbook", write)

    def record_playbook_outcome(
        self,
        user_id: str | None,
        bot_id: str,
        path: str,
        *,
        success: bool,
        tools_used: list[str] | None = None,
        session_id: str | None = None,
        note: str = "",
        recorded_by: str | None = None,
    ) -> BotMemoryEntry:
        """Track reuse outcomes and suggest retirement after repeated failures."""
        norm_path = _normalize_memory_path(path)
        pref_uid = _pref_user_id(user_id)
        now_ts = int(time.time())
        cleaned_tools = list(
            dict.fromkeys(
                tool.strip()
                for tool in (tools_used or [])
                if isinstance(tool, str) and tool.strip()
            )
        )[:20]
        cleaned_note = validate_memory_text(
            (note or "").strip()[:500], field_name="note", allow_empty=True
        )

        def write(session: Session) -> BotMemoryEntry:
            _source_bot, entries = self._load_memory_for_update(
                session, user_id, pref_uid, bot_id, now_ts
            )
            by_path = {entry.path: entry for entry in entries}
            existing = by_path.get(norm_path)
            if existing is None:
                raise OmnigentError(
                    f"Memory entry {norm_path!r} not found", code=ErrorCode.NOT_FOUND
                )
            if existing.kind != "playbook":
                raise OmnigentError(
                    f"Memory entry {norm_path!r} is not a playbook",
                    code=ErrorCode.INVALID_INPUT,
                )
            if existing.status != "active":
                raise OmnigentError(
                    "Outcomes can only be recorded for approved playbooks",
                    code=ErrorCode.INVALID_INPUT,
                )
            required = list(existing.required_tools)
            unexpected = (
                [tool for tool in cleaned_tools if tool not in required] if required else []
            )
            effective_success = bool(success) and not unexpected
            outcome = BotPlaybookOutcome(
                success=effective_success,
                tools_used=cleaned_tools,
                unexpected_tools=unexpected,
                session_id=session_id,
                note=cleaned_note,
                recorded_by=recorded_by,
                recorded_at=now_ts,
            )
            outcomes = [*existing.outcomes, outcome][-_MAX_PLAYBOOK_OUTCOMES:]
            reuse_count = existing.reuse_count + 1
            success_count = existing.success_count + (1 if effective_success else 0)
            failure_count = existing.failure_count + (0 if effective_success else 1)
            consecutive_failures = 0 if effective_success else existing.consecutive_failures + 1
            updated = existing.model_copy(
                update={
                    "outcomes": outcomes,
                    "reuse_count": reuse_count,
                    "success_count": success_count,
                    "failure_count": failure_count,
                    "consecutive_failures": consecutive_failures,
                    "last_used_at": now_ts,
                    "retirement_suggested": consecutive_failures >= 3
                    or (failure_count >= 3 and success_count == 0),
                    "updated_at": now_ts,
                }
            )
            by_path[norm_path] = updated
            _persist_memory_entries(session, pref_uid, _source_bot.id, list(by_path.values()))
            return updated

        return run_write_transaction(self._session_immediate, "record_bot_playbook_outcome", write)

    def record_exchange(
        self, user_id: str | None, exchange: BotExchangeRecord
    ) -> BotExchangeRecord:
        """Append or update an exchange in the user's bounded 200-entry ring buffer."""
        pref_uid = _pref_user_id(user_id)
        bounded = exchange.model_copy(
            update={
                "task": _cap_text(exchange.task, _MAX_EXCHANGE_TASK_CHARS) or "",
                "constraints": _cap_text(exchange.constraints, _MAX_EXCHANGE_DETAIL_CHARS) or "",
                "expected_output": (
                    _cap_text(exchange.expected_output, _MAX_EXCHANGE_DETAIL_CHARS) or ""
                ),
                "refusal_reason": _cap_text(exchange.refusal_reason, _MAX_EXCHANGE_DETAIL_CHARS),
                "response_summary": _cap_text(
                    exchange.response_summary, _MAX_EXCHANGE_DETAIL_CHARS
                ),
            }
        )

        def write(session: Session) -> BotExchangeRecord:
            _lock_user(session, user_id, pref_uid)
            exchanges = _decode_exchanges(
                _read_raw(session, pref_uid, _BOT_EXCHANGES_KEY, for_update=True)
            )
            replaced = False
            for idx, existing in enumerate(exchanges):
                if existing.id == bounded.id:
                    exchanges[idx] = bounded
                    replaced = True
                    break
            if not replaced:
                exchanges.append(bounded)
            trimmed = exchanges[-MAX_EXCHANGES_PER_USER:]
            upsert_preference_row(
                session,
                user_id=pref_uid,
                key=_BOT_EXCHANGES_KEY,
                value=json.dumps(
                    [item.model_dump() for item in trimmed],
                    separators=(",", ":"),
                ),
            )
            return bounded

        return run_write_transaction(self._session_immediate, "record_bot_exchange", write)

    def list_exchanges(
        self,
        user_id: str | None,
        *,
        bot_id: str | None = None,
        limit: int = 50,
    ) -> list[BotExchangeRecord]:
        """Return recent exchanges newest-first, optionally filtered to one bot."""
        return self.list_exchanges_readonly(user_id, bot_id=bot_id, limit=limit)

    def list_exchanges_readonly(
        self,
        user_id: str | None,
        *,
        bot_id: str | None = None,
        limit: int = 50,
    ) -> list[BotExchangeRecord]:
        """Return recent exchanges newest-first without performing any writes."""
        clamped_limit = max(0, min(limit, MAX_EXCHANGES_PER_USER))
        if clamped_limit == 0:
            return []
        pref_uid = _pref_user_id(user_id)
        with self._session("list_bot_exchanges_readonly") as session:
            target_id = bot_id
            if bot_id is not None:
                found = _find_bot_in_session(session, pref_uid, bot_id)
                if found is not None:
                    target_id = found.id
            exchanges = _decode_exchanges(_read_raw(session, pref_uid, _BOT_EXCHANGES_KEY))
        if target_id is not None:
            exchanges = [
                ex
                for ex in exchanges
                if ex.source_bot_id == target_id or ex.target_bot_id == target_id
            ]
        return list(reversed(exchanges))[:clamped_limit]

    def put_handoff_transfer(
        self, user_id: str | None, transfer: BotHandoffTransferRecord
    ) -> BotHandoffTransferRecord:
        """Insert or update one verified handoff transfer in the bounded ring buffer."""
        pref_uid = _pref_user_id(user_id)
        bounded = transfer.model_copy(
            update={
                "transfer_prompt": _cap_text(transfer.transfer_prompt, 64_000) or "",
                "follow_up_prompt": _cap_text(transfer.follow_up_prompt, 16_000),
                "receiver_summary": _cap_text(transfer.receiver_summary, 8_000),
                "error": _cap_text(transfer.error, _MAX_EXCHANGE_DETAIL_CHARS),
            }
        )

        def write(session: Session) -> BotHandoffTransferRecord:
            _lock_user(session, user_id, pref_uid)
            transfers = _decode_handoff_transfers(
                _read_raw(session, pref_uid, _BOT_HANDOFFS_KEY, for_update=True)
            )
            replaced = False
            for idx, existing in enumerate(transfers):
                if existing.id == bounded.id:
                    transfers[idx] = bounded
                    replaced = True
                    break
            if not replaced:
                transfers.append(bounded)
            trimmed = transfers[-MAX_HANDOFF_TRANSFERS_PER_USER:]
            upsert_preference_row(
                session,
                user_id=pref_uid,
                key=_BOT_HANDOFFS_KEY,
                value=json.dumps(
                    [item.model_dump() for item in trimmed],
                    separators=(",", ":"),
                ),
            )
            return bounded

        return run_write_transaction(self._session_immediate, "put_bot_handoff_transfer", write)

    def get_handoff_transfer_readonly(
        self, user_id: str | None, transfer_id: str
    ) -> BotHandoffTransferRecord | None:
        """Read one transfer without writing."""
        pref_uid = _pref_user_id(user_id)
        with self._session("get_bot_handoff_transfer_readonly") as session:
            transfers = _decode_handoff_transfers(_read_raw(session, pref_uid, _BOT_HANDOFFS_KEY))
        for transfer in reversed(transfers):
            if transfer.id == transfer_id:
                return transfer
        return None

    def list_handoff_transfers(
        self, user_id: str | None, *, bot_id: str | None = None, limit: int = 20
    ) -> list[BotHandoffTransferRecord]:
        """Return recent transfers newest-first, optionally filtered to one bot."""
        clamped = max(0, min(limit, MAX_HANDOFF_TRANSFERS_PER_USER))
        if clamped == 0:
            return []
        pref_uid = _pref_user_id(user_id)
        with self._session("list_bot_handoff_transfers_readonly") as session:
            transfers = _decode_handoff_transfers(_read_raw(session, pref_uid, _BOT_HANDOFFS_KEY))
        if bot_id is not None:
            transfers = [t for t in transfers if t.bot_id == bot_id]
        return list(reversed(transfers))[:clamped]

    def list_dream_runs(
        self,
        user_id: str | None,
        bot_id: str,
        *,
        limit: int = 20,
    ) -> list[BotDreamRunRecord]:
        """Return recent offline /dream consolidation runs newest-first."""
        clamped = max(0, min(limit, _MAX_DREAM_RUNS_PER_BOT))
        if clamped == 0:
            return []
        pref_uid = _pref_user_id(user_id)
        with self._session("list_bot_dream_runs_readonly") as session:
            target = _find_bot_in_session(session, pref_uid, bot_id)
            resolved_id = target.id if target is not None else bot_id
            if not BOT_ID_PATTERN.fullmatch(resolved_id):
                return []
            runs = _decode_dream_runs(_read_raw(session, pref_uid, _dream_runs_key(resolved_id)))
        return runs[:clamped]

    def record_dream_run(
        self,
        user_id: str | None,
        bot_id: str,
        run: BotDreamRunRecord,
    ) -> BotDreamRunRecord:
        """Append one /dream audit record (newest-first, bounded to 30 runs)."""
        pref_uid = _pref_user_id(user_id)

        def write(session: Session) -> BotDreamRunRecord:
            _lock_user(session, user_id, pref_uid)
            target = _find_bot_in_session(session, pref_uid, bot_id, for_update=True)
            if target is None:
                raise OmnigentError(f"Bot {bot_id!r} not found", code=ErrorCode.NOT_FOUND)
            existing = _decode_dream_runs(
                _read_raw(session, pref_uid, _dream_runs_key(target.id), for_update=True)
            )
            trimmed = [run, *existing][:_MAX_DREAM_RUNS_PER_BOT]
            upsert_preference_row(
                session,
                user_id=pref_uid,
                key=_dream_runs_key(target.id),
                value=json.dumps([r.model_dump() for r in trimmed], separators=(",", ":")),
            )
            return run

        return run_write_transaction(self._session_immediate, "record_bot_dream_run", write)

    def undo_dream_run(
        self,
        user_id: str | None,
        bot_id: str,
        run_id: str,
    ) -> BotDreamRunRecord:
        """Atomically revert all memory entry mutations applied by ``run_id`` (1-click Undo)."""
        pref_uid = _pref_user_id(user_id)
        now_ts = int(time.time())

        def write(session: Session) -> BotDreamRunRecord:
            _lock_user(session, user_id, pref_uid)
            target = _find_bot_in_session(session, pref_uid, bot_id, for_update=True)
            if target is None:
                raise OmnigentError(f"Bot {bot_id!r} not found", code=ErrorCode.NOT_FOUND)
            runs = _decode_dream_runs(
                _read_raw(session, pref_uid, _dream_runs_key(target.id), for_update=True)
            )
            idx = next((i for i, r in enumerate(runs) if r.id == run_id), None)
            if idx is None:
                raise OmnigentError(f"Dream run {run_id!r} not found", code=ErrorCode.NOT_FOUND)
            target_run = runs[idx]
            if target_run.undone_at is not None:
                return target_run

            entries = _decode_memory_entries(
                _read_raw(session, pref_uid, _memory_key(target.id), for_update=True)
            )
            by_path = {entry.path: entry for entry in entries}
            for mut in reversed(target_run.mutations):
                if mut.before_content is None and mut.before_status is None:
                    by_path.pop(mut.path, None)
                    continue
                existing = by_path.get(mut.path)
                if existing is not None:
                    updates: dict[str, Any] = {"updated_at": now_ts}
                    if mut.before_content is not None:
                        updates["content"] = mut.before_content
                    if mut.before_status is not None:
                        updates["status"] = mut.before_status
                    by_path[mut.path] = existing.model_copy(update=updates)
            ordered = [by_path[p] for p in sorted(by_path)]
            if ordered:
                upsert_preference_row(
                    session,
                    user_id=pref_uid,
                    key=_memory_key(target.id),
                    value=json.dumps([e.model_dump() for e in ordered], separators=(",", ":")),
                )
            else:
                session.execute(
                    delete(SqlPreference).where(
                        SqlPreference.workspace_id == current_workspace_id(),
                        SqlPreference.user_id == pref_uid,
                        SqlPreference.key == _memory_key(target.id),
                    )
                )
            reverted_run = target_run.model_copy(update={"undone_at": now_ts})
            runs[idx] = reverted_run
            upsert_preference_row(
                session,
                user_id=pref_uid,
                key=_dream_runs_key(target.id),
                value=json.dumps([r.model_dump() for r in runs], separators=(",", ":")),
            )
            return reverted_run

        return run_write_transaction(self._session_immediate, "undo_bot_dream_run", write)

    # ── Phase 4: Export / Import Bundles ─────────────────────────

    def export_bot_memory_bundle(self, user_id: str | None, bot_id: str) -> dict[str, Any]:
        """Export a bot's full multi-tier memory state as a portable JSON bundle."""
        bot = self.get_bot_readonly(user_id, bot_id)
        if bot is None:
            raise OmnigentError(f"Bot {bot_id!r} not found", code=ErrorCode.NOT_FOUND)
        core = self.get_core_memory_readonly(user_id, bot.id)
        profile = self.get_shared_profile_readonly(user_id)
        entries = self.list_memory_readonly(user_id, bot.id)
        dream_runs = self.list_dream_runs(user_id, bot.id, limit=30)
        return {
            "version": "bots.memory.v2",
            "exported_at": int(time.time()),
            "bot": {
                "id": bot.id,
                "slug": bot.slug,
                "name": bot.name,
                "title": bot.title,
                "use_shared_profile": bot.use_shared_profile,
                "playbook_write_approval": bot.playbook_write_approval,
                "dream_enabled": bot.dream_enabled,
                "hindsight_recall_mode": bot.hindsight_recall_mode,
            },
            "shared_profile": {
                "entries": list(profile.entries),
                "updated_at": profile.updated_at,
            },
            "core_memory": {
                "entries": list(core.entries),
                "updated_at": core.updated_at,
            },
            "entries": [entry.model_dump() for entry in entries],
            "dream_summary": {
                "total_runs": len(dream_runs),
                "last_run_at": dream_runs[0].finished_at if dream_runs else None,
            },
        }

    def import_bot_memory_bundle(
        self,
        user_id: str | None,
        bot_id: str,
        bundle: dict[str, Any],
        *,
        replace_existing: bool = False,
    ) -> dict[str, Any]:
        """Import a portable memory bundle with full BotMemoryGuard & playbook validation."""
        bot = self.get_bot_readonly(user_id, bot_id)
        if bot is None:
            raise OmnigentError(f"Bot {bot_id!r} not found", code=ErrorCode.NOT_FOUND)
        if not isinstance(bundle, dict):
            raise OmnigentError(
                "Import bundle must be a JSON object", code=ErrorCode.INVALID_INPUT
            )

        imported_core = 0
        imported_profile = 0
        imported_entries = 0
        skipped: list[dict[str, str]] = []

        # 1. Core memory entries (validated through BotMemoryGuard via put_core_memory).
        core_raw = bundle.get("core_memory")
        core_list = (
            core_raw.get("entries")
            if isinstance(core_raw, dict)
            else (core_raw if isinstance(core_raw, list) else None)
        )
        if isinstance(core_list, list):
            existing_core = (
                []
                if replace_existing
                else list(self.get_core_memory_readonly(user_id, bot.id).entries)
            )
            merged_core = list(existing_core)
            seen_core = {c.strip().casefold() for c in merged_core}
            for item in core_list:
                if not isinstance(item, str) or not item.strip():
                    continue
                cleaned = item.strip()
                if cleaned.casefold() in seen_core:
                    continue
                try:
                    validate_memory_text(cleaned, field_name="core_memory")
                    candidate = [*merged_core, cleaned]
                    self.put_core_memory(user_id, bot.id, candidate)
                    merged_core = candidate
                    seen_core.add(cleaned.casefold())
                    imported_core += 1
                except OmnigentError as exc:
                    skipped.append({"target": "core_memory", "reason": str(exc)})

        # 2. Shared profile entries (optional).
        profile_raw = bundle.get("shared_profile")
        profile_list = (
            profile_raw.get("entries")
            if isinstance(profile_raw, dict)
            else (profile_raw if isinstance(profile_raw, list) else None)
        )
        if isinstance(profile_list, list):
            existing_profile = (
                [] if replace_existing else list(self.get_shared_profile_readonly(user_id).entries)
            )
            merged_profile = list(existing_profile)
            seen_profile = {p.strip().casefold() for p in merged_profile}
            for item in profile_list:
                if not isinstance(item, str) or not item.strip():
                    continue
                cleaned = item.strip()
                if cleaned.casefold() in seen_profile:
                    continue
                try:
                    validate_memory_text(cleaned, field_name="shared_profile")
                    candidate = [*merged_profile, cleaned]
                    self.put_shared_profile(user_id, candidate)
                    merged_profile = candidate
                    seen_profile.add(cleaned.casefold())
                    imported_profile += 1
                except OmnigentError as exc:
                    skipped.append({"target": "shared_profile", "reason": str(exc)})

        # 3. Topic & playbook entries (validated via put_memory -> guard + playbook check).
        raw_entries = bundle.get("entries")
        if isinstance(raw_entries, list):
            if replace_existing:
                for existing in self.list_memory_readonly(user_id, bot.id):
                    self.delete_memory(user_id, bot.id, existing.path)
            for item in raw_entries:
                if not isinstance(item, dict):
                    continue
                path = item.get("path")
                content = item.get("content")
                if not isinstance(path, str) or not isinstance(content, str):
                    skipped.append(
                        {"target": str(path or "<entry>"), "reason": "Missing path/content"}
                    )
                    continue
                desc = item.get("description")
                kind = item.get("kind")
                status = item.get("status")
                pinned = bool(item.get("pinned", False))
                try:
                    self.put_memory(
                        user_id,
                        bot.id,
                        path,
                        content,
                        desc if isinstance(desc, str) else "",
                        kind=kind if kind in ("topic", "fact", "playbook", "working") else None,
                        status=status if status in ("active", "staged", "archived") else None,
                        source_kind="user",
                        pinned=pinned,
                    )
                    imported_entries += 1
                except OmnigentError as exc:
                    skipped.append({"target": path, "reason": str(exc)})

        return {
            "imported_core": imported_core,
            "imported_profile": imported_profile,
            "imported_entries": imported_entries,
            "skipped": skipped,
        }


def render_bot_memory_markdown(bundle: dict[str, Any]) -> str:
    """Render an exported bot memory bundle as a human-readable Markdown document."""
    bot_meta = bundle.get("bot") if isinstance(bundle.get("bot"), dict) else {}
    bot_name = str(bot_meta.get("name") or bot_meta.get("id") or "Bot")
    lines: list[str] = [
        f"# {bot_name} — Memory Export",
        "",
        f"- **Schema**: `{bundle.get('version', 'bots.memory.v2')}`",
        f"- **Exported At (epoch)**: `{bundle.get('exported_at', 0)}`",
        f"- **Hindsight Mode**: `{bot_meta.get('hindsight_recall_mode', 'off')}`",
        "",
        "## Core Memory",
        "",
    ]
    core_entries = (bundle.get("core_memory") or {}).get("entries") or []
    if core_entries:
        lines.extend(f"- {entry}" for entry in core_entries)
    else:
        lines.append("_No core memory entries._")

    lines.extend(["", "## Shared User Profile", ""])
    profile_entries = (bundle.get("shared_profile") or {}).get("entries") or []
    if profile_entries:
        lines.extend(f"- {entry}" for entry in profile_entries)
    else:
        lines.append("_No shared profile entries._")

    lines.extend(["", "## Topics & Playbooks", ""])
    entries = bundle.get("entries") or []
    if entries:
        for entry in entries:
            path = entry.get("path", "")
            kind = entry.get("kind", "topic")
            status = entry.get("status", "active")
            pinned = " · pinned" if entry.get("pinned") else ""
            lines.append(f"### `{path}` ({kind} · {status}{pinned})")
            if entry.get("description"):
                lines.append(f"_{entry['description']}_")
            lines.append("")
            lines.append(str(entry.get("content") or ""))
            lines.append("")
    else:
        lines.append("_No topic or playbook entries._")
    return "\n".join(lines).rstrip() + "\n"


# custom-lint: disable-next=workspace-scoped-cache -- keyed by database URL; queries scope rows
_stores: dict[str, BotStore] = {}
_stores_lock = threading.Lock()


def clear_bot_store_cache(
    database_uri: str, *, predicate: Callable[[object], bool] | None = None
) -> None:
    """Forget the cached bot store for ``database_uri``."""
    with _stores_lock:
        store = _stores.get(database_uri)
        if predicate is None or (store is not None and predicate(store)):
            _stores.pop(database_uri, None)


def open_bot_store(conversation_store: object) -> BotStore | None:
    """Return the bot store beside the session metadata, or ``None`` without SQL.

    :param conversation_store: The server's conversation store; bot state lives
        in the database at its ``storage_location``.
    """
    location = getattr(conversation_store, "storage_location", None)
    if not isinstance(location, str) or not location:
        return None
    with _stores_lock:
        store = _stores.get(location)
        if store is None:
            try:
                store = BotStore(location)
            except Exception:
                _logger.warning("Bot storage is unavailable", exc_info=True)
                return None
            _stores[location] = store
        return store


__all__ = [
    "BOT_ID_PATTERN",
    "BOT_SLUG_PATTERN",
    "MAX_BOTS_PER_USER",
    "MAX_EXCHANGES_PER_USER",
    "MAX_LINKED_PROJECT_IDS",
    "MAX_MEMORY_CONTENT_BYTES",
    "MAX_MEMORY_ENTRIES_PER_BOT",
    "MAX_THREAD_SESSION_IDS",
    "PRIMARY_BOT_ID",
    "PRIMARY_BOT_SLUG",
    "BotCuratedMemory",
    "BotDreamMutation",
    "BotDreamRunRecord",
    "BotExchangeRecord",
    "BotMemoryEntry",
    "BotPlaybookOutcome",
    "BotPlaybookRevision",
    "BotPlaybookSourceRef",
    "BotRecord",
    "BotSessionSnapshot",
    "BotStore",
    "clear_bot_store_cache",
    "open_bot_store",
    "render_bot_memory_markdown",
]
