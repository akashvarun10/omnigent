"""Bot channel settings, pairing, previews, deliveries and provider webhooks."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.datastructures import Headers

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.messaging.adapters import get_adapter
from omnigent.messaging.contracts import (
    AdapterConfigurationError,
    ChannelType,
    InvalidSignatureError,
    MalformedProviderEvent,
    Operation,
    OutboundMessage,
    Provider,
    VerifiedInboundEvent,
    WebhookRejected,
)
from omnigent.messaging.delivery import attempt_delivery
from omnigent.messaging.identity import sanitize_remote_content
from omnigent.messaging.runtime import ensure_messaging_runtime
from omnigent.messaging.service import MessagingService
from omnigent.messaging.settings import ChannelSettings
from omnigent.messaging.store import (
    ChannelRecord,
    ChannelUnavailableError,
    DeliveryConflictError,
    DeliveryRateLimitError,
    MessagingStore,
    PairingRecord,
)
from omnigent.server.auth import AuthProvider
from omnigent.server.feature_flags import Feature
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes.scheduled_task_permissions import request_from_agent
from omnigent.stores.bot_store import BotRecord, BotStore
from omnigent.stores.conversation_store import ConversationStore

_SLACK_SECRET_ENV = "OMNIGENT_MESSAGING_SLACK_SIGNING_SECRET"
_TELEGRAM_SECRET_ENV = "OMNIGENT_MESSAGING_TELEGRAM_WEBHOOK_SECRET"
_DISCORD_SECRET_ENV = "OMNIGENT_MESSAGING_DISCORD_PUBLIC_KEY"
_WHATSAPP_SECRET_ENV = "OMNIGENT_MESSAGING_WHATSAPP_APP_SECRET"
_WHATSAPP_VERIFY_TOKEN_ENV = "OMNIGENT_MESSAGING_WHATSAPP_VERIFY_TOKEN"

SessionBridge = Callable[
    [
        Request,
        str | None,
        BotRecord,
        VerifiedInboundEvent,
        ChannelRecord,
        PairingRecord,
        str,
    ],
    Awaitable[str],
]
DispatchBridge = Callable[
    [Request, str | None, str, str, VerifiedInboundEvent, ChannelRecord, PairingRecord],
    Awaitable[bool],
]
ThreadBinder = Callable[[Request, str, str], Awaitable[None]]


class ChannelCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str = Field(min_length=1, max_length=32)
    external_workspace_id: str = Field(min_length=1, max_length=128)
    external_channel_id: str = Field(min_length=1, max_length=128)
    channel_type: Literal["dm", "group", "private_channel", "public_channel"] = "private_channel"
    settings: dict[str, Any] = Field(default_factory=dict)


class ChannelUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content_visibility: Literal["public_only", "summary"] | None = None
    allow_attachments: bool | None = None
    max_attachments: int | None = Field(default=None, ge=0, le=20)
    max_attachment_bytes: int | None = Field(default=None, ge=0, le=100_000_000)
    allowed_attachment_types: list[str] | None = Field(default=None, max_length=50)
    replies_enabled: bool | None = None
    require_tool_approval: bool | None = None
    show_tool_details: bool | None = None
    session_scope: Literal["channel", "home"] | None = None
    rate_limit_per_hour: int | None = Field(default=None, ge=1, le=10_000)
    max_text_chars: int | None = Field(default=None, ge=100, le=40_000)


class DeliveryCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=40_000)
    delivery_key: str = Field(min_length=1, max_length=128)
    operation: Literal["send", "edit", "reply"] = "send"
    thread_key: str | None = Field(default=None, max_length=256)
    reply_to_message_id: str | None = Field(default=None, max_length=128)
    max_attempts: int = Field(default=5, ge=1, le=10)
    attempt_now: bool = False


class PairingCodeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ttl_seconds: int = Field(default=600, ge=60, le=3600)


def _feature_enabled(request: Request) -> bool:
    flags = getattr(request.app.state, "feature_flags", None)
    return bool(flags is not None and flags.enabled(Feature.UNIVERSAL_MESSAGING))


def _require_enabled(request: Request) -> None:
    if not _feature_enabled(request):
        raise OmnigentError("Messaging is not available", code=ErrorCode.NOT_FOUND)


def _require_owner(request: Request, auth_provider: AuthProvider | None) -> tuple[str | None, str]:
    user_id = require_user(request, auth_provider)
    if request_from_agent(request):
        raise OmnigentError(
            "Only a person can manage messaging channels", code=ErrorCode.FORBIDDEN
        )
    return user_id, user_id or "local"


def _provider_secret(request: Request, provider: Provider) -> str:
    override = getattr(request.app.state, "messaging_secrets", None)
    if isinstance(override, dict):
        value = override.get(provider.value)
        if isinstance(value, str):
            return value
    env_name = {
        Provider.SLACK: _SLACK_SECRET_ENV,
        Provider.TELEGRAM: _TELEGRAM_SECRET_ENV,
        Provider.DISCORD: _DISCORD_SECRET_ENV,
        Provider.WHATSAPP: _WHATSAPP_SECRET_ENV,
    }[provider]
    return os.environ.get(env_name, "")


def _whatsapp_verify_token(request: Request) -> str:
    override = getattr(request.app.state, "messaging_secrets", None)
    if isinstance(override, dict):
        value = override.get("whatsapp_verify_token")
        if isinstance(value, str):
            return value
    return os.environ.get(_WHATSAPP_VERIFY_TOKEN_ENV, "")


def _webhook_error(
    status_code: int, code: str, message: str, *, detail: dict[str, Any] | None = None
) -> JSONResponse:
    body: dict[str, Any] = {"error": {"code": code, "message": message}}
    if detail:
        body["error"].update(detail)
    return JSONResponse(status_code=status_code, content=body)


def create_messaging_router(
    messaging_store: MessagingStore,
    *,
    bot_store: BotStore,
    conversation_store: ConversationStore,
    auth_provider: AuthProvider | None = None,
    permission_store: Any | None = None,
    session_bridge: SessionBridge | None = None,
    dispatch_bridge: DispatchBridge | None = None,
    thread_binder: ThreadBinder | None = None,
) -> APIRouter:
    """Build messaging routes; mount on the bots router with the ``/v1`` prefix."""
    router = APIRouter()

    def _require_bot(owner_user_id: str | None, bot_id: str) -> BotRecord:
        bot = bot_store.get_bot(owner_user_id, bot_id)
        if bot is None:
            raise OmnigentError(f"Bot {bot_id!r} not found", code=ErrorCode.NOT_FOUND)
        return bot

    def _require_channel(owner_user_id: str | None, bot_id: str, channel_id: str) -> ChannelRecord:
        channel = messaging_store.get_channel(owner_user_id, bot_id, channel_id)
        if channel is None:
            raise OmnigentError("Messaging channel not found", code=ErrorCode.NOT_FOUND)
        return channel

    def _parse_provider(value: str) -> Provider:
        try:
            return Provider(value)
        except ValueError as exc:
            raise OmnigentError(
                f"Unsupported messaging provider {value!r}", code=ErrorCode.INVALID_INPUT
            ) from exc

    def _validate_replies(provider: Provider, settings: ChannelSettings) -> None:
        if (
            settings.replies_enabled
            and not get_adapter(provider).capabilities.outbound_text_replies
        ):
            raise OmnigentError(
                f"Outbound text replies are not supported for provider {provider.value!r}",
                code=ErrorCode.INVALID_INPUT,
            )

    def _ensure_runtime(request: Request) -> Any:
        return ensure_messaging_runtime(request.app, messaging_store, conversation_store)

    # ── Bot-level channel settings ──────────────────────────────────────────

    @router.get("/bots/{bot_id}/channels")
    async def list_channels(
        request: Request,
        bot_id: str,
        after: str | None = Query(None, max_length=128),
        limit: int = Query(50, ge=1, le=100),
    ) -> dict[str, Any]:
        _require_enabled(request)
        user_id, _ = await asyncio.to_thread(_require_owner, request, auth_provider)
        await asyncio.to_thread(_require_bot, user_id, bot_id)
        channels, next_cursor = await asyncio.to_thread(
            messaging_store.list_channels, user_id, bot_id, after=after, limit=limit
        )
        return {
            "object": "list",
            "data": [channel.to_json() for channel in channels],
            "next_cursor": next_cursor,
        }

    @router.post("/bots/{bot_id}/channels", status_code=201)
    async def create_channel(
        request: Request, bot_id: str, body: ChannelCreateRequest
    ) -> dict[str, Any]:
        _require_enabled(request)
        user_id, _ = await asyncio.to_thread(_require_owner, request, auth_provider)
        await asyncio.to_thread(_require_bot, user_id, bot_id)
        provider = _parse_provider(body.provider)
        try:
            channel_type = ChannelType(body.channel_type)
            settings = ChannelSettings.model_validate(body.settings)
            settings.validate_for_channel_type(channel_type)
        except (ValidationError, ValueError) as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        _validate_replies(provider, settings)
        channel = await asyncio.to_thread(
            messaging_store.upsert_channel,
            user_id,
            bot_id=bot_id,
            provider=provider,
            external_workspace_id=body.external_workspace_id.strip(),
            external_channel_id=body.external_channel_id.strip(),
            channel_type=channel_type.value,
            settings=settings,
        )
        _ensure_runtime(request)
        return channel.to_json()

    @router.get("/bots/{bot_id}/channels/{channel_id}")
    async def get_channel(request: Request, bot_id: str, channel_id: str) -> dict[str, Any]:
        _require_enabled(request)
        user_id, _ = await asyncio.to_thread(_require_owner, request, auth_provider)
        await asyncio.to_thread(_require_bot, user_id, bot_id)
        channel = await asyncio.to_thread(_require_channel, user_id, bot_id, channel_id)
        return channel.to_json()

    @router.patch("/bots/{bot_id}/channels/{channel_id}")
    async def update_channel(
        request: Request,
        bot_id: str,
        channel_id: str,
        body: ChannelUpdateRequest,
    ) -> dict[str, Any]:
        _require_enabled(request)
        user_id, _ = await asyncio.to_thread(_require_owner, request, auth_provider)
        await asyncio.to_thread(_require_bot, user_id, bot_id)
        channel = await asyncio.to_thread(_require_channel, user_id, bot_id, channel_id)
        current = channel.settings.to_json()
        for field_name in body.model_fields_set:
            current[field_name] = getattr(body, field_name)
        try:
            channel_type = ChannelType(channel.channel_type)
            settings = ChannelSettings.model_validate(current)
            settings.validate_for_channel_type(channel_type)
        except (ValidationError, ValueError) as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        _validate_replies(_parse_provider(channel.provider), settings)
        updated = await asyncio.to_thread(
            messaging_store.upsert_channel,
            user_id,
            bot_id=bot_id,
            provider=channel.provider,
            external_workspace_id=channel.external_workspace_id,
            external_channel_id=channel.external_channel_id,
            channel_type=channel.channel_type,
            settings=settings,
        )
        _ensure_runtime(request)
        return updated.to_json()

    @router.delete("/bots/{bot_id}/channels/{channel_id}")
    async def disconnect_channel(request: Request, bot_id: str, channel_id: str) -> dict[str, Any]:
        _require_enabled(request)
        user_id, _ = await asyncio.to_thread(_require_owner, request, auth_provider)
        await asyncio.to_thread(_require_bot, user_id, bot_id)
        updated = await asyncio.to_thread(
            messaging_store.set_channel_status,
            user_id,
            bot_id,
            channel_id,
            "disconnected",
        )
        if updated is None:
            raise OmnigentError("Messaging channel not found", code=ErrorCode.NOT_FOUND)
        return updated.to_json()

    @router.post("/bots/{bot_id}/channels/{channel_id}/revoke")
    async def revoke_channel(request: Request, bot_id: str, channel_id: str) -> dict[str, Any]:
        _require_enabled(request)
        user_id, _ = await asyncio.to_thread(_require_owner, request, auth_provider)
        await asyncio.to_thread(_require_bot, user_id, bot_id)
        updated = await asyncio.to_thread(
            messaging_store.set_channel_status,
            user_id,
            bot_id,
            channel_id,
            "revoked",
            revoke_pairings=True,
        )
        if updated is None:
            raise OmnigentError("Messaging channel not found", code=ErrorCode.NOT_FOUND)
        return updated.to_json()

    @router.get("/bots/{bot_id}/channels/{channel_id}/preview")
    async def preview_destination(
        request: Request,
        bot_id: str,
        channel_id: str,
        text: str = Query("Omnigent is connected.", max_length=4000),
    ) -> dict[str, Any]:
        _require_enabled(request)
        user_id, _ = await asyncio.to_thread(_require_owner, request, auth_provider)
        bot = await asyncio.to_thread(_require_bot, user_id, bot_id)
        channel = await asyncio.to_thread(_require_channel, user_id, bot_id, channel_id)
        provider = _parse_provider(channel.provider)
        adapter = get_adapter(provider)
        preview_text = sanitize_remote_content(text, channel.settings)
        if not preview_text:
            raise OmnigentError(
                "Preview text is empty after visibility filtering", code=ErrorCode.INVALID_INPUT
            )
        max_chars = min(
            channel.settings.max_text_chars or adapter.capabilities.max_text_chars,
            adapter.capabilities.max_text_chars,
        )
        message = OutboundMessage(
            operation=Operation.SEND,
            external_workspace_id=channel.external_workspace_id,
            external_channel_id=channel.external_channel_id,
            thread_key=None,
            text=preview_text,
            delivery_key="preview",
        )
        rendered = adapter.format_outbound(
            message,
            max_chars=max_chars,
            content_visibility=channel.settings.content_visibility,
        )
        return {
            "object": "messaging.destination_preview",
            "bot_id": bot.id,
            "channel": channel.to_json(),
            "capabilities": adapter.capabilities.to_dict(),
            "preview": rendered,
            "sent": False,
        }

    # ── Pairing ─────────────────────────────────────────────────────────────

    @router.post("/bots/{bot_id}/channels/{channel_id}/pairing-code", status_code=201)
    async def create_pairing_code(
        request: Request,
        bot_id: str,
        channel_id: str,
        body: PairingCodeRequest | None = None,
    ) -> dict[str, Any]:
        _require_enabled(request)
        user_id, _ = await asyncio.to_thread(_require_owner, request, auth_provider)
        await asyncio.to_thread(_require_bot, user_id, bot_id)
        channel = await asyncio.to_thread(_require_channel, user_id, bot_id, channel_id)
        payload = body or PairingCodeRequest()
        _ensure_runtime(request)
        code, expires_at = await asyncio.to_thread(
            messaging_store.create_pairing_code,
            user_id,
            bot_id=bot_id,
            provider=channel.provider,
            external_workspace_id=channel.external_workspace_id,
            external_channel_id=channel.external_channel_id,
            ttl_seconds=payload.ttl_seconds,
        )
        return {
            "object": "messaging.pairing_code",
            "code": code,
            "expires_at": expires_at,
            "channel_id": channel.id,
            "bot_id": bot_id,
            "instructions": f"Send 'pair {code}' from the messaging account you want to pair.",
        }

    @router.get("/bots/{bot_id}/pairings")
    async def list_pairings(
        request: Request,
        bot_id: str,
        after: str | None = Query(None, max_length=128),
        limit: int = Query(50, ge=1, le=100),
    ) -> dict[str, Any]:
        _require_enabled(request)
        user_id, _ = await asyncio.to_thread(_require_owner, request, auth_provider)
        await asyncio.to_thread(_require_bot, user_id, bot_id)
        pairings, next_cursor = await asyncio.to_thread(
            messaging_store.list_pairings, user_id, bot_id, after=after, limit=limit
        )
        return {
            "object": "list",
            "data": [pairing.to_json() for pairing in pairings],
            "next_cursor": next_cursor,
        }

    @router.delete("/bots/{bot_id}/pairings/{pairing_id}")
    async def revoke_pairing(request: Request, bot_id: str, pairing_id: str) -> dict[str, Any]:
        _require_enabled(request)
        user_id, _ = await asyncio.to_thread(_require_owner, request, auth_provider)
        await asyncio.to_thread(_require_bot, user_id, bot_id)
        revoked = await asyncio.to_thread(
            messaging_store.revoke_pairing, user_id, bot_id, pairing_id
        )
        if revoked is None:
            raise OmnigentError("Messaging pairing not found", code=ErrorCode.NOT_FOUND)
        return revoked.to_json()

    # ── Delivery ledger ─────────────────────────────────────────────────────

    @router.get("/bots/{bot_id}/channels/{channel_id}/deliveries")
    async def list_deliveries(
        request: Request,
        bot_id: str,
        channel_id: str,
        after: str | None = Query(None, max_length=128),
        limit: int = Query(50, ge=1, le=100),
    ) -> dict[str, Any]:
        _require_enabled(request)
        user_id, _ = await asyncio.to_thread(_require_owner, request, auth_provider)
        await asyncio.to_thread(_require_bot, user_id, bot_id)
        await asyncio.to_thread(_require_channel, user_id, bot_id, channel_id)
        deliveries, next_cursor = await asyncio.to_thread(
            messaging_store.list_deliveries,
            user_id,
            bot_id,
            channel_id,
            after=after,
            limit=limit,
        )
        return {
            "object": "list",
            "data": [delivery.to_json() for delivery in deliveries],
            "next_cursor": next_cursor,
        }

    @router.post(
        "/bots/{bot_id}/channels/{channel_id}/deliveries",
        status_code=201,
        response_model=None,
    )
    async def create_delivery(
        request: Request,
        bot_id: str,
        channel_id: str,
        body: DeliveryCreateRequest,
    ) -> dict[str, Any] | JSONResponse:
        _require_enabled(request)
        user_id, _ = await asyncio.to_thread(_require_owner, request, auth_provider)
        await asyncio.to_thread(_require_bot, user_id, bot_id)
        channel = await asyncio.to_thread(_require_channel, user_id, bot_id, channel_id)
        provider = _parse_provider(channel.provider)
        if not channel.settings.replies_enabled:
            raise OmnigentError(
                "Outbound text replies are not enabled for this channel",
                code=ErrorCode.CONFLICT,
            )
        if not get_adapter(provider).capabilities.outbound_text_replies:
            raise OmnigentError(
                f"Outbound text replies are not supported for provider {provider.value!r}",
                code=ErrorCode.INVALID_INPUT,
            )
        text = sanitize_remote_content(body.text, channel.settings)
        if not text:
            raise OmnigentError(
                "Delivery text is empty after visibility filtering",
                code=ErrorCode.INVALID_INPUT,
            )
        runtime = _ensure_runtime(request)
        message = OutboundMessage(
            operation=Operation(body.operation),
            external_workspace_id=channel.external_workspace_id,
            external_channel_id=channel.external_channel_id,
            thread_key=body.thread_key,
            text=text,
            delivery_key=body.delivery_key,
            reply_to_message_id=body.reply_to_message_id,
        )
        try:
            delivery, created = await asyncio.to_thread(
                messaging_store.enqueue_delivery,
                user_id,
                channel_id=channel.id,
                message=message,
                max_attempts=body.max_attempts,
            )
        except ChannelUnavailableError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.CONFLICT) from exc
        except DeliveryConflictError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.CONFLICT) from exc
        except DeliveryRateLimitError as exc:
            return JSONResponse(
                status_code=429,
                content={
                    "error": {
                        "code": "rate_limited",
                        "message": str(exc),
                    }
                },
                headers={"Retry-After": str(exc.retry_after_seconds)},
            )
        runtime.notify()
        if body.attempt_now:
            updated = await asyncio.to_thread(
                attempt_delivery,
                messaging_store,
                delivery.id,
                transport=runtime.transport(),
            )
            if updated is not None:
                delivery = updated
        return {
            "object": "messaging.delivery",
            "created": created,
            "delivery": delivery.to_json(),
        }

    # ── Provider webhooks ───────────────────────────────────────────────────

    def _service_for_request(request: Request) -> MessagingService:
        async def create_session(
            event: VerifiedInboundEvent,
            channel: ChannelRecord,
            pairing: PairingRecord,
            session_scope: str,
        ) -> str:
            bot = await asyncio.to_thread(bot_store.get_bot, channel.owner_user_id, channel.bot_id)
            if bot is None:
                raise WebhookRejected(403, "bot_not_found", "The paired bot no longer exists")
            if session_bridge is None:
                raise WebhookRejected(
                    503, "session_unavailable", "No session bridge is configured for this server"
                )
            return await session_bridge(
                request,
                channel.owner_user_id,
                bot,
                event,
                channel,
                pairing,
                session_scope,
            )

        async def dispatch(
            session_id: str,
            envelope: str,
            event: VerifiedInboundEvent,
            channel: ChannelRecord,
            pairing: PairingRecord,
        ) -> bool:
            if dispatch_bridge is None:
                return False
            return await dispatch_bridge(
                request,
                channel.owner_user_id,
                session_id,
                envelope,
                event,
                channel,
                pairing,
            )

        async def bind_thread(session_id: str, thread_id: str) -> None:
            if thread_binder is not None:
                await thread_binder(request, session_id, thread_id)

        return MessagingService(
            messaging_store,
            session_creator=create_session,
            dispatcher=dispatch,
            approval_gate=getattr(request.app.state, "messaging_approval_gate", None),
            access_checker=getattr(request.app.state, "messaging_access_checker", None),
            thread_binder=bind_thread if thread_binder is not None else None,
            permission_store=permission_store,
            conversation_store=conversation_store,
        )

    @router.get("/messaging/webhooks/whatsapp", response_model=None)
    async def whatsapp_verification(
        request: Request,
        mode: str | None = Query(None),
        token: str | None = Query(None),
        challenge: str | None = Query(None),
    ) -> PlainTextResponse | JSONResponse:
        _require_enabled(request)
        adapter = get_adapter(Provider.WHATSAPP)
        try:
            response = adapter.verify_subscription(  # type: ignore[attr-defined]
                mode, token, challenge, _whatsapp_verify_token(request)
            )
        except (InvalidSignatureError, AdapterConfigurationError) as exc:
            return _webhook_error(403, "verification_failed", str(exc))
        return PlainTextResponse(response)

    @router.post("/messaging/webhooks/{provider_name}", response_model=None)
    async def receive_webhook(
        request: Request, provider_name: str
    ) -> JSONResponse | PlainTextResponse:
        _require_enabled(request)
        try:
            provider = Provider(provider_name)
        except ValueError:
            return _webhook_error(404, "unknown_provider", "Unknown messaging provider")
        raw_body = await request.body()
        headers = Headers(request.headers)
        _ensure_runtime(request)
        service = _service_for_request(request)
        try:
            result = await service.handle_webhook(
                provider,
                headers,
                raw_body,
                _provider_secret(request, provider),
            )
        except InvalidSignatureError as exc:
            return _webhook_error(401, "invalid_signature", str(exc))
        except AdapterConfigurationError as exc:
            return _webhook_error(503, "provider_not_configured", str(exc))
        except MalformedProviderEvent as exc:
            return _webhook_error(400, "malformed_event", str(exc))
        except WebhookRejected as exc:
            return _webhook_error(exc.status_code, exc.code, exc.message, detail=exc.detail)
        if isinstance(result.body, str):
            return PlainTextResponse(result.body)
        return JSONResponse(status_code=result.status_code, content=result.body)

    return router
