"""Verified inbound webhook processing for universal messaging channels."""

from __future__ import annotations

import inspect
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, NoReturn

from omnigent.messaging.adapters import get_adapter
from omnigent.messaging.contracts import (
    ChannelType,
    EventKind,
    Provider,
    VerifiedInboundEvent,
    WebhookRejected,
)
from omnigent.messaging.identity import (
    authorize_remote_action,
    build_remote_message_envelope,
    require_remote_session_access,
    validate_attachments,
)
from omnigent.messaging.settings import ChannelSettings
from omnigent.messaging.store import (
    ChannelRecord,
    MessagingStore,
    PairingRecord,
)

ApprovalGate = Callable[[VerifiedInboundEvent, ChannelSettings], Any]
SessionCreator = Callable[
    [VerifiedInboundEvent, ChannelRecord, PairingRecord, str], Awaitable[str] | str
]
MessageDispatcher = Callable[
    [str, str, VerifiedInboundEvent, ChannelRecord, PairingRecord], Awaitable[bool] | bool
]
AccessChecker = Callable[[str | None, str], None]
ThreadBinder = Callable[[str, str], Awaitable[None] | None]

_logger = logging.getLogger(__name__)


@dataclass
class WebhookResult:
    """HTTP response and per-event outcomes for one verified webhook call."""

    status_code: int = 200
    body: dict[str, Any] | str = field(default_factory=dict)
    events: list[dict[str, Any]] = field(default_factory=list)


class MessagingService:
    """Apply verification, pairing, identity boundaries and dedupe to events."""

    def __init__(
        self,
        store: MessagingStore,
        *,
        session_creator: SessionCreator | None = None,
        dispatcher: MessageDispatcher | None = None,
        approval_gate: ApprovalGate | None = None,
        access_checker: AccessChecker | None = None,
        thread_binder: ThreadBinder | None = None,
        permission_store: Any | None = None,
        conversation_store: Any | None = None,
    ) -> None:
        self.store = store
        self.session_creator = session_creator
        self.dispatcher = dispatcher
        self.approval_gate = approval_gate
        self.access_checker = access_checker
        self.thread_binder = thread_binder
        self.permission_store = permission_store
        self.conversation_store = conversation_store

    def _check_access(self, owner_user_id: str | None, session_id: str) -> None:
        if self.access_checker is not None:
            self.access_checker(owner_user_id, session_id)
            return
        require_remote_session_access(
            permission_store=self.permission_store,
            conversation_store=self.conversation_store,
            owner_user_id=owner_user_id,
            session_id=session_id,
        )

    def _reject(
        self,
        event: VerifiedInboundEvent,
        *,
        status_code: int,
        code: str,
        message: str,
        detail: dict[str, Any] | None = None,
        owner_user_id: str | None = None,
        channel_id: str | None = None,
        pairing_id: str | None = None,
    ) -> NoReturn:
        self.store.record_event_outcome(
            event.provider,
            event.event_id,
            owner_user_id=owner_user_id,
            channel_id=channel_id,
            pairing_id=pairing_id,
            outcome=code,
            detail=detail,
        )
        raise WebhookRejected(status_code, code, message, detail=detail)

    def _finish(
        self,
        event: VerifiedInboundEvent,
        *,
        outcome: str,
        owner_user_id: str | None = None,
        channel_id: str | None = None,
        pairing_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.store.record_event_outcome(
            event.provider,
            event.event_id,
            owner_user_id=owner_user_id,
            channel_id=channel_id,
            pairing_id=pairing_id,
            outcome=outcome,
            detail=detail,
        )
        result: dict[str, Any] = {
            "event_id": event.event_id,
            "kind": event.kind.value,
            "outcome": outcome,
        }
        if detail:
            result["detail"] = detail
        return result

    async def handle_webhook(
        self,
        provider: Provider | str,
        headers: Mapping[str, str],
        raw_body: bytes,
        secret: str,
        *,
        now: int | None = None,
        now_ms: int | None = None,
    ) -> WebhookResult:
        adapter = get_adapter(provider)
        adapter.verify_inbound(headers, raw_body, secret, now_ms=now_ms)
        parsed = adapter.parse_inbound(headers, raw_body)
        if parsed.response_body is not None:
            return WebhookResult(status_code=200, body=parsed.response_body)
        results: list[dict[str, Any]] = []
        for event in parsed.events:
            created = self.store.claim_event(event.provider, event.event_id, event.kind, now=now)
            if not created:
                results.append(
                    {
                        "event_id": event.event_id,
                        "kind": event.kind.value,
                        "outcome": "duplicate",
                    }
                )
                continue
            results.append(await self._process_claimed_event(event, now=now))
        return WebhookResult(status_code=200, body={"events": results}, events=results)

    async def _process_claimed_event(
        self, event: VerifiedInboundEvent, *, now: int | None
    ) -> dict[str, Any]:
        timestamp = int(time.time()) if now is None else now
        if event.kind is EventKind.DELIVERY_RECEIPT:
            provider_message_id = event.provider_message_id or event.external_message_id
            updated = self.store.record_receipt(
                event.provider,
                provider_message_id,
                event.delivery_status or "delivered",
                now=timestamp,
            )
            return self._finish(
                event,
                outcome="receipt_recorded",
                detail={"provider_message_id": provider_message_id, "updated": updated},
            )

        channels = self.store.find_channels_by_destination(
            event.provider, event.external_workspace_id, event.external_channel_id
        )
        if not channels:
            return self._finish(event, outcome="unconfigured_channel")
        active = [channel for channel in channels if channel.status == "active"]
        if not active:
            revoked = [channel for channel in channels if channel.status == "revoked"]
            if revoked:
                self._reject(
                    event,
                    status_code=403,
                    code="access_revoked",
                    message="Messaging channel access was revoked",
                    owner_user_id=revoked[0].owner_user_id,
                    channel_id=revoked[0].id,
                )
            return self._finish(
                event,
                outcome="channel_disconnected",
                owner_user_id=channels[0].owner_user_id,
                channel_id=channels[0].id,
            )
        if len(active) > 1:
            self._reject(
                event,
                status_code=403,
                code="ambiguous_channel",
                message="More than one bot owns this external channel destination",
                owner_user_id=active[0].owner_user_id,
                channel_id=active[0].id,
            )
        channel = active[0]
        if event.is_self:
            return self._finish(
                event,
                outcome="echo_ignored",
                owner_user_id=channel.owner_user_id,
                channel_id=channel.id,
            )
        if event.external_message_id and self.store.find_delivery_by_provider_message(
            channel.id, event.external_message_id
        ):
            return self._finish(
                event,
                outcome="echo_ignored",
                owner_user_id=channel.owner_user_id,
                channel_id=channel.id,
            )

        pairing = self.store.find_pairing(
            event.provider, event.external_workspace_id, event.external_user_id
        )
        if pairing is None:
            pairing = self._maybe_pair(event, channel, timestamp)
            if pairing is not None:
                return self._finish(
                    event,
                    outcome="paired",
                    owner_user_id=pairing.owner_user_id,
                    channel_id=channel.id,
                    pairing_id=pairing.id,
                    detail={"bot_id": pairing.bot_id},
                )
            return self._finish(
                event,
                outcome="unpaired_sender",
                owner_user_id=channel.owner_user_id,
                channel_id=channel.id,
            )
        if pairing.status != "active":
            self._reject(
                event,
                status_code=403,
                code="access_revoked",
                message="Messaging pairing access was revoked",
                owner_user_id=pairing.owner_user_id,
                channel_id=channel.id,
                pairing_id=pairing.id,
            )
        if pairing.bot_id != channel.bot_id or pairing.owner_user_id != channel.owner_user_id:
            self._reject(
                event,
                status_code=403,
                code="pairing_mismatch",
                message="This sender is paired to a different bot",
                owner_user_id=channel.owner_user_id,
                channel_id=channel.id,
                pairing_id=pairing.id,
            )
        settings = channel.settings
        try:
            validate_attachments(event, settings)
        except WebhookRejected as exc:
            self._reject(
                event,
                status_code=exc.status_code,
                code=exc.code,
                message=exc.message,
                detail=exc.detail,
                owner_user_id=channel.owner_user_id,
                channel_id=channel.id,
                pairing_id=pairing.id,
            )
        try:
            await authorize_remote_action(event, settings, self.approval_gate)
        except WebhookRejected as exc:
            self._reject(
                event,
                status_code=exc.status_code,
                code=exc.code,
                message=exc.message,
                detail=exc.detail,
                owner_user_id=channel.owner_user_id,
                channel_id=channel.id,
                pairing_id=pairing.id,
            )

        if settings.session_scope == "home" and (
            event.channel_type is not ChannelType.DM or channel.channel_type != "dm"
        ):
            self._reject(
                event,
                status_code=403,
                code="home_scope_forbidden",
                message="Private Home Chat is available only for explicit 1:1 owner DMs",
                owner_user_id=channel.owner_user_id,
                channel_id=channel.id,
                pairing_id=pairing.id,
            )
        requested_scope = (
            "home"
            if settings.session_scope == "home" and event.channel_type is ChannelType.DM
            else "channel"
        )
        thread = self.store.get_thread_mapping(
            provider=event.provider,
            external_workspace_id=event.external_workspace_id,
            external_channel_id=event.external_channel_id,
            thread_key=event.thread_key,
            pairing_id=pairing.id,
        )
        if thread is None:
            creator = self.session_creator
            if creator is None:
                self._reject(
                    event,
                    status_code=503,
                    code="session_unavailable",
                    message="No session bridge is configured for this server",
                    owner_user_id=channel.owner_user_id,
                    channel_id=channel.id,
                    pairing_id=pairing.id,
                )
            try:
                created = creator(event, channel, pairing, requested_scope)
                if inspect.isawaitable(created):
                    created = await created
            except WebhookRejected as exc:
                self._reject(
                    event,
                    status_code=exc.status_code,
                    code=exc.code,
                    message=exc.message,
                    detail=exc.detail,
                    owner_user_id=channel.owner_user_id,
                    channel_id=channel.id,
                    pairing_id=pairing.id,
                )
            session_id = str(created)
            try:
                self._check_access(channel.owner_user_id, session_id)
            except WebhookRejected as exc:
                self._reject(
                    event,
                    status_code=exc.status_code,
                    code=exc.code,
                    message=exc.message,
                    detail=exc.detail,
                    owner_user_id=channel.owner_user_id,
                    channel_id=channel.id,
                    pairing_id=pairing.id,
                )
            thread = self.store.create_thread_mapping(
                owner_user_id=channel.owner_user_id,
                bot_id=channel.bot_id,
                pairing_id=pairing.id,
                channel_id=channel.id,
                provider=event.provider,
                external_workspace_id=event.external_workspace_id,
                external_channel_id=event.external_channel_id,
                thread_key=event.thread_key,
                channel_type=event.channel_type.value,
                session_scope=requested_scope,
                session_id=session_id,
                now=timestamp,
            )
            session_id = thread.session_id
        else:
            session_id = thread.session_id
            try:
                self._check_access(channel.owner_user_id, session_id)
            except WebhookRejected as exc:
                self._reject(
                    event,
                    status_code=exc.status_code,
                    code=exc.code,
                    message=exc.message,
                    detail=exc.detail,
                    owner_user_id=channel.owner_user_id,
                    channel_id=channel.id,
                    pairing_id=pairing.id,
                )
        effective_scope = thread.session_scope
        if self.thread_binder is not None:
            try:
                bound = self.thread_binder(session_id, thread.id)
                if inspect.isawaitable(bound):
                    await bound
            except Exception:
                _logger.warning(
                    "Could not bind messaging reply thread for session %s",
                    session_id,
                    exc_info=True,
                )
        if not self.store.advance_thread_order(
            thread.id, event.occurred_at_ms, event.event_id, now=timestamp
        ):
            return self._finish(
                event,
                outcome="out_of_order",
                owner_user_id=channel.owner_user_id,
                channel_id=channel.id,
                pairing_id=pairing.id,
                detail={
                    "occurred_at_ms": event.occurred_at_ms,
                    "last_order_ms": thread.last_order_ms,
                },
            )
        envelope = build_remote_message_envelope(
            event,
            channel_id=channel.id,
            session_scope=effective_scope,
            settings=settings,
        )
        if self.dispatcher is None:
            return self._finish(
                event,
                outcome="dispatch_unavailable",
                owner_user_id=channel.owner_user_id,
                channel_id=channel.id,
                pairing_id=pairing.id,
            )
        delivered = self.dispatcher(session_id, envelope, event, channel, pairing)
        if inspect.isawaitable(delivered):
            delivered = await delivered
        if not delivered:
            return self._finish(
                event,
                outcome="dispatch_failed",
                owner_user_id=channel.owner_user_id,
                channel_id=channel.id,
                pairing_id=pairing.id,
                detail={"session_id": session_id},
            )
        return self._finish(
            event,
            outcome="dispatched",
            owner_user_id=channel.owner_user_id,
            channel_id=channel.id,
            pairing_id=pairing.id,
            detail={
                "session_id": session_id,
                "session_scope": effective_scope,
                "channel_type": event.channel_type.value,
            },
        )

    def _maybe_pair(
        self, event: VerifiedInboundEvent, channel: ChannelRecord, timestamp: int
    ) -> PairingRecord | None:
        text = event.text.strip()
        if not text:
            return None
        parts = text.split(None, 1)
        if len(parts) != 2 or parts[0].lower() not in ("pair", "/pair"):
            return None
        code = parts[1].strip()
        if not code:
            return None
        return self.store.consume_pairing_code(
            code=code,
            provider=event.provider,
            external_workspace_id=event.external_workspace_id,
            external_channel_id=event.external_channel_id,
            external_user_id=event.external_user_id,
            channel_bot_id=channel.bot_id,
            display_name=event.external_user_name,
            now=timestamp,
        )
