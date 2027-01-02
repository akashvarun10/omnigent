"""Provider adapters for the universal messaging contract."""

from __future__ import annotations

from collections.abc import Mapping

from omnigent.messaging.adapters.discord import DiscordAdapter
from omnigent.messaging.adapters.slack import SlackAdapter
from omnigent.messaging.adapters.telegram import TelegramAdapter
from omnigent.messaging.adapters.whatsapp import WhatsAppAdapter
from omnigent.messaging.contracts import ChannelAdapter, Provider

_ADAPTERS: dict[Provider, ChannelAdapter] = {
    Provider.SLACK: SlackAdapter(),
    Provider.TELEGRAM: TelegramAdapter(),
    Provider.DISCORD: DiscordAdapter(),
    Provider.WHATSAPP: WhatsAppAdapter(),
}


def get_adapter(provider: Provider | str) -> ChannelAdapter:
    """Return the singleton adapter for *provider* or raise ``KeyError``."""
    resolved = provider if isinstance(provider, Provider) else Provider(provider)
    return _ADAPTERS[resolved]


def all_adapters() -> Mapping[Provider, ChannelAdapter]:
    return dict(_ADAPTERS)


__all__ = [
    "DiscordAdapter",
    "SlackAdapter",
    "TelegramAdapter",
    "WhatsAppAdapter",
    "all_adapters",
    "get_adapter",
]
