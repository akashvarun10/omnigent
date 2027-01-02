"""Repeated-run skill synthesis for Omnigent Bots.

Groups successful, non-private bot task traces by goal and tool sequence,
creates staged draft playbooks with parameterized inputs and source evidence,
and proposes versioned diffs against existing approved playbooks.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.bot_memory_guard import (
    parameterize_user_values,
    validate_memory_text,
    validate_playbook_template,
)
from omnigent.server.session_handoff import extract_item_text
from omnigent.stores.bot_store import (
    BotMemoryEntry,
    BotPlaybookSourceRef,
    BotRecord,
    BotStore,
)
from omnigent.stores.conversation_store import (
    BOT_ID_LABEL_KEY,
    BOT_NO_MEMORY_LABEL_KEY,
    ConversationStore,
)

if TYPE_CHECKING:
    from omnigent.entities import Conversation, ConversationItem

DEFAULT_MIN_EVIDENCE_RUNS = 2
MAX_EVIDENCE_REFS = 20
MAX_STEPS = 20
_MAX_ITEMS_PER_SESSION = 400
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "at",
        "check",
        "for",
        "from",
        "in",
        "is",
        "me",
        "of",
        "on",
        "please",
        "the",
        "to",
        "what",
        "whats",
        "with",
    }
)
_PLACEHOLDER_RE = re.compile(r"\{\{([A-Za-z0-9_-]+)\}\}")
_FAILED_OUTPUT_RE = re.compile(r"^\s*(?:error|exception|traceback)\b", re.IGNORECASE)


@dataclass
class _TaskTrace:
    bot_id: str
    session_id: str
    turn_index: int
    goal: str
    goal_signature: str
    tool_sequence: tuple[str, ...]
    tool_display: tuple[str, ...]
    tool_argument_keys: dict[str, list[str]] = field(default_factory=dict)
    input_names: list[str] = field(default_factory=list)
    item_ids: list[str] = field(default_factory=list)
    observed_at: int = 0

    @property
    def run_key(self) -> tuple[str, int]:
        return (self.session_id, self.turn_index)


def _clean_label(value: Any, *, limit: int = 80) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.replace("`", "").split())[:limit].strip()


def _parse_argument_keys(arguments: Any) -> list[str]:
    parsed: Any = arguments
    if isinstance(arguments, str):
        stripped = arguments.strip()
        if not stripped:
            return []
        try:
            parsed = json.loads(stripped)
        except ValueError:
            parsed = None
    if not isinstance(parsed, dict):
        return []
    keys: list[str] = []
    for raw_key in parsed:
        key = re.sub(r"[^A-Za-z0-9_-]+", "_", str(raw_key)).strip("_")
        if key and key not in keys:
            keys.append(key[:64])
    return keys[:12]


def _item_failed(item: ConversationItem) -> bool:
    status = str(getattr(item, "status", "") or "").casefold()
    if status in ("failed", "error", "cancelled", "incomplete"):
        return True
    if item.type == "error":
        level = getattr(item.data, "level", None)
        if level != "info":
            return True
    if item.type in ("function_call_output", "tool_result"):
        data = item.data
        if getattr(data, "cancelled", False):
            return True
        output = getattr(data, "output", None)
        if isinstance(output, str) and _FAILED_OUTPUT_RE.match(output):
            return True
    return False


def _conversation_is_private(conversation: Conversation) -> bool:
    labels = conversation.labels or {}
    if labels.get(BOT_NO_MEMORY_LABEL_KEY) == "1":
        return True
    for key, raw_value in labels.items():
        key_lower = key.casefold()
        value_lower = str(raw_value).strip().casefold()
        if "private" in key_lower and value_lower in ("1", "true", "yes", "on", "private"):
            return True
        if ("visibility" in key_lower or "privacy" in key_lower) and value_lower in (
            "private",
            "secret",
            "owner-only",
        ):
            return True
    return False


def _conversation_items(
    conversation_store: ConversationStore, session_id: str
) -> list[ConversationItem]:
    items: list[ConversationItem] = []
    cursor: str | None = None
    for _ in range(3):
        page = conversation_store.list_items(session_id, limit=200, after=cursor)
        items.extend(page.data)
        if not page.has_more or not page.last_id or len(items) >= _MAX_ITEMS_PER_SESSION:
            break
        cursor = page.last_id
    return items[:_MAX_ITEMS_PER_SESSION]


def _goal_signature(goal: str) -> str:
    without_placeholders = _PLACEHOLDER_RE.sub(" param ", goal.casefold())
    cleaned = re.sub(r"[^a-z0-9_-]+", " ", without_placeholders)
    tokens = [token for token in cleaned.split() if token]
    return " ".join(tokens)[:240]


def _path_for_goal(goal: str) -> str:
    without_placeholders = _PLACEHOLDER_RE.sub(" ", goal.casefold())
    tokens = re.findall(r"[a-z0-9]+", without_placeholders)
    selected = [token for token in tokens if token not in _STOPWORDS][:5]
    slug = "-".join(selected)[:48].strip("-")
    if not slug:
        slug = "workflow"
    return f"playbooks/{slug}.md"


def _trace_from_turn(
    *,
    conversation: Conversation,
    bot_id: str,
    owner_id: str | None,
    turn_index: int,
    goal_raw: str,
    tool_names: list[str],
    argument_keys_by_tool: dict[str, list[str]],
    item_ids: list[str],
    observed_at: int,
) -> _TaskTrace | None:
    safe_goal = parameterize_user_values(" ".join(goal_raw.split()), user_id=owner_id)[
        :240
    ].strip()
    if not safe_goal:
        return None
    try:
        safe_goal = validate_memory_text(safe_goal, field_name="content")
    except OmnigentError:
        return None
    display_tools = [_clean_label(name) or "tool" for name in tool_names]
    tool_sequence = tuple(name.casefold() for name in display_tools)
    goal_signature = _goal_signature(safe_goal)
    placeholders = [
        re.sub(r"[^A-Za-z0-9_-]+", "_", match).strip("_")[:64]
        for match in _PLACEHOLDER_RE.findall(safe_goal)
    ]
    input_names: list[str] = []
    for name in [
        *placeholders,
        *[key for keys in argument_keys_by_tool.values() for key in keys],
    ]:
        if name and name not in input_names:
            input_names.append(name)
    if not input_names:
        input_names = ["input"]
    merged_argument_keys: dict[str, list[str]] = {}
    for tool, keys in argument_keys_by_tool.items():
        existing = merged_argument_keys.setdefault(tool, [])
        for key in keys:
            if key not in existing:
                existing.append(key)
    return _TaskTrace(
        bot_id=bot_id,
        session_id=conversation.id,
        turn_index=turn_index,
        goal=safe_goal,
        goal_signature=goal_signature,
        tool_sequence=tool_sequence,
        tool_display=tuple(display_tools),
        tool_argument_keys=merged_argument_keys,
        input_names=input_names,
        item_ids=item_ids[:40],
        observed_at=observed_at,
    )


def extract_bot_task_traces(
    *,
    conversation_store: ConversationStore,
    conversations: list[Conversation],
    bot_id: str,
    owner_id: str | None,
) -> list[_TaskTrace]:
    """Extract successful non-private task traces from the given bot sessions."""
    traces: list[_TaskTrace] = []
    for conversation in conversations:
        labels = conversation.labels or {}
        labeled_bot = labels.get(BOT_ID_LABEL_KEY)
        if labeled_bot and labeled_bot != bot_id:
            continue
        if _conversation_is_private(conversation):
            continue
        items = _conversation_items(conversation_store, conversation.id)
        if not items:
            continue
        turns: list[dict[str, Any]] = []
        current: dict[str, Any] | None = None
        for item in items:
            data = item.data
            is_user_message = (
                item.type == "message"
                and getattr(data, "role", None) == "user"
                and not getattr(data, "is_meta", False)
            )
            if is_user_message:
                if current is not None:
                    turns.append(current)
                current = {
                    "turn_index": len(turns),
                    "goal": extract_item_text(getattr(data, "content", None)),
                    "tools": [],
                    "argument_keys": {},
                    "item_ids": [],
                    "failed": False,
                    "observed_at": item.created_at,
                }
            if current is None:
                continue
            current["item_ids"].append(item.id)
            if _item_failed(item):
                current["failed"] = True
            if item.type in ("function_call", "tool_call"):
                tool_name = getattr(data, "name", None) or getattr(data, "tool_name", None)
                cleaned_tool = _clean_label(tool_name) or "tool"
                current["tools"].append(cleaned_tool)
                keys = _parse_argument_keys(getattr(data, "arguments", None))
                if keys:
                    existing_keys = current["argument_keys"].setdefault(
                        cleaned_tool.casefold(), []
                    )
                    for key in keys:
                        if key not in existing_keys:
                            existing_keys.append(key)
            elif item.type == "message" and getattr(data, "role", None) == "assistant":
                if getattr(data, "interrupted", False):
                    current["failed"] = True
        if current is not None:
            turns.append(current)
        conversation_failed = str(conversation.live_status or "").casefold() in (
            "failed",
            "error",
            "cancelled",
        )
        if conversation_failed and turns:
            turns[-1]["failed"] = True
        for turn in turns:
            if turn["failed"] or not turn["tools"]:
                continue
            trace = _trace_from_turn(
                conversation=conversation,
                bot_id=bot_id,
                owner_id=owner_id,
                turn_index=turn["turn_index"],
                goal_raw=str(turn["goal"] or ""),
                tool_names=list(turn["tools"]),
                argument_keys_by_tool={
                    key: list(value) for key, value in turn["argument_keys"].items()
                },
                item_ids=list(turn["item_ids"]),
                observed_at=int(turn["observed_at"] or 0),
            )
            if trace is not None:
                traces.append(trace)
    return traces


def _unique_in_order(values: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if value and value not in seen:
            seen.add(value)
            result.append(value)
    return result


def _unified_diff(old_content: str, new_content: str, *, old_label: str, new_label: str) -> str:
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


def _source_ref_from_trace(trace: _TaskTrace) -> BotPlaybookSourceRef:
    return BotPlaybookSourceRef(
        session_id=trace.session_id,
        turn_index=trace.turn_index,
        item_ids=list(trace.item_ids[:10]),
        goal=trace.goal,
        observed_at=trace.observed_at,
        tool_sequence=list(trace.tool_display),
    )


class BotPlaybookSynthesizer:
    """Create staged draft playbooks from repeated successful bot runs."""

    def __init__(
        self,
        *,
        bot_store: BotStore,
        conversation_store: ConversationStore,
    ) -> None:
        self._bot_store = bot_store
        self._conversation_store = conversation_store

    def generate(
        self,
        owner_id: str | None,
        bot_id: str,
        *,
        conversations: list[Conversation],
        min_runs: int = DEFAULT_MIN_EVIDENCE_RUNS,
        max_suggestions: int = 5,
    ) -> dict[str, Any]:
        bot = self._bot_store.get_bot(owner_id, bot_id)
        if bot is None:
            raise OmnigentError(f"Bot {bot_id!r} not found", code=ErrorCode.NOT_FOUND)
        minimum_runs = max(DEFAULT_MIN_EVIDENCE_RUNS, min_runs)
        traces = extract_bot_task_traces(
            conversation_store=self._conversation_store,
            conversations=conversations,
            bot_id=bot.id,
            owner_id=owner_id,
        )
        groups: dict[tuple[str, tuple[str, ...]], list[_TaskTrace]] = {}
        for trace in traces:
            key = (trace.goal_signature, trace.tool_sequence)
            groups.setdefault(key, []).append(trace)

        entries = self._bot_store.list_memory_readonly(owner_id, bot.id)
        by_path = {entry.path: entry for entry in entries}
        eligible_groups: list[tuple[str, tuple[str, ...], list[_TaskTrace]]] = []
        for (goal_signature, tool_sequence), group in groups.items():
            unique_runs: dict[tuple[str, int], _TaskTrace] = {}
            for trace in group:
                unique_runs.setdefault(trace.run_key, trace)
            group_traces = list(unique_runs.values())
            if len(group_traces) >= minimum_runs:
                eligible_groups.append((goal_signature, tool_sequence, group_traces))
        eligible_groups.sort(key=lambda item: (-len(item[2]), item[2][0].goal, item[0], item[1]))

        drafts: list[BotMemoryEntry] = []
        created_count = 0
        updated_count = 0
        for goal_signature, tool_sequence, group_traces in eligible_groups[:max_suggestions]:
            existing_draft, draft, was_new = self._synthesize_group(
                owner_id,
                bot,
                goal_signature=goal_signature,
                tool_sequence=tool_sequence,
                group_traces=group_traces,
                by_path=by_path,
            )
            if draft is None:
                continue
            drafts.append(draft)
            by_path[draft.path] = draft
            if existing_draft is not None:
                updated_count += 1
            elif was_new:
                created_count += 1
        draft_dumps = [entry.model_dump() for entry in drafts]
        return {
            "bot_id": bot.id,
            "scanned_runs": len(traces),
            "eligible_groups": len(eligible_groups),
            "created": created_count,
            "updated": updated_count,
            "drafts": draft_dumps,
            "suggestions": draft_dumps,
        }

    def _find_target_playbook(
        self,
        by_path: dict[str, BotMemoryEntry],
        *,
        goal_signature: str,
        tool_sequence: tuple[str, ...],
        derived_path: str,
        fingerprint: str,
    ) -> BotMemoryEntry | None:
        tool_set = {name.casefold() for name in tool_sequence}
        derived_tokens = {
            token
            for token in re.findall(r"[a-z0-9]+", derived_path.casefold())
            if token not in _STOPWORDS and token not in {"playbooks", "md"}
        }
        candidates: list[tuple[int, BotMemoryEntry]] = []
        for entry in by_path.values():
            if (
                entry.kind != "playbook"
                or entry.status != "active"
                or entry.shared_from_bot_id is not None
            ):
                continue
            if entry.fingerprint and entry.fingerprint == fingerprint:
                candidates.append((0, entry))
            elif (
                entry.goal_signature
                and entry.goal_signature == goal_signature
                and {name.casefold() for name in entry.required_tools} == tool_set
            ):
                candidates.append((1, entry))
            elif entry.path == derived_path:
                candidates.append((2, entry))
            else:
                entry_tokens = {
                    token
                    for token in re.findall(r"[a-z0-9]+", entry.path.casefold())
                    if token not in _STOPWORDS and token not in {"playbooks", "md"}
                }
                if not entry.goal_signature and derived_tokens & entry_tokens:
                    candidates.append((3, entry))
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], len(item[1].path), item[1].path))
        return candidates[0][1]

    def _find_existing_draft(
        self,
        by_path: dict[str, BotMemoryEntry],
        *,
        goal_signature: str,
        fingerprint: str,
        target_active: BotMemoryEntry | None,
    ) -> BotMemoryEntry | None:
        matches: list[BotMemoryEntry] = []
        for entry in by_path.values():
            if entry.kind != "playbook" or entry.status != "staged":
                continue
            if entry.fingerprint == fingerprint or (
                target_active is not None
                and entry.target_path == target_active.path
                and entry.goal_signature == goal_signature
            ):
                matches.append(entry)
        if not matches:
            return None
        matches.sort(key=lambda entry: (len(entry.path), entry.path))
        return matches[0]

    def _allocate_draft_path(
        self,
        *,
        target_active: BotMemoryEntry | None,
        derived_path: str,
        fingerprint: str,
        by_path: dict[str, BotMemoryEntry],
        existing_draft: BotMemoryEntry | None,
    ) -> str:
        if existing_draft is not None:
            return existing_draft.path
        if target_active is None:
            candidate = derived_path
            existing = by_path.get(candidate)
            if (
                existing is not None
                and existing.kind == "playbook"
                and existing.status == "staged"
            ):
                if existing.fingerprint and existing.fingerprint != fingerprint:
                    stem, dot, extension = candidate.rpartition(".")
                    candidate = (
                        f"{stem}-{fingerprint[:6]}.{extension}"
                        if dot
                        else f"{candidate}-{fingerprint[:6]}"
                    )
            return candidate
        base_path = target_active.path
        if base_path.endswith(".md"):
            candidate = f"{base_path[:-3]}.draft.md"
            fallback = f"{base_path[:-3]}-{fingerprint[:6]}.draft.md"
        else:
            candidate = f"{base_path}.draft"
            fallback = f"{base_path}-{fingerprint[:6]}.draft"
        conflicting = by_path.get(candidate)
        if (
            conflicting is not None
            and conflicting.status == "staged"
            and conflicting.fingerprint
            and conflicting.fingerprint != fingerprint
        ):
            return fallback
        if conflicting is not None and conflicting.status == "active":
            return fallback
        return candidate

    def _synthesize_group(
        self,
        owner_id: str | None,
        bot: BotRecord,
        *,
        goal_signature: str,
        tool_sequence: tuple[str, ...],
        group_traces: list[_TaskTrace],
        by_path: dict[str, BotMemoryEntry],
    ) -> tuple[BotMemoryEntry | None, BotMemoryEntry | None, bool]:
        representative = max(
            group_traces,
            key=lambda trace: (len(trace.tool_sequence), -trace.observed_at),
        )
        fingerprint = hashlib.sha256(
            f"{goal_signature}\n{'|'.join(tool_sequence)}".encode()
        ).hexdigest()[:16]
        derived_path = _path_for_goal(representative.goal)
        target_active = self._find_target_playbook(
            by_path,
            goal_signature=goal_signature,
            tool_sequence=tool_sequence,
            derived_path=derived_path,
            fingerprint=fingerprint,
        )
        existing_draft = self._find_existing_draft(
            by_path,
            goal_signature=goal_signature,
            fingerprint=fingerprint,
            target_active=target_active,
        )
        draft_path = self._allocate_draft_path(
            target_active=target_active,
            derived_path=derived_path,
            fingerprint=fingerprint,
            by_path=by_path,
            existing_draft=existing_draft,
        )
        source_refs: list[BotPlaybookSourceRef] = []
        seen_refs: set[tuple[str, int, tuple[str, ...]]] = set()
        for prior in existing_draft.source_refs if existing_draft is not None else []:
            key = (prior.session_id, prior.turn_index, tuple(prior.item_ids[:1]))
            if key not in seen_refs:
                seen_refs.add(key)
                source_refs.append(prior)
        for trace in sorted(group_traces, key=lambda item: (item.observed_at, item.session_id)):
            ref = _source_ref_from_trace(trace)
            key = (ref.session_id, ref.turn_index, tuple(ref.item_ids[:1]))
            if key not in seen_refs:
                seen_refs.add(key)
                source_refs.append(ref)
        source_refs = source_refs[:MAX_EVIDENCE_REFS]

        tool_display = _unique_in_order(list(representative.tool_display))[:MAX_STEPS]
        tool_sequence_display: list[str] = []
        for trace in group_traces:
            for tool in trace.tool_display:
                if tool not in tool_sequence_display:
                    tool_sequence_display.append(tool)
        tool_display = _unique_in_order([*tool_display, *tool_sequence_display])[:MAX_STEPS]
        key_by_tool: dict[str, list[str]] = {}
        for trace in group_traces:
            for tool, keys in trace.tool_argument_keys.items():
                existing_keys = key_by_tool.setdefault(tool, [])
                for key in keys:
                    if key not in existing_keys:
                        existing_keys.append(key)
        input_names = _unique_in_order(
            [name for trace in group_traces for name in trace.input_names]
        ) or ["input"]
        steps: list[str] = []
        for index, tool in enumerate(representative.tool_display[:MAX_STEPS], start=1):
            keys = key_by_tool.get(tool.casefold(), [])
            if keys:
                params = ", ".join(f"`{{{{{key}}}}}`" for key in keys)
                steps.append(f"{index}. Run `{tool}` with parameter(s) {params}.")
            else:
                steps.append(f"{index}. Run `{tool}`.")
        success_criteria = [
            f"Confirm the final response answers: {representative.goal}",
            "All recorded steps complete without failed or cancelled tool calls.",
        ]
        placeholder_list = ", ".join(f"`{{{{{name}}}}}`" for name in input_names)
        required_tools = _unique_in_order(list(tool_display))
        content = (
            "## When to Use\n"
            f"Use when the user requests: {representative.goal}\n"
            f"Inputs: {placeholder_list}\n\n"
            "## Procedure\n"
            f"{chr(10).join(steps)}\n\n"
            "## Pitfalls\n"
            f"- Use only the recorded tools: {', '.join(f'`{tool}`' for tool in required_tools)}; "
            "never widen tool access.\n"
            "- Replace parameter placeholders from the current request.\n"
            "- Do not store credentials or private session data.\n\n"
            "## Verification\n" + "\n".join(f"- {criterion}" for criterion in success_criteria)
        )
        try:
            content = validate_playbook_template(content)
            description = validate_memory_text(
                f"Draft skill from {len(source_refs)} distinct runs: {representative.goal}"[:500],
                field_name="description",
                allow_empty=True,
            )
        except OmnigentError:
            return existing_draft, None, False

        confidence = round(min(0.95, 0.55 + 0.12 * max(0, len(source_refs) - 1)), 2)
        if target_active is not None:
            highest_version = max(
                [target_active.version, *[r.version for r in target_active.revisions]]
            )
            next_version = highest_version + 1
            base_version: int | None = target_active.version
            proposed_diff = _unified_diff(
                target_active.content,
                content,
                old_label=f"{target_active.path}@v{target_active.version}",
                new_label=f"{target_active.path}@v{next_version}",
            )
            if not proposed_diff and existing_draft is None:
                return None, None, False
        else:
            next_version = existing_draft.version if existing_draft is not None else 1
            base_version = existing_draft.base_version if existing_draft is not None else None
            proposed_diff = None
        source_session_id = source_refs[0].session_id if source_refs else None
        draft = self._bot_store.put_memory(
            owner_id,
            bot.id,
            draft_path,
            content,
            description,
            kind="playbook",
            status="staged",
            source_kind="capture",
            source_session_id=source_session_id,
            confidence=confidence,
            version=next_version,
            base_version=base_version,
            target_path=target_active.path if target_active is not None else None,
            goal=representative.goal,
            goal_signature=goal_signature,
            fingerprint=fingerprint,
            inputs=input_names,
            steps=[step.split(". ", 1)[1] for step in steps],
            required_tools=required_tools,
            success_criteria=success_criteria,
            source_refs=source_refs,
            proposed_diff=proposed_diff,
        )
        return existing_draft, draft, existing_draft is None


__all__ = [
    "DEFAULT_MIN_EVIDENCE_RUNS",
    "BotPlaybookSynthesizer",
    "extract_bot_task_traces",
]
