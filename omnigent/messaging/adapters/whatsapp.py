"""WhatsApp Cloud API adapter: HMAC-SHA256 verification and message/status parsing."""

from __future__ import annotations

import hashlib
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
    OutboundMessage,
    ParsedInbound,
    Provider,
    VerifiedInboundEvent,
    normalized_headers,
)


def _attachments(message: Mapping[str, Any]) -> tuple[ChannelAttachment, ...]:
    result: list[ChannelAttachment] = []
    for media_type, default_content in (
        ("image", "image/jpeg"),
        ("document", "application/pdf"),
        ("audio", "audio/ogg"),
        ("video", "video/mp4"),
        ("sticker", "image/webp"),
    ):
        raw = message.get(media_type)
        if not isinstance(raw, Mapping):
            continue
        attachment_id = optional_text(raw.get("id")) or f"{media_type}-unknown"
        result.append(
            ChannelAttachment(
                id=attachment_id,
                filename=optional_text(raw.get("filename")) or attachment_id,
                content_type=optional_text(raw.get("mime_type")) or default_content,
                size_bytes=int_value(raw.get("file_size") or raw.get("size"), 0),
                url=None,
            )
        )
    return tuple(result)


def _message_text(message: Mapping[str, Any]) -> str:
    text = message.get("text")
    if isinstance(text, Mapping) and isinstance(text.get("body"), str):
        return text["body"]
    if isinstance(text, str):
        return text
    if isinstance(message.get("button"), Mapping):
        return str(message["button"].get("text") or "")
    interactive = message.get("interactive")
    if isinstance(interactive, Mapping):
        for key in ("button_reply", "list_reply"):
            reply = interactive.get(key)
            if isinstance(reply, Mapping) and isinstance(reply.get("title"), str):
                return reply["title"]
    caption = message.get("caption")
    return str(caption) if isinstance(caption, str) else ""


class WhatsAppAdapter:
    """WhatsApp Cloud API webhook adapter."""

    provider = Provider.WHATSAPP
    capabilities = AdapterCapabilities(
        provider=Provider.WHATSAPP,
        supported_kinds=frozenset(
            {
                EventKind.MESSAGE,
                EventKind.REPLY,
                EventKind.ATTACHMENT,
                EventKind.DELIVERY_RECEIPT,
                EventKind.ACTION,
            }
        ),
        native_edits=False,
        native_replies=True,
        native_attachments=True,
        native_delivery_receipts=True,
        outbound_text_replies=False,
        max_text_chars=4096,
        max_attachment_bytes=16_000_000,
        max_attachments=1,
        setup=(
            "Point the WhatsApp Cloud API webhook at /v1/messaging/webhooks/whatsapp, set "
            "OMNIGENT_MESSAGING_WHATSAPP_APP_SECRET and OMNIGENT_MESSAGING_WHATSAPP_VERIFY_TOKEN."
        ),
        limitations=(
            "WhatsApp supports one media attachment per message and caps media at 16 MB.",
            "No native message edits; an edit is delivered as a new message.",
            "Business-initiated messages outside the 24-hour service window need "
            "approved templates; this adapter only previews text messages.",
            "Group support is limited in the Cloud API; group events need an "
            "explicit chat type fixture.",
            "Outbound replies are not wired for WhatsApp; preview formatting only.",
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
            raise AdapterConfigurationError("WhatsApp app secret is not configured")
        normalized = normalized_headers(headers)
        supplied = normalized.get("x-hub-signature-256")
        if not supplied or not supplied.startswith("sha256="):
            raise InvalidSignatureError("WhatsApp signature header is missing")
        expected = "sha256=" + hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, supplied):
            raise InvalidSignatureError("WhatsApp signature does not match")

    def verify_subscription(
        self, mode: str | None, token: str | None, challenge: str | None, verify_token: str
    ) -> str:
        if not verify_token:
            raise AdapterConfigurationError("WhatsApp verify token is not configured")
        if mode != "subscribe" or token is None or not hmac.compare_digest(token, verify_token):
            raise InvalidSignatureError("WhatsApp verification token does not match")
        return challenge or ""

    def parse_inbound(self, headers: Mapping[str, str], raw_body: bytes) -> ParsedInbound:
        del headers
        body = decode_json_object(raw_body)
        events: list[VerifiedInboundEvent] = []
        entries = body.get("entry")
        if not isinstance(entries, list):
            raise MalformedProviderEvent("WhatsApp payload is missing entry")
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            entry_id = str(entry.get("id") or "whatsapp")
            changes = entry.get("changes")
            if not isinstance(changes, list):
                continue
            for change in changes:
                if not isinstance(change, Mapping):
                    continue
                value = change.get("value")
                if not isinstance(value, Mapping):
                    continue
                metadata = value.get("metadata")
                if not isinstance(metadata, Mapping):
                    metadata = {}
                phone_number_id = str(metadata.get("phone_number_id") or entry_id)
                contacts = value.get("contacts")
                names: dict[str, str] = {}
                if isinstance(contacts, list):
                    for contact in contacts:
                        if isinstance(contact, Mapping) and contact.get("wa_id"):
                            profile = contact.get("profile")
                            if isinstance(profile, Mapping) and profile.get("name"):
                                names[str(contact["wa_id"])] = str(profile["name"])
                messages = value.get("messages")
                if isinstance(messages, list):
                    for message in messages:
                        if isinstance(message, Mapping):
                            events.append(
                                self._message_event(message, entry_id, phone_number_id, names)
                            )
                statuses = value.get("statuses")
                if isinstance(statuses, list):
                    for status in statuses:
                        if isinstance(status, Mapping):
                            events.append(self._status_event(status, entry_id, phone_number_id))
        return ParsedInbound(events=tuple(events))

    def _message_event(
        self,
        message: Mapping[str, Any],
        entry_id: str,
        phone_number_id: str,
        names: Mapping[str, str],
    ) -> VerifiedInboundEvent:
        message_id = required_text(message.get("id"), "messages[].id")
        sender = required_text(message.get("from"), "messages[].from")
        attachments = _attachments(message)
        text = _message_text(message)
        context = message.get("context")
        reply_to = optional_text(context.get("id")) if isinstance(context, Mapping) else None
        if reply_to:
            kind = EventKind.REPLY
        elif attachments and not text.strip():
            kind = EventKind.ATTACHMENT
        else:
            kind = EventKind.MESSAGE
        chat_type = optional_text(message.get("chat_type")) or (
            "group" if sender.endswith("@g.us") else "dm"
        )
        channel_type = ChannelType.GROUP if chat_type == "group" else ChannelType.DM
        return VerifiedInboundEvent(
            provider=Provider.WHATSAPP,
            event_id=message_id,
            kind=kind,
            external_workspace_id=phone_number_id or entry_id,
            external_channel_id=sender,
            channel_type=channel_type,
            external_user_id=sender,
            external_user_name=names.get(sender),
            external_message_id=message_id,
            thread_key=reply_to or message_id,
            reply_to_message_id=reply_to,
            occurred_at_ms=ms_from_seconds(message.get("timestamp") or time.time()),
            text=text,
            attachments=attachments,
            is_self=bool(message.get("from_me")),
        )

    def _status_event(
        self, status: Mapping[str, Any], entry_id: str, phone_number_id: str
    ) -> VerifiedInboundEvent:
        message_id = required_text(status.get("id"), "statuses[].id")
        status_name = required_text(status.get("status"), "statuses[].status").lower()
        timestamp = str(status.get("timestamp") or int(time.time()))
        return VerifiedInboundEvent(
            provider=Provider.WHATSAPP,
            event_id=f"{message_id}:{status_name}:{timestamp}",
            kind=EventKind.DELIVERY_RECEIPT,
            external_workspace_id=phone_number_id or entry_id,
            external_channel_id=str(status.get("recipient_id") or phone_number_id),
            channel_type=ChannelType.DM,
            external_user_id=str(status.get("recipient_id") or ""),
            external_message_id=message_id,
            thread_key=message_id,
            occurred_at_ms=ms_from_seconds(status.get("timestamp") or time.time()),
            delivery_status=status_name,
            provider_message_id=message_id,
        )

    def format_outbound(
        self, message: OutboundMessage, *, max_chars: int, content_visibility: str
    ) -> dict[str, Any]:
        del content_visibility
        limit = min(max_chars, self.capabilities.max_text_chars)
        payload: dict[str, Any] = {
            "messaging_product": "whatsapp",
            "to": message.external_channel_id,
            "type": "text",
            "text": {"body": truncate_text(message.text, limit), "preview_url": False},
        }
        if message.reply_to_message_id:
            payload["context"] = {"message_id": message.reply_to_message_id}
        return {
            "provider": Provider.WHATSAPP.value,
            "method": "POST /{phone_number_id}/messages",
            "payload": payload,
        }
