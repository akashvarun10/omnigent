"""Provider-neutral contracts for verified inbound and outbound channel messages."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol


class Provider(StrEnum):
    """Messaging providers supported by the server adapter layer."""

    SLACK = "slack"
    TELEGRAM = "telegram"
    DISCORD = "discord"
    WHATSAPP = "whatsapp"


class ChannelType(StrEnum):
    """Where a verified provider event took place."""

    DM = "dm"
    GROUP = "group"
    PRIVATE_CHANNEL = "private_channel"
    PUBLIC_CHANNEL = "public_channel"


class EventKind(StrEnum):
    """Verified inbound event shapes defined by every adapter contract."""

    MESSAGE = "message"
    EDIT = "edit"
    REPLY = "reply"
    ATTACHMENT = "attachment"
    DELIVERY_RECEIPT = "delivery_receipt"
    ACTION = "action"


class Operation(StrEnum):
    """Outbound delivery operation."""

    SEND = "send"
    EDIT = "edit"
    REPLY = "reply"


class AdapterContractError(ValueError):
    """Base error for malformed provider payloads or verification failures."""


class InvalidSignatureError(AdapterContractError):
    """The provider request failed signature or shared-secret verification."""


class AdapterConfigurationError(AdapterContractError):
    """The provider's verification secret or public key is not configured."""


class MalformedProviderEvent(AdapterContractError):
    """A verified provider payload is missing required fields."""


class WebhookRejected(Exception):
    """A verified event was refused by identity, access or content policy."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.detail = detail or {}


@dataclass(frozen=True)
class AdapterCapabilities:
    """What a provider adapter can natively represent, with documented limits."""

    provider: Provider
    supported_kinds: frozenset[EventKind]
    native_edits: bool
    native_replies: bool
    native_attachments: bool
    native_delivery_receipts: bool
    outbound_text_replies: bool
    max_text_chars: int
    max_attachment_bytes: int
    max_attachments: int
    setup: str
    limitations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider.value,
            "supported_kinds": sorted(kind.value for kind in self.supported_kinds),
            "native_edits": self.native_edits,
            "native_replies": self.native_replies,
            "native_attachments": self.native_attachments,
            "native_delivery_receipts": self.native_delivery_receipts,
            "outbound_text_replies": self.outbound_text_replies,
            "max_text_chars": self.max_text_chars,
            "max_attachment_bytes": self.max_attachment_bytes,
            "max_attachments": self.max_attachments,
            "setup": self.setup,
            "limitations": list(self.limitations),
        }


@dataclass(frozen=True)
class ChannelAttachment:
    """Metadata for an inbound attachment; bytes are never fetched by this layer."""

    id: str
    filename: str
    content_type: str
    size_bytes: int
    url: str | None = None


@dataclass(frozen=True)
class VerifiedInboundEvent:
    """One normalized provider event after signature verification and parsing."""

    provider: Provider
    event_id: str
    kind: EventKind
    external_workspace_id: str
    external_channel_id: str
    channel_type: ChannelType
    external_user_id: str
    external_message_id: str
    thread_key: str
    occurred_at_ms: int
    text: str = ""
    external_user_name: str | None = None
    reply_to_message_id: str | None = None
    attachments: tuple[ChannelAttachment, ...] = ()
    is_self: bool = False
    delivery_status: str | None = None
    provider_message_id: str | None = None
    action_name: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class OutboundMessage:
    """A normalized outbound message to format for a provider preview or delivery."""

    operation: Operation
    external_workspace_id: str
    external_channel_id: str
    thread_key: str | None
    text: str
    delivery_key: str
    reply_to_message_id: str | None = None


@dataclass(frozen=True)
class DeliveryResult:
    """The outcome of one delivery attempt against a provider transport."""

    ok: bool
    provider_message_id: str | None = None
    retryable: bool = False
    retry_after_seconds: int | None = None
    error_code: str | None = None
    http_status: int | None = None


@dataclass(frozen=True)
class ParsedInbound:
    """Events plus optional provider verification response (challenge/pong)."""

    events: tuple[VerifiedInboundEvent, ...] = ()
    response_body: dict[str, Any] | str | None = None


class ChannelAdapter(Protocol):
    """One messaging provider's verification, parsing and outbound formatting.

    Adapters are pure: they perform no network calls and write no state.
    """

    provider: Provider
    capabilities: AdapterCapabilities

    def verify_inbound(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
        secret: str,
        *,
        now_ms: int | None = None,
    ) -> None:
        """Verify provider authenticity or raise :class:`InvalidSignatureError`."""

    def parse_inbound(self, headers: Mapping[str, str], raw_body: bytes) -> ParsedInbound:
        """Parse a verified body into normalized events or a challenge response."""

    def format_outbound(
        self, message: OutboundMessage, *, max_chars: int, content_visibility: str
    ) -> dict[str, Any]:
        """Render a provider API request preview without performing network I/O."""


def header_value(headers: Mapping[str, str], name: str) -> str | None:
    """Read a header case-insensitively from a plain mapping."""
    lowered = name.lower()
    for key, value in headers.items():
        if key.lower() == lowered:
            return value
    return None


def normalized_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Lower-case header keys for adapters."""
    return {key.lower(): value for key, value in headers.items()}


__all__: Sequence[str] = (
    "AdapterCapabilities",
    "AdapterConfigurationError",
    "AdapterContractError",
    "ChannelAdapter",
    "ChannelAttachment",
    "ChannelType",
    "DeliveryResult",
    "EventKind",
    "InvalidSignatureError",
    "MalformedProviderEvent",
    "Operation",
    "OutboundMessage",
    "ParsedInbound",
    "Provider",
    "VerifiedInboundEvent",
    "WebhookRejected",
)
