"""4-stage offline /dream memory consolidator for Omnigent Bots (Bots-Only)."""

from __future__ import annotations

import re
import time
import uuid
from typing import TYPE_CHECKING, Literal

from omnigent.errors import OmnigentError
from omnigent.server.bot_memory_guard import (
    BOT_CORE_CHAR_LIMIT,
    curated_char_count,
    curated_usage_percent,
    validate_memory_text,
)
from omnigent.server.session_handoff import extract_item_text
from omnigent.stores.bot_store import BotDreamMutation, BotDreamRunRecord

if TYPE_CHECKING:
    from omnigent.stores.bot_store import BotStore
    from omnigent.stores.conversation_store import ConversationStore

_CONTRADICTION_RE = re.compile(
    r"\b(no longer|deprecated|do not use|don't use|switched away from|replaced by)\b",
    re.IGNORECASE,
)


class BotDreamConsolidator:
    """Offline 4-stage consolidator: verify, topic-fold, promote/demote, prune & audit."""

    def __init__(
        self,
        *,
        bot_store: BotStore,
        conversation_store: ConversationStore,
    ) -> None:
        self._bot_store = bot_store
        self._conversation_store = conversation_store

    def run(
        self,
        owner_id: str | None,
        bot_id: str,
        *,
        trigger: Literal["manual", "scheduled", "hook"] = "manual",
    ) -> BotDreamRunRecord:
        """Execute all 4 consolidation stages for ``bot_id`` and record an undoable audit log."""
        started_at = int(time.time())
        bot = self._bot_store.get_bot(owner_id, bot_id)
        if bot is None:
            raise ValueError(f"Bot {bot_id!r} not found")

        entries = self._bot_store.list_memory_readonly(owner_id, bot.id)
        core = self._bot_store.get_core_memory_readonly(owner_id, bot.id)
        mutations: list[BotDreamMutation] = []

        # Collect recent transcript lines across this bot's sessions for ground-truth verification.
        bot_sids = [sid for sid in [bot.home_session_id, *bot.thread_session_ids] if sid]
        recent_transcript_lines: list[str] = []
        for sid in bot_sids[:8]:
            page = self._conversation_store.list_items(sid, limit=40)
            for item in page.data:
                if item.type != "message":
                    continue
                txt = extract_item_text(getattr(item.data, "content", None)).strip()
                if txt:
                    recent_transcript_lines.append(txt)

        # Stage 1: Verify active/working entries against recent raw transcripts.
        contradiction_lines = [
            ln for ln in recent_transcript_lines if _CONTRADICTION_RE.search(ln)
        ]
        for entry in entries:
            if entry.status != "active" or entry.kind == "playbook":
                continue
            if contradiction_lines and not entry.pinned:
                tokens = {
                    tok.casefold()
                    for tok in re.findall(r"[A-Za-z0-9_]{5,}", entry.content)
                }
                hit_line = next(
                    (
                        ln
                        for ln in contradiction_lines
                        if len(
                            tokens
                            & {t.casefold() for t in re.findall(r"[A-Za-z0-9_]{5,}", ln)}
                        )
                        >= 2
                    ),
                    None,
                )
                if hit_line is not None and "[Dream check:" not in entry.content:
                    note = f"\n\n[Dream check: transcript updated — {hit_line[:160]}]"
                    updated_text = f"{entry.content.rstrip()}{note}"
                    try:
                        self._bot_store.put_memory(
                            owner_id,
                            bot.id,
                            entry.path,
                            updated_text,
                            entry.description,
                            kind=entry.kind,
                            status=entry.status,
                            source_kind="dream",
                            last_verified_at=started_at,
                        )
                        mutations.append(
                            BotDreamMutation(
                                path=entry.path,
                                action="corrected",
                                summary="Flagged potential contradiction from recent transcript",
                                before_content=entry.content,
                                after_content=updated_text,
                                before_status=entry.status,
                                after_status=entry.status,
                            )
                        )
                    except OmnigentError:
                        pass

        # Re-read entries after Stage 1.
        entries = self._bot_store.list_memory_readonly(owner_id, bot.id)

        # Stage 2: Topic-Fold working captures into topics/consolidated.md (anti-bloat cap).
        working_entries = [
            e for e in entries if e.kind == "working" and e.status == "active" and not e.pinned
        ]
        if working_entries:
            raw_source_chars = sum(len(e.content) for e in working_entries)
            existing_consolidated = next(
                (e for e in entries if e.path == "topics/consolidated.md"), None
            )
            folded_lines: list[str] = []
            seen_keys: set[str] = set()
            if existing_consolidated is not None:
                for ln in existing_consolidated.content.splitlines():
                    s = ln.strip()
                    if s:
                        key = re.sub(r"\s+", " ", s.lstrip("- ")).casefold()
                        seen_keys.add(key)
                        folded_lines.append(s)
            for w in working_entries:
                for ln in w.content.splitlines():
                    s = ln.strip()
                    if not s:
                        continue
                    key = re.sub(r"\s+", " ", s.lstrip("- ")).casefold()
                    if key not in seen_keys:
                        seen_keys.add(key)
                        folded_lines.append(s if s.startswith("- ") else f"- {s}")
            # Enforce anti-bloat cap: folded additions never exceed raw source size.
            base_len = len(existing_consolidated.content) if existing_consolidated else 0
            max_total = base_len + raw_source_chars + 32
            folded_text = "\n".join(folded_lines)[:max_total].strip()
            if folded_text:
                try:
                    validate_memory_text(folded_text, field_name="content")
                    before_c = existing_consolidated.content if existing_consolidated else None
                    if before_c != folded_text:
                        self._bot_store.put_memory(
                            owner_id,
                            bot.id,
                            "topics/consolidated.md",
                            folded_text,
                            "Dream-folded durable notes from recent bot turns",
                            kind="topic",
                            status="active",
                            source_kind="dream",
                            last_verified_at=started_at,
                        )
                        mutations.append(
                            BotDreamMutation(
                                path="topics/consolidated.md",
                                action="folded",
                                summary=f"Folded {len(working_entries)} working note(s)",
                                before_content=before_c,
                                after_content=folded_text,
                                before_status=(
                                    existing_consolidated.status if existing_consolidated else None
                                ),
                                after_status="active",
                            )
                        )
                    for w in working_entries:
                        self._bot_store.set_memory_status(owner_id, bot.id, w.path, "archived")
                        mutations.append(
                            BotDreamMutation(
                                path=w.path,
                                action="folded",
                                summary="Archived working capture after folding into consolidated",
                                before_content=w.content,
                                after_content=w.content,
                                before_status=w.status,
                                after_status="archived",
                            )
                        )
                except OmnigentError:
                    pass

        # Stage 3: Demote overly verbose core entries (>320 chars) into topics/core-overflow.md.
        if core.entries:
            verbose = [item for item in core.entries if len(item) > 320]
            if verbose:
                kept = [item for item in core.entries if len(item) <= 320]
                overflow_text = "\n\n".join(f"- {item}" for item in verbose)
                try:
                    self._bot_store.put_memory(
                        owner_id,
                        bot.id,
                        "topics/core-overflow.md",
                        overflow_text,
                        "Verbose rules demoted from core memory to preserve prompt budget",
                        kind="topic",
                        status="active",
                        source_kind="dream",
                        last_verified_at=started_at,
                    )
                    self._bot_store.put_core_memory(owner_id, bot.id, kept)
                    mutations.append(
                        BotDreamMutation(
                            path="topics/core-overflow.md",
                            action="demoted",
                            summary=f"Demoted {len(verbose)} verbose core rule(s) to topics",
                            before_content=None,
                            after_content=overflow_text,
                            before_status=None,
                            after_status="active",
                        )
                    )
                except OmnigentError:
                    pass
        # Promote short pinned topic rules into core if core has ample headroom (<80%).
        core_after = self._bot_store.get_core_memory_readonly(owner_id, bot.id)
        if curated_usage_percent(curated_char_count(core_after.entries), BOT_CORE_CHAR_LIMIT) < 80:
            existing_core_keys = {re.sub(r"\s+", " ", c).casefold() for c in core_after.entries}
            for entry in entries:
                if (
                    entry.status == "active"
                    and entry.pinned
                    and entry.kind in ("topic", "fact")
                    and len(entry.content) <= 180
                    and "\n" not in entry.content
                ):
                    key = re.sub(r"\s+", " ", entry.content).casefold()
                    if key not in existing_core_keys:
                        try:
                            self._bot_store.patch_core_memory(
                                owner_id, bot.id, action="add", content=entry.content
                            )
                            existing_core_keys.add(key)
                            mutations.append(
                                BotDreamMutation(
                                    path=entry.path,
                                    action="promoted",
                                    summary="Promoted short pinned rule into core memory",
                                    before_content=entry.content,
                                    after_content=entry.content,
                                    before_status=entry.status,
                                    after_status="active",
                                )
                            )
                        except OmnigentError:
                            break

        # Stage 4: Prune expired unpinned entries (pinned entries are immune).
        entries = self._bot_store.list_memory_readonly(owner_id, bot.id)
        for entry in entries:
            if (
                entry.status == "active"
                and not entry.pinned
                and entry.expires_at is not None
                and entry.expires_at <= started_at
            ):
                self._bot_store.set_memory_status(owner_id, bot.id, entry.path, "archived")
                mutations.append(
                    BotDreamMutation(
                        path=entry.path,
                        action="pruned",
                        summary="Archived expired unpinned memory entry",
                        before_content=entry.content,
                        after_content=entry.content,
                        before_status=entry.status,
                        after_status="archived",
                    )
                )

        finished_at = int(time.time())
        run_record = BotDreamRunRecord(
            id=f"dream_{uuid.uuid4().hex[:10]}",
            bot_id=bot.id,
            trigger=trigger,
            started_at=started_at,
            finished_at=finished_at,
            entries_checked=len(entries),
            entries_changed=len(mutations),
            mutations=mutations,
        )
        return self._bot_store.record_dream_run(owner_id, bot.id, run_record)


__all__ = ["BotDreamConsolidator"]
