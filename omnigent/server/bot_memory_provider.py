"""Optional Hindsight memory adapter for Omnigent Bots (Phase 4, Bots-Only).

Local ``SqlPreference`` + FTS5 remains the zero-dependency default. When a bot
enables ``hindsight_recall_mode`` (``tools``, ``prefetch``, or ``hybrid``) and a
Hindsight backend is configured (via ``HINDSIGHT_API_KEY`` or an injected
:class:`MemoryStore`), this adapter isolates each bot in its own Hindsight bank:

    ``omnigent-w<workspace_id>-bot_<owner>_<bot>-<sha256[:10]>``

If Hindsight is unconfigured or the optional ``omnigent[hindsight]`` package is
not installed, all operations degrade cleanly to safe no-ops without raising.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Literal

from omnigent.db.db_models import current_workspace_id
from omnigent.errors import OmnigentError
from omnigent.stores.memory_store import MemoryActor, MemoryStore
from omnigent.stores.memory_store.hindsight_store import bank_id_for

_logger = logging.getLogger(__name__)

HindsightRecallMode = Literal["off", "tools", "prefetch", "hybrid"]
VALID_HINDSIGHT_RECALL_MODES: frozenset[str] = frozenset({"off", "tools", "prefetch", "hybrid"})


def bot_memory_actor(owner_id: str | None, bot_id: str) -> MemoryActor:
    """Return a deterministic ``MemoryActor`` scoped to ``(owner_id, bot_id)``."""
    owner = (owner_id or "local").strip() or "local"
    return MemoryActor(type="bot", id=f"{owner}:{bot_id}")


def bot_hindsight_bank_id(
    owner_id: str | None,
    bot_id: str,
    *,
    workspace_id: int | None = None,
) -> str:
    """Return the isolated Hindsight bank identifier for one bot."""
    ws = current_workspace_id() if workspace_id is None else workspace_id
    return bank_id_for(ws, bot_memory_actor(owner_id, bot_id))


class BotMemoryProvider:
    """Optional Hindsight provider wrapper with graceful local-only fallback."""

    def __init__(self, *, store: MemoryStore | None = None) -> None:
        self._store: MemoryStore | None = store
        self._init_attempted = store is not None

    def _resolve_store(self) -> MemoryStore | None:
        if self._init_attempted:
            return self._store
        self._init_attempted = True
        api_key = os.environ.get("HINDSIGHT_API_KEY", "").strip()
        if not api_key:
            return None
        api_url = os.environ.get("HINDSIGHT_API_URL", "").strip() or None
        try:
            from omnigent.stores.memory_store.hindsight_store import (
                HindsightMemoryStore,
                create_hindsight_client,
            )

            client = create_hindsight_client(api_url, api_key)
            self._store = HindsightMemoryStore(client)
        except (OmnigentError, ImportError, OSError, RuntimeError) as exc:
            _logger.debug("Hindsight bot memory provider unavailable: %s", exc)
            self._store = None
        return self._store

    @property
    def is_available(self) -> bool:
        """True when a Hindsight-compatible store is configured and ready."""
        return self._resolve_store() is not None

    def status(
        self,
        owner_id: str | None,
        bot_id: str,
        recall_mode: HindsightRecallMode,
    ) -> dict[str, Any]:
        """Return observability status for this bot's memory provider."""
        available = self.is_available
        return {
            "provider": "hindsight" if (available and recall_mode != "off") else "local",
            "hindsight_available": available,
            "recall_mode": recall_mode,
            "bank_id": bot_hindsight_bank_id(owner_id, bot_id),
        }

    def sync_entry(
        self,
        owner_id: str | None,
        bot_id: str,
        *,
        path: str,
        content: str,
        recall_mode: HindsightRecallMode,
    ) -> bool:
        """Mirror a bot memory entry into the bot's isolated Hindsight bank."""
        if recall_mode == "off":
            return False
        store = self._resolve_store()
        if store is None:
            return False
        actor = bot_memory_actor(owner_id, bot_id)
        try:
            store.write(actor, path, content)
            return True
        except (OmnigentError, OSError, RuntimeError) as exc:
            _logger.warning("Failed to sync bot memory %s to Hindsight: %s", path, exc)
            return False

    def prefetch(
        self,
        owner_id: str | None,
        bot_id: str,
        *,
        query: str,
        recall_mode: HindsightRecallMode,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        """Prefetch semantically related hits when recall_mode is prefetch or hybrid."""
        if recall_mode not in ("prefetch", "hybrid") or not query.strip():
            return []
        store = self._resolve_store()
        if store is None:
            return []
        actor = bot_memory_actor(owner_id, bot_id)
        try:
            hits = store.search(actor, query, limit=max(1, min(limit, 20)))
        except (OmnigentError, OSError, RuntimeError) as exc:
            _logger.warning("Hindsight prefetch failed for bot %s: %s", bot_id, exc)
            return []
        return [
            {
                "path": hit.entry.path,
                "snippet": hit.entry.content[:240],
                "score": hit.score,
                "updated_at": hit.entry.updated_at,
                "source": "hindsight",
            }
            for hit in hits
        ]


__all__ = [
    "VALID_HINDSIGHT_RECALL_MODES",
    "BotMemoryProvider",
    "HindsightRecallMode",
    "bot_hindsight_bank_id",
    "bot_memory_actor",
]
