"""Discord webhook adapter: Ed25519 verification and message/action parsing."""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

from omnigent.messaging.adapters.common import (
    decode_json_object,
    int_value,
    ms_from_iso,
    optional_text,
    required_text,
    truncate_text,
)
from omnigent.messaging.contracts import (
    AdapterCapabilities,
    AdapterConfigurationError,
    ChannelAttachment,
    ChannelType,
    EventKind,
    InvalidSignatureError,
    MalformedProviderEvent,
    Operation,
    OutboundMessage,
    ParsedInbound,
    Provider,
    VerifiedInboundEvent,
    normalized_headers,
)


def _attachments(message: Mapping[str, Any]) -> tuple[ChannelAttachment, ...]:
    raw_attachments = message.get("attachments")
    if not isinstance(raw_attachments, list):
        return ()
    result: list[ChannelAttachment] = []
    for raw in raw_attachments:
        if not isinstance(raw, Mapping):
            continue
        attachment_id = optional_text(raw.get("id")) or "unknown"
        result.append(
            ChannelAttachment(
                id=attachment_id,
                filename=optional_text(raw.get("filename")) or attachment_id,
                content_type=optional_text(raw.get("content_type")) or "application/octet-stream",
                size_bytes=int_value(raw.get("size"), 0),
                url=optional_text(raw.get("url")),
            )
        )
    return tuple(result)


class DiscordAdapter:
    """Discord HTTP interactions/webhook adapter."""

    provider = Provider.DISCORD
    capabilities = AdapterCapabilities(
        provider=Provider.DISCORD,
        supported_kinds=frozenset(
            {
                EventKind.MESSAGE,
                EventKind.EDIT,
                EventKind.REPLY,
                EventKind.ATTACHMENT,
                EventKind.DELIVERY_RECEIPT,
                EventKind.ACTION,
            }
        ),
        native_edits=True,
        native_replies=True,
        native_attachments=True,
        native_delivery_receipts=False,
        outbound_text_replies=False,
        max_text_chars=2000,
        max_attachment_bytes=5_000_000,
        max_attachments=10,
        setup=(
            "Set the Discord Interactions Endpoint URL to /v1/messaging/webhooks/discord "
            "and configure OMNIGENT_MESSAGING_DISCORD_PUBLIC_KEY."
        ),
        limitations=(
            "Message Content intent is privileged; ordinary message ingestion needs the "
            "Discord Gateway or a bot process feeding fixtures. This HTTP adapter verifies "
            "interactions and accepts gateway-shaped message fixtures.",
            "Discord has no read receipts.",
            "Attachment downloads require authenticated CDN fetches and are outside this adapter.",
            "Outbound replies are not wired for Discord; the preview formatter is available only.",
        ),
    )

    def verify_inbound(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
        secret: str,
        *,
        now_ms: int | None = None,
    ) -> None:
        del now_ms
        if not secret:
            raise AdapterConfigurationError("Discord public key is not configured")
        normalized = normalized_headers(headers)
        signature = normalized.get("x-signature-ed25519")
        timestamp = normalized.get("x-signature-timestamp")
        if not signature or not timestamp:
            raise InvalidSignatureError("Discord signature headers are missing")
        try:
            from cryptography.exceptions import InvalidSignature
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

            public_key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(secret))
            signature_bytes = bytes.fromhex(signature)
        except ValueError as exc:
            raise AdapterConfigurationError(
                "Discord public key or signature is malformed"
            ) from exc
        try:
            public_key.verify(signature_bytes, timestamp.encode() + raw_body)
        except InvalidSignature as exc:
            raise InvalidSignatureError("Discord signature does not match") from exc

    def parse_inbound(self, headers: Mapping[str, str], raw_body: bytes) -> ParsedInbound:
        del headers
        body = decode_json_object(raw_body)
        if body.get("type") == 1:
            return ParsedInbound(response_body={"type": 1})
        receipt = body.get("delivery_receipt")
        if isinstance(receipt, Mapping):
            message_id = required_text(receipt.get("message_id"), "message_id")
            return ParsedInbound(
                events=(
                    VerifiedInboundEvent(
                        provider=Provider.DISCORD,
                        event_id=required_text(
                            receipt.get("event_id") or body.get("id"), "event_id"
                        ),
                        kind=EventKind.DELIVERY_RECEIPT,
                        external_workspace_id=str(receipt.get("guild_id") or "discord"),
                        external_channel_id=str(receipt.get("channel_id") or ""),
                        channel_type=ChannelType.PUBLIC_CHANNEL,
                        external_user_id="",
                        external_message_id=message_id,
                        thread_key=str(receipt.get("thread_id") or message_id),
                        occurred_at_ms=int(time.time() * 1000),
                        delivery_status=str(receipt.get("status") or "delivered").lower(),
                        provider_message_id=message_id,
                    ),
                )
            )
        if body.get("type") == 2 or body.get("data") is not None:
            return ParsedInbound(events=(self._interaction_event(body),))

        event_name = optional_text(body.get("t") or body.get("type")) or ""
        payload = body.get("d") if isinstance(body.get("d"), Mapping) else body
        if not isinstance(payload, Mapping):
            raise MalformedProviderEvent("Discord payload is missing message data")
        if event_name not in ("MESSAGE_CREATE", "MESSAGE_UPDATE", ""):
            return ParsedInbound(events=())
        if not payload.get("id") or not payload.get("channel_id"):
            return ParsedInbound(events=())
        return ParsedInbound(events=(self._message_event(payload, event_name),))

    def _message_event(self, message: Mapping[str, Any], event_name: str) -> VerifiedInboundEvent:
        message_id = required_text(message.get("id"), "id")
        channel_id = required_text(message.get("channel_id"), "channel_id")
        author = message.get("author")
        if not isinstance(author, Mapping):
            author = {}
        attachments = _attachments(message)
        text = str(message.get("content") or "")
        reference = message.get("message_reference")
        reply_to = (
            optional_text(reference.get("message_id")) if isinstance(reference, Mapping) else None
        )
        is_edit = event_name == "MESSAGE_UPDATE" or bool(message.get("edited_timestamp"))
        if is_edit:
            kind = EventKind.EDIT
        elif reply_to:
            kind = EventKind.REPLY
        elif attachments and not text.strip():
            kind = EventKind.ATTACHMENT
        else:
            kind = EventKind.MESSAGE
        occurred_ms = ms_from_iso(
            message.get("edited_timestamp") if is_edit else message.get("timestamp")
        ) or int(time.time() * 1000)
        event_id = message_id
        if is_edit:
            event_id = f"{message_id}:edit:{occurred_ms}"
        thread_key = str(message.get("thread_id") or reply_to or message_id)
        return VerifiedInboundEvent(
            provider=Provider.DISCORD,
            event_id=event_id,
            kind=kind,
            external_workspace_id=str(message.get("guild_id") or "discord"),
            external_channel_id=channel_id,
            channel_type=ChannelType.GROUP
            if message.get("thread_id")
            else ChannelType.PUBLIC_CHANNEL,
            external_user_id=str(author.get("id") or ""),
            external_user_name=optional_text(author.get("username")),
            external_message_id=message_id,
            thread_key=thread_key,
            reply_to_message_id=reply_to,
            occurred_at_ms=occurred_ms,
            text=text,
            attachments=attachments,
            is_self=bool(author.get("bot")),
        )

    def _interaction_event(self, body: Mapping[str, Any]) -> VerifiedInboundEvent:
        data = body.get("data")
        if not isinstance(data, Mapping):
            data = {}
        member = body.get("member")
        user = body.get("user")
        if isinstance(member, Mapping) and isinstance(member.get("user"), Mapping):
            sender = member["user"]
        elif isinstance(user, Mapping):
            sender = user
        else:
            sender = {}
        external_channel_id = str(body.get("channel_id") or body.get("id") or "")
        return VerifiedInboundEvent(
            provider=Provider.DISCORD,
            event_id=required_text(body.get("id"), "id"),
            kind=EventKind.ACTION,
            external_workspace_id=str(body.get("guild_id") or "discord"),
            external_channel_id=external_channel_id,
            channel_type=ChannelType.PUBLIC_CHANNEL,
            external_user_id=str(sender.get("id") or ""),
            external_user_name=optional_text(sender.get("username")),
            external_message_id=str(body.get("id") or "interaction"),
            thread_key=external_channel_id,
            occurred_at_ms=int(time.time() * 1000),
            action_name=optional_text(data.get("name")),
            text="",
            is_self=False,
        )

    def format_outbound(
        self, message: OutboundMessage, *, max_chars: int, content_visibility: str
    ) -> dict[str, Any]:
        del content_visibility
        limit = min(max_chars, self.capabilities.max_text_chars)
        payload: dict[str, Any] = {"content": truncate_text(message.text, limit)}
        if message.reply_to_message_id:
            payload["message_reference"] = {"message_id": message.reply_to_message_id}
        return {
            "provider": Provider.DISCORD.value,
            "method": "PATCH /channels/{channel_id}/messages/{message_id}"
            if message.operation is Operation.EDIT
            else "POST /channels/{channel_id}/messages",
            "channel_id": message.external_channel_id,
            "payload": payload,
        }
