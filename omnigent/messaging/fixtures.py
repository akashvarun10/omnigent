"""Synthetic fixtures and a recording transport for tests without outbound calls."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections import deque
from typing import Any

from omnigent.messaging.contracts import DeliveryResult, VerifiedInboundEvent
from omnigent.messaging.delivery import DeliveryAttempt, OutboundTransport
from omnigent.messaging.store import ChannelRecord, DeliveryRecord, PairingRecord, ThreadRecord


class RecordingTransport(OutboundTransport):
    """Records every attempted send and returns queued synthetic results."""

    def __init__(self, results: list[DeliveryResult] | None = None) -> None:
        self.attempts: list[DeliveryAttempt] = []
        self._results: deque[DeliveryResult] = deque(results or [])

    def send(self, attempt: DeliveryAttempt) -> DeliveryResult:
        self.attempts.append(attempt)
        if self._results:
            return self._results.popleft()
        return DeliveryResult(
            ok=True,
            provider_message_id=f"provider-msg-{len(self.attempts)}",
            http_status=200,
        )


def slack_signed_request(
    body: dict[str, Any],
    signing_secret: str,
    *,
    timestamp: int | None = None,
) -> tuple[dict[str, str], bytes]:
    raw = json.dumps(body, separators=(",", ":")).encode()
    ts = str(int(time.time()) if timestamp is None else timestamp)
    signature = (
        "v0="
        + hmac.new(
            signing_secret.encode(),
            b"v0:" + ts.encode() + b":" + raw,
            hashlib.sha256,
        ).hexdigest()
    )
    return {
        "X-Slack-Request-Timestamp": ts,
        "X-Slack-Signature": signature,
    }, raw


def telegram_signed_request(body: dict[str, Any], secret: str) -> tuple[dict[str, str], bytes]:
    return {"X-Telegram-Bot-Api-Secret-Token": secret}, json.dumps(
        body, separators=(",", ":")
    ).encode()


def whatsapp_signed_request(body: dict[str, Any], app_secret: str) -> tuple[dict[str, str], bytes]:
    raw = json.dumps(body, separators=(",", ":")).encode()
    signature = "sha256=" + hmac.new(app_secret.encode(), raw, hashlib.sha256).hexdigest()
    return {"X-Hub-Signature-256": signature}, raw


def document_channel(
    *,
    provider: str = "slack",
    external_workspace_id: str = "T0TEST",
    external_channel_id: str = "C0TEST",
    channel_type: str = "private_channel",
    bot_id: str = "bot_jarvis",
    owner_user_id: str = "alice@example.com",
) -> dict[str, Any]:
    return {
        "bot_id": bot_id,
        "provider": provider,
        "external_workspace_id": external_workspace_id,
        "external_channel_id": external_channel_id,
        "channel_type": channel_type,
        "owner_user_id": owner_user_id,
    }


def slack_message_event(
    *,
    event_id: str,
    text: str,
    user: str = "U0ALICE",
    channel: str = "C0TEST",
    team: str = "T0TEST",
    workspace: str | None = None,
    ts: str = "1700000000.000100",
    thread_ts: str | None = None,
    subtype: str | None = None,
    files: list[dict[str, Any]] | None = None,
    channel_type: str = "mpim",
    bot_id: str | None = None,
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "type": "message",
        "channel": channel,
        "channel_type": channel_type,
        "user": user,
        "text": text,
        "ts": ts,
        "event_ts": ts,
    }
    if thread_ts:
        event["thread_ts"] = thread_ts
    if subtype:
        event["subtype"] = subtype
    if files:
        event["files"] = files
    if bot_id:
        event["bot_id"] = bot_id
    return {
        "type": "event_callback",
        "event_id": event_id,
        "team_id": workspace or team,
        "event": event,
    }


def serialized(
    channel: ChannelRecord,
    pairing: PairingRecord | None = None,
    thread: ThreadRecord | None = None,
    delivery: DeliveryRecord | None = None,
    event: VerifiedInboundEvent | None = None,
) -> str:
    return json.dumps(
        {
            "channel": channel.to_json(),
            "pairing": pairing.to_json() if pairing else None,
            "thread": thread.to_json() if thread else None,
            "delivery": delivery.to_json() if delivery else None,
            "event": str(event) if event else None,
        },
        sort_keys=True,
    )
