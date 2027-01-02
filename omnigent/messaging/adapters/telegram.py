"""Telegram Bot API adapter: secret-token verification and update parsing."""

from __future__ import annotations

import hmac
import time
from collections.abc import Mapping
from typing import Any

from omnigent.messaging.adapters.common import (
    decode_json_object,
    int_value,
    ms_from_seconds,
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


def _channel_type(chat_type: str) -> ChannelType:
    if chat_type == "private":
        return ChannelType.DM
    if chat_type in ("group", "supergroup"):
        return ChannelType.GROUP
    return ChannelType.PUBLIC_CHANNEL


def _attachments(message: Mapping[str, Any]) -> tuple[ChannelAttachment, ...]:
    result: list[ChannelAttachment] = []
    photos = message.get("photo")
    if isinstance(photos, list) and photos:
        largest = max(
            (item for item in photos if isinstance(item, Mapping)),
            key=lambda p: p.get("width", 0),
            default=None,
        )
        if largest is not None:
            result.append(
                ChannelAttachment(
                    id=optional_text(largest.get("file_id")) or "unknown",
                    filename=f"photo-{largest.get('file_unique_id') or 'image'}.jpg",
                    content_type="image/jpeg",
                    size_bytes=int_value(largest.get("file_size"), 0),
                )
            )
    for key, default_type in (
        ("document", "application/octet-stream"),
        ("audio", "audio/mpeg"),
        ("video", "video/mp4"),
        ("voice", "audio/ogg"),
        ("animation", "video/mp4"),
        ("video_note", "video/mp4"),
    ):
        raw = message.get(key)
        if not isinstance(raw, Mapping):
            continue
        file_id = optional_text(raw.get("file_id")) or f"{key}-unknown"
        result.append(
            ChannelAttachment(
                id=file_id,
                filename=optional_text(raw.get("file_name")) or f"{key}-{file_id}",
                content_type=optional_text(raw.get("mime_type")) or default_type,
                size_bytes=int_value(raw.get("file_size"), 0),
            )
        )
    return tuple(result)


class TelegramAdapter:
    """Telegram Bot API webhook adapter."""

    provider = Provider.TELEGRAM
    capabilities = AdapterCapabilities(
        provider=Provider.TELEGRAM,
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
        # Telegram has no delivery receipts in Bot API updates.
        native_delivery_receipts=False,
        outbound_text_replies=True,
        max_text_chars=4096,
        max_attachment_bytes=5_000_000,
        max_attachments=10,
        setup=(
            "Set the Telegram webhook URL to /v1/messaging/webhooks/telegram with "
            "secret_token matching OMNIGENT_MESSAGING_TELEGRAM_WEBHOOK_SECRET."
        ),
        limitations=(
            "Telegram does not provide delivery receipts; edits arrive as edited_message.",
            "Attachment downloads need getFile and are outside this adapter; "
            "only metadata is parsed.",
            "Telegram rate limits are roughly 30 messages/second overall and 1/second per chat.",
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
        del raw_body, now_ms
        if not secret:
            raise AdapterConfigurationError("Telegram webhook secret is not configured")
        normalized = normalized_headers(headers)
        supplied = normalized.get("x-telegram-bot-api-secret-token")
        if not supplied or not hmac.compare_digest(supplied, secret):
            raise InvalidSignatureError("Telegram webhook secret token does not match")

    def parse_inbound(self, headers: Mapping[str, str], raw_body: bytes) -> ParsedInbound:
        del headers
        body = decode_json_object(raw_body)
        receipt = body.get("delivery_receipt")
        if isinstance(receipt, Mapping):
            message_id = required_text(receipt.get("message_id"), "message_id")
            return ParsedInbound(
                events=(
                    VerifiedInboundEvent(
                        provider=Provider.TELEGRAM,
                        event_id=required_text(
                            receipt.get("event_id") or body.get("update_id"), "update_id"
                        ),
                        kind=EventKind.DELIVERY_RECEIPT,
                        external_workspace_id=str(
                            receipt.get("chat_id")
                            or (receipt.get("chat") or {}).get("id", "telegram")
                        ),
                        external_channel_id=str(
                            receipt.get("chat_id") or (receipt.get("chat") or {}).get("id", "")
                        ),
                        channel_type=ChannelType.DM,
                        external_user_id=str(receipt.get("user_id") or ""),
                        external_message_id=message_id,
                        thread_key=str(receipt.get("thread_key") or message_id),
                        occurred_at_ms=ms_from_seconds(receipt.get("date") or time.time()),
                        delivery_status=str(receipt.get("status") or "delivered").lower(),
                        provider_message_id=message_id,
                    ),
                )
            )
        update = body.get("callback_query")
        if isinstance(update, Mapping):
            return ParsedInbound(events=(self._action_event(body, update),))

        edited = body.get("edited_message")
        message = body.get("message") or edited
        if not isinstance(message, Mapping):
            return ParsedInbound(events=())
        update_id = required_text(body.get("update_id"), "update_id")
        chat = message.get("chat")
        if not isinstance(chat, Mapping):
            raise MalformedProviderEvent("Telegram update is missing chat")
        sender = message.get("from")
        if not isinstance(sender, Mapping):
            sender = {}
        external_channel_id = required_text(chat.get("id"), "chat.id")
        message_id = required_text(message.get("message_id"), "message_id")
        external_user_id = str(sender.get("id") or "")
        attachments = _attachments(message)
        text = str(message.get("text") or message.get("caption") or "")
        reply_raw = message.get("reply_to_message")
        reply_to = (
            optional_text(reply_raw.get("message_id")) if isinstance(reply_raw, Mapping) else None
        )
        thread_raw = optional_text(message.get("message_thread_id"))
        if edited is not None:
            kind = EventKind.EDIT
        elif reply_to is not None:
            kind = EventKind.REPLY
        elif attachments and not text.strip():
            kind = EventKind.ATTACHMENT
        else:
            kind = EventKind.MESSAGE
        thread_key = thread_raw or reply_to or message_id
        display_name = optional_text(
            " ".join(
                part
                for part in (
                    sender.get("username"),
                    sender.get("first_name"),
                )
                if isinstance(part, str) and part.strip()
            )
        )
        occurred = message.get("edit_date") if edited is not None else None
        occurred = occurred or message.get("date") or time.time()
        event = VerifiedInboundEvent(
            provider=Provider.TELEGRAM,
            event_id=update_id,
            kind=kind,
            external_workspace_id=external_channel_id,
            external_channel_id=external_channel_id,
            channel_type=_channel_type(str(chat.get("type") or "")),
            external_user_id=external_user_id,
            external_user_name=display_name,
            external_message_id=message_id,
            thread_key=thread_key,
            reply_to_message_id=reply_to,
            occurred_at_ms=ms_from_seconds(occurred),
            text=text,
            attachments=attachments,
            is_self=bool(sender.get("is_bot")),
        )
        return ParsedInbound(events=(event,))

    def _action_event(
        self, body: Mapping[str, Any], callback: Mapping[str, Any]
    ) -> VerifiedInboundEvent:
        sender = callback.get("from")
        if not isinstance(sender, Mapping):
            sender = {}
        message = callback.get("message")
        if not isinstance(message, Mapping):
            message = {}
        chat = message.get("chat")
        if not isinstance(chat, Mapping):
            chat = {}
        external_channel_id = str(chat.get("id") or sender.get("id") or "")
        message_id = str(message.get("message_id") or callback.get("id") or "action")
        return VerifiedInboundEvent(
            provider=Provider.TELEGRAM,
            event_id=required_text(callback.get("id") or body.get("update_id"), "callback.id"),
            kind=EventKind.ACTION,
            external_workspace_id=external_channel_id,
            external_channel_id=external_channel_id,
            channel_type=_channel_type(str(chat.get("type") or "private")),
            external_user_id=str(sender.get("id") or ""),
            external_user_name=optional_text(sender.get("username")),
            external_message_id=message_id,
            thread_key=str(message_id),
            occurred_at_ms=int(time.time() * 1000),
            action_name=optional_text(callback.get("data")),
            text=str(callback.get("data") or ""),
            is_self=False,
        )

    def format_outbound(
        self, message: OutboundMessage, *, max_chars: int, content_visibility: str
    ) -> dict[str, Any]:
        del content_visibility
        limit = min(max_chars, self.capabilities.max_text_chars)
        payload: dict[str, Any] = {
            "chat_id": message.external_channel_id,
            "text": truncate_text(message.text, limit),
            "disable_web_page_preview": True,
        }
        if message.reply_to_message_id:
            payload["reply_to_message_id"] = message.reply_to_message_id
        if message.thread_key:
            payload["message_thread_id"] = message.thread_key
        if message.operation is Operation.EDIT and message.reply_to_message_id:
            payload["message_id"] = message.reply_to_message_id
        return {
            "provider": Provider.TELEGRAM.value,
            "method": "editMessageText" if message.operation is Operation.EDIT else "sendMessage",
            "payload": payload,
        }
