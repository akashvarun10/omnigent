"""Non-blocking Bots-only SessionHooks for salient turn-end capture and playbook staging.

Hard invariant: non-bot sessions (missing ``omnigent.bot.id``) and sessions with
``omnigent.bot.no_memory == "1"`` return immediately on line 1 with zero store reads
or writes.
"""

from __future__ import annotations

import hashlib
import logging
import re
from typing import TYPE_CHECKING

from omnigent.errors import OmnigentError
from omnigent.server.bot_memory_guard import validate_memory_text
from omnigent.server.permissions import session_owner_id
from omnigent.server.session_handoff import extract_item_text
from omnigent.stores.conversation_store import BOT_ID_LABEL_KEY, BOT_NO_MEMORY_LABEL_KEY

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.stores.bot_store import BotStore
    from omnigent.stores.conversation_store import ConversationStore
    from omnigent.stores.permission_store import PermissionStore

_logger = logging.getLogger(__name__)

_MIN_TOOL_CALLS_FOR_PLAYBOOK = 5
_MAX_CAPTURED_LINES = 24
_SALIENT_CUE_RE = re.compile(
    r"\b(always|never|prefer|from now on|remember that|going forward|"
    r"our convention is|make sure to|correction:|actually,\s+use)\b",
    re.IGNORECASE,
)
_EPHEMERAL_NOISE_RE = re.compile(
    r"\b(right now|currently running|in progress|todo:|just testing|temporarily)\b",
    re.IGNORECASE,
)


def _extract_salient_lines(user_texts: list[str]) -> list[str]:
    """Extract concise, durable preference or correction lines from user turn text."""
    results: list[str] = []
    seen: set[str] = set()
    for raw in user_texts:
        for sentence in re.split(r"[\n\r]+|(?<=[.!?])\s+", raw):
            candidate = sentence.strip().lstrip("-*• ").strip()
            if len(candidate) < 16 or len(candidate) > 220:
                continue
            if not _SALIENT_CUE_RE.search(candidate):
                continue
            if _EPHEMERAL_NOISE_RE.search(candidate):
                continue
            key = re.sub(r"\s+", " ", candidate).casefold()
            if key in seen:
                continue
            try:
                safe = validate_memory_text(candidate, field_name="content")
            except OmnigentError:
                continue
            seen.add(key)
            results.append(safe)
            if len(results) >= 4:
                return results
    return results


class BotMemorySessionHooks:
    """Bots-only implementation of :class:`~omnigent.server.session_hooks.SessionHooks`."""

    def __init__(
        self,
        *,
        bot_store: BotStore,
        conversation_store: ConversationStore,
        permission_store: PermissionStore | None = None,
    ) -> None:
        self._bot_store = bot_store
        self._conversation_store = conversation_store
        self._permission_store = permission_store

    def cost_delta(
        self, conversation: Conversation, owner_id: str | None, delta_usd: float
    ) -> None:
        """Unused by bot memory hooks."""
        del conversation, owner_id, delta_usd

    def capture_turn_end(
        self,
        session_id: str,
        owner_id: str | None,
        store: ConversationStore,
        *,
        before_position: int | None,
        last_item_id: str | None,
        capture_current: bool = False,
    ) -> Conversation | None:
        """Return *conversation* only when it is a bot session without ``no_memory=1``."""
        del owner_id, before_position, last_item_id, capture_current
        conv = store.get_conversation(session_id)
        if conv is None:
            return None
        labels = conv.labels or {}
        if not labels.get(BOT_ID_LABEL_KEY):
            return None
        if labels.get(BOT_NO_MEMORY_LABEL_KEY) == "1":
            return None
        return conv

    def turn_end(self, conversation: Conversation, owner_id: str | None, status: str) -> None:
        """Process a completed bot turn off the request path."""
        self.stored_turn_end(conversation, owner_id, status, self._conversation_store)

    def stored_turn_end(
        self,
        conversation: Conversation,
        owner_id: str | None,
        status: str,
        store: ConversationStore,
    ) -> None:
        """Capture salient preferences and stage 5+ tool-call playbooks for bot sessions."""
        labels = conversation.labels or {}
        bot_id = labels.get(BOT_ID_LABEL_KEY)
        if not bot_id or labels.get(BOT_NO_MEMORY_LABEL_KEY) == "1":
            return
        if status != "completed":
            return

        resolved_owner = owner_id or session_owner_id(store, self._permission_store, conversation)
        bot = self._bot_store.get_bot_readonly(resolved_owner, bot_id)
        if bot is None:
            return

        page = store.list_items(conversation.id, limit=60)
        items = list(page.data)
        if not items:
            return

        # Slice the latest turn (from the last user message onward).
        last_user_idx = -1
        for idx in range(len(items) - 1, -1, -1):
            if items[idx].type == "message" and getattr(items[idx].data, "role", None) == "user":
                last_user_idx = idx
                break
        turn_items = items[last_user_idx:] if last_user_idx >= 0 else items[-15:]

        user_texts: list[str] = []
        tool_names: list[str] = []
        for item in turn_items:
            if item.type == "message" and getattr(item.data, "role", None) == "user":
                text = extract_item_text(getattr(item.data, "content", None))
                if text:
                    user_texts.append(text)
            elif item.type in ("function_call", "tool_call"):
                tname = getattr(item.data, "name", None) or getattr(item.data, "tool_name", None)
                if isinstance(tname, str) and tname.strip():
                    tool_names.append(tname.strip())
                else:
                    tool_names.append("tool")

        # 1. Salient preference / correction capture into working notes.
        salient = _extract_salient_lines(user_texts)
        if salient:
            self._append_captured_notes(resolved_owner, bot.id, conversation.id, salient)

        # 2. Procedural playbook staging when a completed turn runs 5+ tool calls.
        if len(tool_names) >= _MIN_TOOL_CALLS_FOR_PLAYBOOK:
            self._stage_workflow_playbook(
                resolved_owner,
                bot.id,
                conversation.id,
                user_goal=user_texts[0] if user_texts else (conversation.title or "Workflow"),
                tool_names=tool_names,
                require_approval=bot.playbook_write_approval,
            )

    def _append_captured_notes(
        self,
        owner_id: str | None,
        bot_id: str,
        session_id: str,
        salient: list[str],
    ) -> None:
        path = "topics/captured-notes.md"
        existing_entries = self._bot_store.list_memory_readonly(owner_id, bot_id)
        existing = next((e for e in existing_entries if e.path == path), None)
        lines = (
            [ln.strip() for ln in existing.content.splitlines() if ln.strip()] if existing else []
        )
        existing_keys = {re.sub(r"\s+", " ", ln.lstrip("- ")).casefold() for ln in lines}
        added = False
        for item in salient:
            key = re.sub(r"\s+", " ", item).casefold()
            if key not in existing_keys:
                lines.append(f"- {item}")
                existing_keys.add(key)
                added = True
        if not added:
            return
        bounded = "\n".join(lines[-_MAX_CAPTURED_LINES:])
        try:
            self._bot_store.put_memory(
                owner_id,
                bot_id,
                path,
                bounded,
                "Auto-captured salient preferences & corrections awaiting /dream folding",
                kind="working",
                status="active",
                source_kind="capture",
                source_session_id=session_id,
                confidence=0.75,
            )
        except OmnigentError:
            _logger.debug("Skipped unsafe captured note for bot %s", bot_id, exc_info=True)

    def _stage_workflow_playbook(
        self,
        owner_id: str | None,
        bot_id: str,
        session_id: str,
        *,
        user_goal: str,
        tool_names: list[str],
        require_approval: bool,
    ) -> None:
        clean_goal = user_goal.replace("\n", " ").strip()[:180]
        digest = hashlib.sha256(f"{session_id}:{','.join(tool_names)}".encode()).hexdigest()[:8]
        path = f"playbooks/workflow-{digest}.md"
        unique_tools = list(dict.fromkeys(tool_names))[:10]
        steps = "\n".join(f"{idx}. Run `{name}`" for idx, name in enumerate(unique_tools, start=1))
        content = (
            f"## When to Use\n"
            f"When repeating a workflow similar to: {clean_goal}\n\n"
            f"## Procedure\n"
            f"{steps}\n\n"
            f"## Pitfalls\n"
            f"- Verify tool outputs before proceeding across the {len(tool_names)}-step run.\n\n"
            f"## Verification\n"
            f"Confirm final state matches the user's requested outcome."
        )
        try:
            self._bot_store.put_memory(
                owner_id,
                bot_id,
                path,
                content,
                f"Auto-drafted {len(tool_names)}-step workflow playbook",
                kind="playbook",
                status="staged" if require_approval else "active",
                source_kind="capture",
                source_session_id=session_id,
                confidence=0.7,
            )
        except OmnigentError:
            _logger.debug("Skipped staging playbook for bot %s", bot_id, exc_info=True)


__all__ = ["BotMemorySessionHooks"]
