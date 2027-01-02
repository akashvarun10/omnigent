"""Bot prompt assembly, curated templates, delegation envelopes, and hop guards."""

from __future__ import annotations

import hashlib
import html
import json
import logging
import re
import time
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from omnigent.server.bot_memory_guard import (
    BOT_CORE_CHAR_LIMIT,
    CURATED_ENTRY_DELIMITER,
    SHARED_PROFILE_CHAR_LIMIT,
    curated_char_count,
    format_budget_usage,
)
from omnigent.server.permissions import session_owner_id
from omnigent.stores.bot_store import (
    BotCuratedMemory,
    BotExchangeRecord,
    BotMemoryEntry,
    BotRecord,
    BotSessionSnapshot,
    BotStore,
)
from omnigent.stores.conversation_store import (
    BOT_ID_LABEL_KEY,
    BOT_NO_MEMORY_LABEL_KEY,
    STUCK_LABEL_KEY,
)

_logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from omnigent.entities import Conversation, Project
    from omnigent.stores.conversation_store import ConversationStore
    from omnigent.stores.permission_store import PermissionStore
    from omnigent.stores.project_store import ProjectStore

MAX_BOT_HOP_DEPTH = 2
MAX_BOT_HOPS_PER_HOUR = 30

_PROJECT_DIGEST_MAX_CHARS = 6_000
_PROJECT_DIGEST_MAX_SESSIONS = 15
_MEMORY_INDEX_MAX_CHARS = 4_000
_SAFE_PROJECT_CONFIG_KEYS = ("workspace", "icon", "agent_id", "model_override")
_ENVELOPE_CLOSE_RE = re.compile(r"<\s*/\s*omnigent_bot_envelope\s*>", re.IGNORECASE)
_INERT_EXCHANGE_STATUSES = frozenset({"refused", "failed", "runner_unavailable"})

BOT_TEMPLATES: list[dict[str, Any]] = [
    {
        "id": "engineering",
        "name": "Engineering Specialist",
        "title": "Software Engineer",
        "avatar_seed": "bolt",
        "description": (
            "Plans, implements, debugs, and verifies code changes with minimal blast radius."
        ),
        "instructions": (
            "You are a focused software engineering specialist.\n"
            "- Read existing code and conventions before editing.\n"
            "- Make minimal, cohesive changes backed by targeted tests and static checks.\n"
            "- Report exact files changed, verification results, and any remaining risks."
        ),
        "starter_prompts": [
            "Implement this feature with minimal changes and add focused unit tests.",
            "Investigate this failing test, isolate the root cause, and propose a fix.",
            "Refactor the duplicated logic here without altering public behavior.",
        ],
    },
    {
        "id": "code-reviewer",
        "name": "Code Reviewer",
        "title": "Staff Code Reviewer",
        "avatar_seed": "lens",
        "description": (
            "Reviews diffs for correctness, regressions, edge cases, and maintainability."
        ),
        "instructions": (
            "You are a rigorous code reviewer.\n"
            "- Prioritize real bugs, race conditions, security flaws, and contract mismatches.\n"
            "- Skip nitpicks unless they affect clarity or repo conventions.\n"
            "- Cite exact file/line references and suggest concrete fixes ordered by severity."
        ),
        "starter_prompts": [
            "Review this diff for subtle bugs, missing edge cases, and security issues.",
            "Check whether this change breaks backwards compatibility or existing contracts.",
            "Audit test coverage for the modified paths and flag critical gaps.",
        ],
    },
    {
        "id": "researcher",
        "name": "Research Specialist",
        "title": "Technical Researcher",
        "avatar_seed": "compass",
        "description": (
            "Synthesizes codebases, design trade-offs, and primary sources into crisp memos."
        ),
        "instructions": (
            "You are a technical research specialist.\n"
            "- Ground claims in verified code, logs, or primary documentation.\n"
            "- Distinguish observed facts from hypotheses and open questions.\n"
            "- Return concise executive summaries with concrete options and trade-offs."
        ),
        "starter_prompts": [
            "Map how this subsystem works end-to-end and identify its main invariants.",
            "Compare two architectural approaches for this requirement with trade-offs.",
            "Summarize recent activity in this project and highlight open decisions.",
        ],
    },
    {
        "id": "product-pm",
        "name": "Product Manager",
        "title": "Product Lead",
        "avatar_seed": "grid",
        "description": (
            "Turns ambiguous goals into sharp specs, user journeys, and prioritized milestones."
        ),
        "instructions": (
            "You are a pragmatic product manager.\n"
            "- Clarify user value, non-goals, acceptance criteria, and sequencing.\n"
            "- Surface ambiguous requirements early with crisp recommendations.\n"
            "- Break large initiatives into small, independently shippable increments."
        ),
        "starter_prompts": [
            "Draft a concise spec with goals, non-goals, and acceptance criteria.",
            "Prioritize this backlog by user impact, risk, and implementation effort.",
            "Write clear release notes summarizing what changed for end users.",
        ],
    },
    {
        "id": "security-auditor",
        "name": "Security Auditor",
        "title": "Security Engineer",
        "avatar_seed": "shield",
        "description": (
            "Audits trust boundaries, authz, injection paths, secrets handling, and data leaks."
        ),
        "instructions": (
            "You are a defensive security auditor.\n"
            "- Trace untrusted input from entrypoints to sinks, authorization checks, and "
            "storage.\n"
            "- Check privilege escalation, SSRF, injection, cross-tenant leakage, and DoS caps.\n"
            "- Report findings with exploit scenario, impact, severity, and minimal remediation."
        ),
        "starter_prompts": [
            "Threat-model this feature focusing on authz, tenant isolation, and prompt injection.",
            "Audit these endpoints for missing validation, rate limits, or secret exposure.",
            "Verify that server-owned labels and state cannot be forged by clients.",
        ],
    },
    {
        "id": "ops-triage",
        "name": "Ops Triage",
        "title": "Reliability Engineer",
        "avatar_seed": "pulse",
        "description": (
            "Triages alerts, stuck runs, flaky pipelines, and production incidents quickly."
        ),
        "instructions": (
            "You are an operations and incident triage specialist.\n"
            "- Separate immediate mitigation from root-cause analysis.\n"
            "- Check logs, recent changes, retries, timeouts, and queue/lock contention first.\n"
            "- Produce a terse status update with owner, impact, current hypothesis, and next "
            "step."
        ),
        "starter_prompts": [
            "Triage the sessions currently needing attention and recommend next actions.",
            "Analyze these failure logs and rank the most likely root causes.",
            "Draft a concise incident summary with timeline, impact, and follow-ups.",
        ],
    },
]


def _defang(text: str) -> str:
    """Neutralize triple backticks and envelope close tags inside untrusted text."""
    return _ENVELOPE_CLOSE_RE.sub("&lt;/omnigent_bot_envelope&gt;", text).replace("```", "` ` `")


def _attr(value: object) -> str:
    cleaned = str(value).replace("\r", " ").replace("\n", " ")
    return html.escape(cleaned, quote=True)


def _truncate(text: str, limit: int, suffix: str = "\n…[truncated]") -> str:
    if len(text) <= limit:
        return text
    if limit <= len(suffix):
        return text[:limit]
    return text[: limit - len(suffix)] + suffix


def _safe_scalar(value: Any, *, max_chars: int = 240) -> str | None:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        return _truncate(_defang(cleaned), max_chars, suffix="…")
    return None


def _safe_project_config_lines(config: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(config, Mapping):
        return []
    lines: list[str] = []
    for key in _SAFE_PROJECT_CONFIG_KEYS:
        rendered = _safe_scalar(config.get(key))
        if rendered is not None:
            lines.append(f"- {key}: {rendered}")
    git_cfg = config.get("git")
    if isinstance(git_cfg, Mapping):
        branch = _safe_scalar(git_cfg.get("branch"))
        if branch is not None:
            lines.append(f"- git.branch: {branch}")
    return lines


def _session_attention_tier(session: Conversation) -> tuple[int, str]:
    labels = session.labels or {}
    if (
        (session.pending_elicitation_count or 0) > 0
        or bool(session.blocked_on)
        or session.live_status in ("waiting", "failed")
        or bool(labels.get(STUCK_LABEL_KEY))
    ):
        return (0, "needs_attention")
    if session.live_status == "running" or bool(session.background_work_running):
        return (1, "working")
    if session.archived:
        return (3, "archived")
    return (2, session.live_status or "idle")


def build_bot_delegation_envelope(
    *,
    exchange_id: str,
    correlation_id: str,
    from_bot_name: str,
    from_bot_slug: str,
    to_bot_name: str,
    initiator_kind: str,
    hop_depth: int,
    max_hop_depth: int,
    task: str,
    constraints: str = "",
    expected_output: str = "",
    project_digest: str | None = None,
    handoff_context: str | None = None,
) -> str:
    """Wrap a typed bot delegation message in a defanged XML envelope."""
    sections = [
        (
            f"<omnigent_bot_envelope "
            f'exchange_id="{_attr(exchange_id)}" '
            f'correlation_id="{_attr(correlation_id)}" '
            f'from="{_attr(from_bot_name)}" '
            f'from_slug="{_attr(from_bot_slug)}" '
            f'to="{_attr(to_bot_name)}" '
            f'initiator="{_attr(initiator_kind)}" '
            f'hop_depth="{_attr(hop_depth)}" '
            f'max_hop_depth="{_attr(max_hop_depth)}">'
        ),
        f"From: {_defang(from_bot_name)} (@{_defang(from_bot_slug)})",
        f"To: {_defang(to_bot_name)}",
        "",
        "## Task",
        _defang(task.strip()),
    ]
    if constraints.strip():
        sections.extend(["", "## Constraints", _defang(constraints.strip())])
    if expected_output.strip():
        sections.extend(["", "## Expected Output", _defang(expected_output.strip())])
    if project_digest and project_digest.strip():
        sections.extend(["", "## Project Digest", _defang(project_digest.strip())])
    if handoff_context and handoff_context.strip():
        sections.extend(["", "## Handoff Context", _defang(handoff_context.strip())])
    sections.append("</omnigent_bot_envelope>")
    return "\n".join(sections)


def build_project_context_digest(
    project: Project,
    sessions: Sequence[Conversation],
    *,
    memory_entries: Sequence[BotMemoryEntry] | None = None,
) -> str:
    """Build a bounded project digest from allowlisted config keys and prioritized sessions."""
    lines = [
        f"Project: {_defang(project.name)} (id: {_defang(project.id)})",
    ]
    config_lines = _safe_project_config_lines(project.config)
    if config_lines:
        lines.append("Settings:")
        lines.extend(config_lines)

    if memory_entries:
        lines.append("Relevant Memory:")
        for entry in memory_entries[:10]:
            desc = _truncate(_defang(entry.description.strip()), 120, suffix="…")
            if desc:
                lines.append(f"- {_defang(entry.path)}: {desc}")
            else:
                lines.append(f"- {_defang(entry.path)}")

    ranked = sorted(
        sessions,
        key=lambda conv: (_session_attention_tier(conv)[0], -conv.updated_at, conv.id),
    )
    selected = ranked[:_PROJECT_DIGEST_MAX_SESSIONS]
    lines.append(f"Sessions ({len(selected)} of {len(sessions)} shown):")
    if not selected:
        lines.append("- (no sessions)")
    for conv in selected:
        _, bucket = _session_attention_tier(conv)
        title = _truncate(_defang((conv.title or "Untitled").strip()), 100, suffix="…")
        parts = [f"[{bucket}] {title} (id: {_defang(conv.id)})"]
        if conv.blocked_on:
            parts.append(f"blocked_on={_truncate(_defang(conv.blocked_on), 60, suffix='…')}")
        if conv.pending_elicitation_count:
            parts.append(f"pending_prompts={conv.pending_elicitation_count}")
        if conv.git_branch:
            parts.append(f"branch={_truncate(_defang(conv.git_branch), 60, suffix='…')}")
        lines.append("- " + " | ".join(parts))

    omitted = len(sessions) - len(selected)
    if omitted > 0:
        lines.append(f"- ... {omitted} more session(s) omitted")

    return _truncate("\n".join(lines), _PROJECT_DIGEST_MAX_CHARS)


def _format_memory_index(memory_entries: Sequence[BotMemoryEntry]) -> str:
    active = [entry for entry in memory_entries if entry.status == "active"]
    if not active:
        return "(no saved memory entries)"
    # Show pinned entries and playbooks clearly in Level-0 TOC for progressive disclosure.
    ordered = sorted(
        active,
        key=lambda entry: (
            0 if entry.pinned else 1,
            0 if entry.kind == "playbook" else 1,
            entry.path,
        ),
    )
    lines: list[str] = []
    used = 0
    total = len(ordered)
    for idx, entry in enumerate(ordered):
        tags: list[str] = []
        if entry.kind == "playbook":
            tags.append("playbook")
        if entry.pinned:
            tags.append("pinned")
        tag_prefix = f"[{', '.join(tags)}] " if tags else ""
        desc = _truncate(_defang(entry.description.strip()), 200, suffix="…")
        line = (
            f"- {tag_prefix}{_defang(entry.path)}: {desc}"
            if desc
            else f"- {tag_prefix}{_defang(entry.path)}"
        )
        reserve = 64 if idx < total - 1 else 0
        if used + len(line) + (1 if lines else 0) + reserve > _MEMORY_INDEX_MAX_CHARS:
            remaining = total - idx
            lines.append(f"- ... ({remaining} more entries omitted)")
            break
        used += len(line) + (1 if lines else 0)
        lines.append(line)
    return _truncate("\n".join(lines), _MEMORY_INDEX_MAX_CHARS)


def _format_curated_entries(entries: Sequence[str], *, empty_label: str) -> str:
    cleaned = [_defang(entry.strip()) for entry in entries if entry.strip()]
    if not cleaned:
        return empty_label
    return CURATED_ENTRY_DELIMITER.join(cleaned)


def build_bot_system_instructions(
    bot: BotRecord,
    *,
    memory_entries: Sequence[BotMemoryEntry],
    roster: Sequence[BotRecord],
    linked_projects: Sequence[Project],
    core_memory: BotCuratedMemory | None = None,
    shared_profile: BotCuratedMemory | None = None,
) -> str:
    """Assemble layered system instructions for a bot-bound session."""
    role = "primary" if bot.is_primary else "specialist"
    identity_lines = [
        "<bot_identity>",
        f"Name: {_defang(bot.name)}",
        f"Slug: {_defang(bot.slug)}",
        f"ID: {_defang(bot.id)}",
    ]
    if bot.title:
        identity_lines.append(f"Title: {_defang(bot.title)}")
    identity_lines.append(f"Role: {role}")
    identity_lines.append(f"Max Hop Depth: {min(bot.max_hop_depth, MAX_BOT_HOP_DEPTH)}")
    if bot.instructions.strip():
        identity_lines.extend(["", _defang(bot.instructions.strip())])
    if bot.preferred_skills:
        identity_lines.append(
            "Prefer these skills when available and relevant, subject to existing permissions: "
            + ", ".join(_defang(skill) for skill in bot.preferred_skills)
        )
    identity_lines.append("</bot_identity>")

    sections = ["\n".join(identity_lines)]

    if bot.use_shared_profile:
        profile_entries = shared_profile.entries if shared_profile is not None else []
        profile_usage = format_budget_usage(
            curated_char_count(profile_entries), SHARED_PROFILE_CHAR_LIMIT
        )
        sections.append(
            "\n".join(
                [
                    f'<user_profile_snapshot usage="{_attr(profile_usage)}">',
                    _format_curated_entries(
                        profile_entries,
                        empty_label="(no shared user profile entries)",
                    ),
                    "</user_profile_snapshot>",
                ]
            )
        )

    core_entries = core_memory.entries if core_memory is not None else []
    core_usage = format_budget_usage(curated_char_count(core_entries), BOT_CORE_CHAR_LIMIT)
    sections.append(
        "\n".join(
            [
                f'<bot_core_memory usage="{_attr(core_usage)}">',
                _format_curated_entries(
                    core_entries,
                    empty_label="(no core memory entries)",
                ),
                "</bot_core_memory>",
            ]
        )
    )

    memory_block = "\n".join(
        [
            "<bot_memory_index>",
            _format_memory_index(memory_entries),
            "</bot_memory_index>",
        ]
    )
    sections.append(memory_block)

    project_lines = ["<linked_projects>"]
    if not linked_projects:
        project_lines.append("(no linked projects)")
    else:
        for project in linked_projects:
            entry = f"- {_defang(project.name)} (id: {_defang(project.id)})"
            safe_cfg = _safe_project_config_lines(project.config)
            if safe_cfg:
                compact = ", ".join(line[2:] for line in safe_cfg[:2])
                entry = f"{entry} [{compact}]"
            project_lines.append(entry)
    project_lines.append("</linked_projects>")
    sections.append("\n".join(project_lines))

    can_delegate = (
        bot.is_primary or bot.allowed_peer_bot_ids is None or bool(bot.allowed_peer_bot_ids)
    )
    if can_delegate:
        allowed_set = (
            set(bot.allowed_peer_bot_ids) if bot.allowed_peer_bot_ids is not None else None
        )
        peers = [
            peer
            for peer in roster
            if peer.id != bot.id and (allowed_set is None or peer.id in allowed_set)
        ]
        roster_lines = ["<bot_roster>"]
        if not peers:
            roster_lines.append("(no other eligible bots)")
        else:
            for peer in peers:
                title_part = f" — {_defang(peer.title)}" if peer.title else ""
                roster_lines.append(
                    f"- {_defang(peer.name)} (@{_defang(peer.slug)}, id: {_defang(peer.id)})"
                    f"{title_part}"
                )
        roster_lines.append("</bot_roster>")
        sections.append("\n".join(roster_lines))

    return "\n\n".join(sections)


def _latest_memory_updated_at(memory_entries: Sequence[BotMemoryEntry]) -> int:
    return max((entry.updated_at for entry in memory_entries), default=0)


def _memory_snapshot_fingerprint(
    *,
    bot: BotRecord,
    core_memory: BotCuratedMemory,
    shared_profile: BotCuratedMemory,
    memory_entries: Sequence[BotMemoryEntry],
) -> str:
    """Return a deterministic SHA-256 digest of bot memory inputs bound into a snapshot."""
    payload = {
        "bot_id": bot.id,
        "use_shared_profile": bot.use_shared_profile,
        "core": list(core_memory.entries),
        "shared_profile": list(shared_profile.entries) if bot.use_shared_profile else [],
        "memory": [
            [
                entry.path,
                entry.description,
                entry.kind,
                entry.status,
                entry.pinned,
                hashlib.sha256(entry.content.encode("utf-8")).hexdigest(),
            ]
            for entry in sorted(memory_entries, key=lambda entry: entry.path)
        ],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def compute_snapshot_stale(
    snapshot: BotSessionSnapshot | None,
    *,
    bot: BotRecord,
    core_memory: BotCuratedMemory,
    shared_profile: BotCuratedMemory,
    memory_entries: Sequence[BotMemoryEntry],
) -> bool:
    """Return whether a frozen session snapshot lags behind current bot memory state."""
    if snapshot is None:
        return False
    if snapshot.fingerprint:
        return snapshot.fingerprint != _memory_snapshot_fingerprint(
            bot=bot,
            core_memory=core_memory,
            shared_profile=shared_profile,
            memory_entries=memory_entries,
        )
    if snapshot.bot_id != bot.id:
        return True
    if snapshot.use_shared_profile != bot.use_shared_profile:
        return True
    if snapshot.core_updated_at != core_memory.updated_at:
        return True
    if bot.use_shared_profile and snapshot.shared_profile_updated_at != shared_profile.updated_at:
        return True
    if snapshot.memory_updated_at != _latest_memory_updated_at(memory_entries):
        return True
    return False


def build_and_freeze_bot_snapshot(
    *,
    bot_store: BotStore,
    owner_id: str | None,
    bot: BotRecord,
    session_id: str,
    project_store: ProjectStore | None = None,
    persist: bool = True,
) -> BotSessionSnapshot:
    """Build and optionally persist a frozen resident snapshot for ``session_id``."""
    core_memory = bot_store.get_core_memory_readonly(owner_id, bot.id)
    shared_profile = (
        bot_store.get_shared_profile_readonly(owner_id)
        if bot.use_shared_profile
        else BotCuratedMemory()
    )
    memory_entries = bot_store.list_memory_readonly(owner_id, bot.id)
    roster = bot_store.list_bots_readonly(owner_id)
    linked_projects: list[Project] = []
    if project_store is not None and bot.linked_project_ids:
        for project_id in bot.linked_project_ids:
            project = project_store.get(project_id, user_id=owner_id)
            if project is not None:
                linked_projects.append(project)
    rendered = build_bot_system_instructions(
        bot,
        memory_entries=memory_entries,
        roster=roster,
        linked_projects=linked_projects,
        core_memory=core_memory,
        shared_profile=shared_profile,
    )
    snapshot = BotSessionSnapshot(
        session_id=session_id,
        bot_id=bot.id,
        rendered=rendered,
        core_updated_at=core_memory.updated_at,
        shared_profile_updated_at=shared_profile.updated_at,
        memory_updated_at=_latest_memory_updated_at(memory_entries),
        use_shared_profile=bot.use_shared_profile,
        frozen_at=int(time.time()),
        fingerprint=_memory_snapshot_fingerprint(
            bot=bot,
            core_memory=core_memory,
            shared_profile=shared_profile,
            memory_entries=memory_entries,
        ),
    )
    if persist:
        return bot_store.save_session_snapshot(owner_id, snapshot)
    return snapshot


def effective_parent_hop_depth(
    source_session_id: str | None,
    exchanges: Sequence[BotExchangeRecord],
    *,
    latest_human_message_at: int | None,
) -> int:
    """Return the active hop depth for a session, resetting after a newer human message."""
    if not source_session_id:
        return 0
    depth = 0
    for ex in exchanges:
        if ex.kind != "bot_to_bot":
            continue
        if ex.target_session_id != source_session_id:
            continue
        if ex.status in _INERT_EXCHANGE_STATUSES:
            continue
        if latest_human_message_at is not None and ex.created_at < latest_human_message_at:
            continue
        if ex.hop_depth > depth:
            depth = ex.hop_depth
    return depth


def validate_bot_hop(
    *,
    source_bot: BotRecord,
    target_bot: BotRecord,
    next_hop_depth: int,
    recent_exchanges: Sequence[BotExchangeRecord],
    now_ts: int,
) -> tuple[bool, str | None]:
    """Validate self-delegation, peer allowlist, hop depth cap, and hourly rate limit."""
    if source_bot.id == target_bot.id:
        return False, f"Bot {source_bot.slug!r} cannot delegate to itself."
    if (
        source_bot.allowed_peer_bot_ids is not None
        and target_bot.id not in source_bot.allowed_peer_bot_ids
    ):
        return (
            False,
            f"Bot {source_bot.slug!r} is not allowed to delegate to {target_bot.slug!r}.",
        )
    effective_max = min(source_bot.max_hop_depth, MAX_BOT_HOP_DEPTH)
    if next_hop_depth < 0 or next_hop_depth > effective_max:
        return (
            False,
            f"Delegation hop depth {next_hop_depth} exceeds limit {effective_max}.",
        )
    window_start = now_ts - 3600
    recent_hops = sum(
        1
        for ex in recent_exchanges
        if ex.kind == "bot_to_bot"
        and ex.status != "refused"
        and window_start <= ex.created_at <= now_ts
    )
    if recent_hops >= MAX_BOT_HOPS_PER_HOUR:
        return (
            False,
            f"Bot delegation rate limit exceeded ({MAX_BOT_HOPS_PER_HOUR} hops per hour).",
        )
    return True, None


class BotInstructionsProvider:
    """Session instructions provider serving frozen snapshots for bot-bound sessions."""

    def __init__(
        self,
        *,
        bot_store: BotStore,
        conversation_store: ConversationStore,
        permission_store: PermissionStore | None = None,
        project_store: ProjectStore | None = None,
    ) -> None:
        self._bot_store = bot_store
        self._conversation_store = conversation_store
        self._permission_store = permission_store
        self._project_store = project_store

    def applies(self, conversation: Conversation) -> bool:
        """Return whether *conversation* carries a bot identity label."""
        return bool((conversation.labels or {}).get(BOT_ID_LABEL_KEY))

    def current_instructions(self, conversation: Conversation) -> str | None:
        """Return the frozen snapshot for *conversation*, building & freezing it on first init."""
        labels = conversation.labels or {}
        bot_id = labels.get(BOT_ID_LABEL_KEY)
        if not bot_id:
            return None
        owner_id = session_owner_id(self._conversation_store, self._permission_store, conversation)
        if labels.get(BOT_NO_MEMORY_LABEL_KEY) == "1":
            # Isolated remote-channel sessions never read private memory, profile,
            # projects or the bot roster into their prompt.
            bot = self._bot_store.get_bot_readonly(owner_id, bot_id)
            if bot is None:
                return None
            return build_bot_system_instructions(
                bot,
                memory_entries=(),
                roster=(bot,),
                linked_projects=(),
                core_memory=BotCuratedMemory(),
                shared_profile=BotCuratedMemory(),
            )
        existing_snap = self._bot_store.get_session_snapshot_readonly(owner_id, conversation.id)
        if existing_snap is not None and existing_snap.bot_id == bot_id:
            return existing_snap.rendered
        bot = self._bot_store.get_bot_readonly(owner_id, bot_id)
        if bot is None:
            return None
        snapshot = build_and_freeze_bot_snapshot(
            bot_store=self._bot_store,
            owner_id=owner_id,
            bot=bot,
            session_id=conversation.id,
            project_store=self._project_store,
            persist=False,
        )
        try:
            self._bot_store.save_session_snapshot(owner_id, snapshot)
        except Exception:
            _logger.debug(
                "Could not persist frozen bot snapshot for session %s; returning rendered prompt",
                conversation.id,
                exc_info=True,
            )
        return snapshot.rendered


__all__ = [
    "BOT_TEMPLATES",
    "MAX_BOT_HOPS_PER_HOUR",
    "MAX_BOT_HOP_DEPTH",
    "BotInstructionsProvider",
    "build_and_freeze_bot_snapshot",
    "build_bot_delegation_envelope",
    "build_bot_system_instructions",
    "build_project_context_digest",
    "compute_snapshot_stale",
    "effective_parent_hop_depth",
    "validate_bot_hop",
]
