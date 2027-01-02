"""Validated per-channel settings for remote conversations and delivery."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from omnigent.messaging.contracts import ChannelType, Provider


class ChannelSettings(BaseModel):
    """Bot-level settings for one external channel destination.

    Defaults follow the text-only private-channel pilot: remote messages never
    receive private bot memory or tool output, attachments are bounded, and any
    tool action is denied unless an approval gate is available.
    """

    model_config = ConfigDict(extra="forbid")

    content_visibility: Literal["public_only", "summary"] = "public_only"
    allow_attachments: bool = False
    max_attachments: int = Field(default=4, ge=0, le=20)
    max_attachment_bytes: int = Field(default=5_000_000, ge=0, le=100_000_000)
    allowed_attachment_types: list[str] = Field(
        default_factory=lambda: [
            "text/plain",
            "image/png",
            "image/jpeg",
            "application/pdf",
        ],
        max_length=50,
    )
    replies_enabled: bool = False
    require_tool_approval: bool = True
    show_tool_details: bool = False
    session_scope: Literal["channel", "home"] = "channel"
    rate_limit_per_hour: int = Field(default=60, ge=1, le=10_000)
    max_text_chars: int | None = Field(default=None, ge=100, le=40_000)

    @field_validator("allowed_attachment_types")
    @classmethod
    def _normalize_types(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for value in values:
            item = value.strip().lower()
            if item and item not in cleaned:
                cleaned.append(item)
        return cleaned

    def validate_for_channel_type(self, channel_type: ChannelType) -> None:
        """Group conversations may never opt into the private Home Chat."""
        if self.session_scope == "home" and channel_type is not ChannelType.DM:
            raise ValueError("Group conversations must stay separate from private Home Chat")

    def to_json(self) -> dict[str, Any]:
        return self.model_dump()


def validate_channel_settings(
    raw: dict[str, Any] | None, channel_type: ChannelType
) -> ChannelSettings:
    settings = ChannelSettings.model_validate(raw or {})
    settings.validate_for_channel_type(channel_type)
    return settings


def default_settings_for(provider: Provider, channel_type: ChannelType) -> ChannelSettings:
    del provider
    settings = ChannelSettings()
    settings.validate_for_channel_type(channel_type)
    return settings
