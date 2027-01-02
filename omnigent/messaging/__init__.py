"""Universal messaging adapters, identity boundaries, pairing and delivery ledger."""

from omnigent.messaging.contracts import (
    AdapterCapabilities,
    ChannelAttachment,
    ChannelType,
    DeliveryResult,
    EventKind,
    Operation,
    OutboundMessage,
    Provider,
    VerifiedInboundEvent,
)
from omnigent.messaging.settings import ChannelSettings

__all__ = [
    "AdapterCapabilities",
    "ChannelAttachment",
    "ChannelSettings",
    "ChannelType",
    "DeliveryResult",
    "EventKind",
    "Operation",
    "OutboundMessage",
    "Provider",
    "VerifiedInboundEvent",
]
