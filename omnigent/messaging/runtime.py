"""Automatic thread-bound replies and the bounded delivery retry worker."""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from omnigent.messaging.adapters import get_adapter
from omnigent.messaging.adapters.common import truncate_text
from omnigent.messaging.contracts import Operation, OutboundMessage
from omnigent.messaging.delivery import (
    OutboundTransport,
    attempt_due_deliveries,
)
from omnigent.messaging.identity import (
    MESSAGING_REPLY_SESSION_LABEL_KEY,
    MESSAGING_REPLY_THREAD_LABEL_KEY,
    sanitize_remote_content,
)
from omnigent.messaging.store import (
    ChannelUnavailableError,
    DeliveryConflictError,
    DeliveryRateLimitError,
    MessagingStore,
)
from omnigent.messaging.transport import HttpChannelTransport
from omnigent.server.feature_flags import Feature
from omnigent.server.session_hooks import register_session_hooks

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.stores.conversation_store import ConversationStore

_logger = logging.getLogger(__name__)
_POLL_SECONDS = 5.0
_RETRY_BASE_SECONDS = 0.05


class MessagingReplyHooks:
    """Session hooks that enqueue one thread-bound reply for a remote turn."""

    def __init__(
        self,
        *,
        messaging_store: MessagingStore,
        enabled: Callable[[], bool],
        notify: Callable[[], None],
        conversation_store: ConversationStore | None = None,
    ) -> None:
        self._store = messaging_store
        self._enabled = enabled
        self._notify = notify
        self._conversation_store = conversation_store

    def cost_delta(
        self, conversation: Conversation, owner_id: str | None, delta_usd: float
    ) -> None:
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
        del owner_id, before_position, last_item_id, capture_current
        if not self._enabled():
            return None
        conversation = store.get_conversation(session_id)
        if conversation is None:
            return None
        if (conversation.labels or {}).get(MESSAGING_REPLY_SESSION_LABEL_KEY) != "1":
            return None
        return conversation

    def turn_end(self, conversation: Conversation, owner_id: str | None, status: str) -> None:
        if self._conversation_store is not None:
            self.stored_turn_end(conversation, owner_id, status, self._conversation_store)

    def stored_turn_end(
        self,
        conversation: Conversation,
        owner_id: str | None,
        status: str,
        store: ConversationStore,
    ) -> None:
        if not self._enabled() or status != "completed":
            return
        labels = conversation.labels or {}
        if labels.get(MESSAGING_REPLY_SESSION_LABEL_KEY) != "1":
            return
        thread_id = labels.get(MESSAGING_REPLY_THREAD_LABEL_KEY)
        thread = (
            self._store.get_thread_by_id(thread_id)
            if isinstance(thread_id, str) and thread_id
            else None
        )
        if thread is None:
            thread = self._store.latest_thread_for_session(conversation.id)
        if thread is None:
            return
        channel = self._store.get_channel_by_id(thread.channel_id)
        if channel is None or channel.status != "active":
            return
        if owner_id is not None and channel.owner_user_id != owner_id:
            return
        pairing = self._store.get_pairing_by_id(thread.pairing_id)
        if pairing is None or pairing.status != "active":
            return
        if not channel.settings.replies_enabled:
            return
        adapter = get_adapter(channel.provider)
        if not adapter.capabilities.outbound_text_replies:
            return
        page = store.list_items(conversation.id, limit=60)
        items = list(page.data)
        last_user_idx = -1
        for idx in range(len(items) - 1, -1, -1):
            item = items[idx]
            if item.type == "message" and getattr(item.data, "role", None) == "user":
                last_user_idx = idx
                break
        if last_user_idx < 0:
            return
        from omnigent.server.session_handoff import extract_item_text

        user_text = extract_item_text(getattr(items[last_user_idx].data, "content", None)).strip()
        if not user_text.startswith("<omni_remote_message"):
            return
        assistant_items = [
            item
            for item in items[last_user_idx + 1 :]
            if item.type == "message" and getattr(item.data, "role", None) == "assistant"
        ]
        texts = [
            text
            for item in assistant_items
            if (text := extract_item_text(getattr(item.data, "content", None)).strip())
        ]
        if not texts:
            return
        reply_text = sanitize_remote_content("\n\n".join(texts), channel.settings)
        if not reply_text:
            return
        max_chars = min(
            channel.settings.max_text_chars or adapter.capabilities.max_text_chars,
            adapter.capabilities.max_text_chars,
        )
        reply_text = truncate_text(reply_text, max_chars)
        last_assistant = assistant_items[-1]
        delivery_key = (
            "reply:"
            + hashlib.sha256(f"{conversation.id}:{last_assistant.id}".encode()).hexdigest()[:48]
        )
        message = OutboundMessage(
            operation=Operation.REPLY,
            external_workspace_id=channel.external_workspace_id,
            external_channel_id=channel.external_channel_id,
            thread_key=thread.thread_key,
            text=reply_text,
            delivery_key=delivery_key,
            reply_to_message_id=thread.thread_key,
        )
        try:
            self._store.enqueue_delivery(
                channel.owner_user_id,
                channel_id=channel.id,
                message=message,
                pairing_id=thread.pairing_id,
            )
        except (ChannelUnavailableError, DeliveryConflictError, DeliveryRateLimitError):
            _logger.info("Skipped automatic messaging reply for session %s", conversation.id)
            return
        except Exception:
            _logger.warning(
                "Could not enqueue automatic messaging reply for session %s",
                conversation.id,
                exc_info=True,
            )
            return
        self._notify()


class MessagingRuntime:
    """Lazily started reply hook and delivery worker, active only while the flag is on."""

    def __init__(
        self,
        app: Any,
        store: MessagingStore,
        *,
        conversation_store: ConversationStore | None = None,
        poll_seconds: float = _POLL_SECONDS,
    ) -> None:
        self.app = app
        self.store = store
        self._conversation_store = conversation_store
        self._poll_seconds = poll_seconds
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._unregister: Callable[[], None] | None = None
        self._http_transport: HttpChannelTransport | None = None

    def feature_enabled(self) -> bool:
        flags = getattr(self.app.state, "feature_flags", None)
        return bool(flags is not None and flags.enabled(Feature.UNIVERSAL_MESSAGING))

    def transport(self) -> OutboundTransport:
        injected = getattr(self.app.state, "messaging_transport", None)
        if injected is not None:
            return injected
        with self._lock:
            if self._http_transport is None:
                self._http_transport = HttpChannelTransport()
            return self._http_transport

    def ensure_started(self) -> bool:
        if not self.feature_enabled():
            return False
        with self._lock:
            if self._unregister is None:
                hooks = MessagingReplyHooks(
                    messaging_store=self.store,
                    enabled=self.feature_enabled,
                    notify=self.notify,
                    conversation_store=self._conversation_store,
                )
                self._unregister = register_session_hooks(hooks)
            if self._thread is None or not self._thread.is_alive():
                thread = threading.Thread(
                    target=self._run,
                    name="messaging-delivery",
                    daemon=True,
                )
                self._thread = thread
                thread.start()
        self._wake.set()
        return True

    def notify(self) -> None:
        if not self.feature_enabled():
            return
        self.ensure_started()
        self._wake.set()

    def run_once(self) -> None:
        attempt_due_deliveries(
            self.store,
            transport=self.transport(),
            limit=20,
        )

    def _wait_seconds(self, next_due: int | None) -> float:
        now = time.time()
        if next_due is None:
            return self._poll_seconds
        remaining = next_due - now
        if remaining <= 0:
            return _RETRY_BASE_SECONDS
        return min(max(_RETRY_BASE_SECONDS, remaining), self._poll_seconds)

    def _run(self) -> None:
        try:
            while not self._stop.is_set() and self.feature_enabled():
                self._wake.clear()
                next_due: int | None = None
                try:
                    self.run_once()
                    next_due = self.store.next_delivery_due_at()
                except Exception:
                    _logger.warning("Messaging delivery worker pass failed", exc_info=True)
                timeout = self._wait_seconds(next_due)
                self._wake.wait(timeout)
        finally:
            with self._lock:
                self._thread = None
                unregister, self._unregister = self._unregister, None
            if unregister is not None:
                try:
                    unregister()
                except Exception:
                    _logger.warning("Could not unregister messaging reply hooks", exc_info=True)

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        with self._lock:
            thread = self._thread
            unregister, self._unregister = self._unregister, None
            http_transport = self._http_transport
            self._http_transport = None
        if unregister is not None:
            unregister()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        if http_transport is not None:
            http_transport.close()


def ensure_messaging_runtime(
    app: Any,
    store: MessagingStore,
    conversation_store: ConversationStore | None = None,
) -> MessagingRuntime:
    """Return the app's runtime and start it on this natural trigger while the flag is on."""
    runtime = getattr(app.state, "messaging_runtime", None)
    if not isinstance(runtime, MessagingRuntime) or runtime.store is not store:
        runtime = MessagingRuntime(
            app,
            store,
            conversation_store=conversation_store,
        )
        app.state.messaging_runtime = runtime
    elif runtime._conversation_store is None and conversation_store is not None:
        runtime._conversation_store = conversation_store
    runtime.ensure_started()
    return runtime
