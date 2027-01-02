"""Slack Events API adapter: HMAC signature verification and event parsing."""

from __future__ import annotations

import hashlib
import hmac
import time
from collections.abc import Mapping
from typing import Any

from omnigent.messaging.adapters.common import (
    decode_json_object,
    int_value,
    ms_from_slack_ts,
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

_REPLAY_WINDOW_SECONDS = 300


def _channel_type(channel_id: str, event: Mapping[str, Any]) -> ChannelType:
    raw = str(event.get("channel_type") or "").lower()
    if raw == "im" or channel_id.startswith("D"):
        return ChannelType.DM
    if raw == "mpim":
        return ChannelType.GROUP
    if raw == "group" or channel_id.startswith("G"):
        return ChannelType.PRIVATE_CHANNEL
    return ChannelType.PUBLIC_CHANNEL


def _attachments(event: Mapping[str, Any]) -> tuple[ChannelAttachment, ...]:
    files = event.get("files")
    if not isinstance(files, list):
        return ()
    result: list[ChannelAttachment] = []
    for raw in files:
        if not isinstance(raw, Mapping):
            continue
        file_id = optional_text(raw.get("id")) or "unknown"
        result.append(
            ChannelAttachment(
                id=file_id,
                filename=optional_text(raw.get("name")) or file_id,
                content_type=optional_text(raw.get("mimetype")) or "application/octet-stream",
                size_bytes=int_value(raw.get("size"), 0),
                url=optional_text(raw.get("url_private") or raw.get("permalink")),
            )
        )
    return tuple(result)


class SlackAdapter:
    """Slack Events API adapter using the app's signing secret."""

    provider = Provider.SLACK
    capabilities = AdapterCapabilities(
        provider=Provider.SLACK,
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
        # Slack Events API has no native delivery receipts; the contract parses
        # an explicit receipt fixture for transports that add them downstream.
        native_delivery_receipts=False,
        outbound_text_replies=True,
        max_text_chars=40_000,
        max_attachment_bytes=5_000_000,
        max_attachments=10,
        setup=(
            "Configure a Slack app with Event Subscriptions pointing at "
            "/v1/messaging/webhooks/slack and set OMNIGENT_MESSAGING_SLACK_SIGNING_SECRET."
        ),
        limitations=(
            "Socket Mode users still use the separate omnigent-slack integration.",
            "Slack caps attachment downloads and workspace admins control file access.",
            "Native delivery receipts are unavailable; retry state stays server-side.",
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
        if not secret:
            raise AdapterConfigurationError("Slack signing secret is not configured")
        normalized = normalized_headers(headers)
        timestamp = normalized.get("x-slack-request-timestamp")
        signature = normalized.get("x-slack-signature")
        if not timestamp or not signature:
            raise InvalidSignatureError("Slack signature headers are missing")
        try:
            timestamp_s = int(timestamp)
        except ValueError as exc:
            raise InvalidSignatureError("Slack request timestamp is invalid") from exc
        now_s = int(time.time()) if now_ms is None else now_ms // 1000
        if abs(now_s - timestamp_s) > _REPLAY_WINDOW_SECONDS:
            raise InvalidSignatureError("Slack request timestamp is outside the replay window")
        base = b"v0:" + timestamp.encode() + b":" + raw_body
        expected = "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise InvalidSignatureError("Slack signature does not match")

    def parse_inbound(self, headers: Mapping[str, str], raw_body: bytes) -> ParsedInbound:
        del headers
        body = decode_json_object(raw_body)
        body_type = body.get("type")
        if body_type == "url_verification":
            challenge = body.get("challenge")
            if not isinstance(challenge, str) or not challenge:
                raise MalformedProviderEvent("Slack URL verification has no challenge")
            return ParsedInbound(response_body={"challenge": challenge})

        delivery = body.get("delivery_receipt")
        if body_type == "delivery_receipt" or isinstance(delivery, Mapping):
            receipt = delivery if isinstance(delivery, Mapping) else body
            event_id = required_text(
                receipt.get("event_id") or receipt.get("id") or body.get("event_id"),
                "event_id",
            )
            message_id = required_text(
                receipt.get("message_ts") or receipt.get("message_id"),
                "message_ts",
            )
            event = VerifiedInboundEvent(
                provider=Provider.SLACK,
                event_id=event_id,
                kind=EventKind.DELIVERY_RECEIPT,
                external_workspace_id=required_text(
                    receipt.get("team_id") or body.get("team_id"), "team_id"
                ),
                external_channel_id=str(receipt.get("channel_id") or ""),
                channel_type=ChannelType.PUBLIC_CHANNEL,
                external_user_id="",
                external_message_id=message_id,
                thread_key=str(receipt.get("thread_ts") or message_id),
                occurred_at_ms=ms_from_slack_ts(receipt.get("event_ts"))
                or int(time.time() * 1000),
                delivery_status=str(receipt.get("status") or "delivered").lower(),
                provider_message_id=message_id,
            )
            return ParsedInbound(events=(event,))

        if body_type != "event_callback":
            raise MalformedProviderEvent("Unsupported Slack payload type")
        event_id = required_text(body.get("event_id"), "event_id")
        raw_event = body.get("event")
        if not isinstance(raw_event, Mapping):
            raise MalformedProviderEvent("Slack event payload is missing event")
        event = dict(raw_event)
        team_id = required_text(body.get("team_id") or event.get("team") or "unknown", "team_id")
        event_type = optional_text(event.get("type")) or ""
        if event_type in ("delivery_receipt", "message_delivery"):
            return ParsedInbound(events=(self._delivery_event(event_id, team_id, event),))
        if event_type not in ("message", "app_mention"):
            return ParsedInbound(events=())

        subtype = optional_text(event.get("subtype"))
        occurred_ms = ms_from_slack_ts(event.get("event_ts") or event.get("ts"))
        if occurred_ms <= 0:
            occurred_ms = int(time.time() * 1000)
        message = event.get("message") if subtype == "message_changed" else None
        if subtype == "message_changed" and isinstance(message, Mapping):
            inner = dict(message)
            kind = EventKind.EDIT
        else:
            inner = event
            kind = EventKind.MESSAGE

        channel_id = required_text(event.get("channel"), "channel")
        message_ts = required_text(
            inner.get("ts") or event.get("ts") or event.get("event_ts"), "ts"
        )
        user_id = optional_text(inner.get("user") or event.get("user")) or ""
        thread_ts = optional_text(inner.get("thread_ts") or event.get("thread_ts"))
        reply_to = thread_ts if thread_ts and thread_ts != message_ts else None
        attachments = _attachments(inner)
        text = str(inner.get("text") or "")
        if kind is EventKind.MESSAGE:
            if reply_to:
                kind = EventKind.REPLY
            elif attachments and not text.strip():
                kind = EventKind.ATTACHMENT
        thread_key = thread_ts or message_ts
        is_self = bool(
            inner.get("bot_id")
            or inner.get("subtype") in ("bot_message", "message_bot")
            or event.get("bot_id")
        )
        verified = VerifiedInboundEvent(
            provider=Provider.SLACK,
            event_id=event_id,
            kind=kind,
            external_workspace_id=team_id,
            external_channel_id=channel_id,
            channel_type=_channel_type(channel_id, event),
            external_user_id=user_id,
            external_user_name=optional_text(inner.get("username") or event.get("username")),
            external_message_id=message_ts,
            thread_key=thread_key,
            reply_to_message_id=reply_to,
            occurred_at_ms=occurred_ms,
            text=text,
            attachments=attachments,
            is_self=is_self,
        )
        return ParsedInbound(events=(verified,))

    def _delivery_event(
        self, event_id: str, team_id: str, event: Mapping[str, Any]
    ) -> VerifiedInboundEvent:
        message_id = required_text(event.get("message_ts") or event.get("ts"), "message_ts")
        return VerifiedInboundEvent(
            provider=Provider.SLACK,
            event_id=event_id,
            kind=EventKind.DELIVERY_RECEIPT,
            external_workspace_id=team_id,
            external_channel_id=str(event.get("channel") or ""),
            channel_type=ChannelType.PUBLIC_CHANNEL,
            external_user_id="",
            external_message_id=message_id,
            thread_key=str(event.get("thread_ts") or message_id),
            occurred_at_ms=ms_from_slack_ts(event.get("event_ts") or event.get("ts"))
            or int(time.time() * 1000),
            delivery_status=str(event.get("status") or "delivered").lower(),
            provider_message_id=message_id,
        )

    def format_outbound(
        self, message: OutboundMessage, *, max_chars: int, content_visibility: str
    ) -> dict[str, Any]:
        del content_visibility
        limit = min(max_chars, self.capabilities.max_text_chars)
        payload: dict[str, Any] = {
            "channel": message.external_channel_id,
            "text": truncate_text(message.text, limit),
        }
        if message.operation is Operation.EDIT:
            payload["ts"] = message.reply_to_message_id or message.thread_key
        elif message.thread_key or message.reply_to_message_id:
            payload["thread_ts"] = message.reply_to_message_id or message.thread_key
        return {
            "provider": Provider.SLACK.value,
            "method": "chat.update" if message.operation is Operation.EDIT else "chat.postMessage",
            "payload": payload,
        }
