"""Delivery attempts against an injectable outbound transport.

The default transport never calls a provider. Production wiring or tests inject
a transport that performs provider HTTP calls or returns deterministic fixtures.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from omnigent.messaging.adapters import get_adapter
from omnigent.messaging.contracts import DeliveryResult, OutboundMessage
from omnigent.messaging.store import (
    DeliveryRecord,
    MessagingStore,
    message_from_delivery,
)


@dataclass(frozen=True)
class DeliveryAttempt:
    """One claimed delivery ready to hand to a transport."""

    delivery: DeliveryRecord
    message: OutboundMessage
    preview: dict[str, object]


class OutboundTransport(Protocol):
    """Boundary that actually sends a formatted message to a provider."""

    def send(self, attempt: DeliveryAttempt) -> DeliveryResult:
        """Send one claimed delivery and return its provider outcome."""


class UnavailableTransport:
    """Safe default: records a retryable failure and never makes network calls."""

    def send(self, attempt: DeliveryAttempt) -> DeliveryResult:
        del attempt
        return DeliveryResult(
            ok=False,
            retryable=True,
            error_code="outbound_transport_unavailable",
        )


def attempt_delivery(
    store: MessagingStore,
    delivery_id: str,
    *,
    transport: OutboundTransport | None = None,
    now: int | None = None,
) -> DeliveryRecord | None:
    """Claim, send and record one delivery; returns the latest stored record."""
    claimed = store.claim_delivery(delivery_id, now=now)
    if claimed is None:
        return store.get_delivery(delivery_id)
    channel = store.get_channel_by_id(claimed.channel_id)
    if channel is None:
        return store.record_delivery_outcome(
            delivery_id,
            DeliveryResult(ok=False, retryable=False, error_code="channel_unavailable"),
            now=now,
        )
    if channel.status != "active":
        return store.record_delivery_outcome(
            delivery_id,
            DeliveryResult(
                ok=False,
                retryable=False,
                error_code=(
                    "access_revoked" if channel.status == "revoked" else "channel_disconnected"
                ),
            ),
            now=now,
        )
    if claimed.pairing_id is not None:
        pairing = store.get_pairing_by_id(claimed.pairing_id)
        if pairing is None or pairing.status != "active":
            return store.record_delivery_outcome(
                delivery_id,
                DeliveryResult(ok=False, retryable=False, error_code="access_revoked"),
                now=now,
            )
    settings = channel.settings
    if not settings.replies_enabled:
        return store.record_delivery_outcome(
            delivery_id,
            DeliveryResult(ok=False, retryable=False, error_code="replies_disabled"),
            now=now,
        )
    adapter = get_adapter(claimed.provider)
    if not adapter.capabilities.outbound_text_replies:
        return store.record_delivery_outcome(
            delivery_id,
            DeliveryResult(ok=False, retryable=False, error_code="outbound_not_supported"),
            now=now,
        )
    message = message_from_delivery(claimed)
    max_chars = min(
        settings.max_text_chars or adapter.capabilities.max_text_chars,
        adapter.capabilities.max_text_chars,
    )
    preview = adapter.format_outbound(
        message,
        max_chars=max_chars,
        content_visibility=settings.content_visibility,
    )
    attempt = DeliveryAttempt(delivery=claimed, message=message, preview=preview)
    sender = transport or UnavailableTransport()
    try:
        result = sender.send(attempt)
    except Exception:  # noqa: BLE001 - a transport crash is retried, not a 500
        result = DeliveryResult(
            ok=False,
            retryable=True,
            error_code="transport_error",
        )
    return store.record_delivery_outcome(delivery_id, result, now=now)


def attempt_due_deliveries(
    store: MessagingStore,
    *,
    transport: OutboundTransport | None = None,
    now: int | None = None,
    limit: int = 20,
) -> list[DeliveryRecord]:
    """Attempt a bounded batch of due deliveries."""
    results: list[DeliveryRecord] = []
    for delivery_id in store.list_due_delivery_ids(now=now, limit=limit):
        record = attempt_delivery(store, delivery_id, transport=transport, now=now)
        if record is not None:
            results.append(record)
    return results
