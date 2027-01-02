"""SQLAlchemy models for universal messaging channels, pairings and delivery ledger.

These tables hold the server-side state for connecting Omnigent bots to
external messaging providers. They are feature-gated by ``universal_messaging``
and are only read or written while that flag is enabled.
"""

from __future__ import annotations

from sqlalchemy import BigInteger, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from omnigent.db.db_models import OmnigentBase, current_workspace_id


class SqlMessagingChannel(OmnigentBase):
    """One bot's configured external messaging destination."""

    __tablename__ = "messaging_channels"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    bot_id: Mapped[str] = mapped_column(String(64), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    external_workspace_id: Mapped[str] = mapped_column(String(128), nullable=False)
    external_channel_id: Mapped[str] = mapped_column(String(128), nullable=False)
    channel_type: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    settings_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "provider",
            "external_workspace_id",
            "external_channel_id",
            "bot_id",
            name="uq_messaging_channels_destination",
        ),
        Index(
            "ix_messaging_channels_owner",
            "workspace_id",
            "owner_user_id",
            "bot_id",
            "id",
        ),
        Index(
            "ix_messaging_channels_lookup",
            "workspace_id",
            "provider",
            "external_workspace_id",
            "external_channel_id",
            "status",
            "id",
        ),
    )


class SqlMessagingPairing(OmnigentBase):
    """An explicit external-sender-to-account pairing for one bot."""

    __tablename__ = "messaging_pairings"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    bot_id: Mapped[str] = mapped_column(String(64), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    external_workspace_id: Mapped[str] = mapped_column(String(128), nullable=False)
    external_user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    external_channel_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    display_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    revoked_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "provider",
            "external_workspace_id",
            "external_user_id",
            name="uq_messaging_pairings_sender",
        ),
        Index(
            "ix_messaging_pairings_owner",
            "workspace_id",
            "owner_user_id",
            "bot_id",
            "id",
        ),
    )


class SqlMessagingPairingCode(OmnigentBase):
    """Short-lived, single-use pairing code; only its SHA-256 digest is stored."""

    __tablename__ = "messaging_pairing_codes"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    code_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    bot_id: Mapped[str] = mapped_column(String(64), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    external_workspace_id: Mapped[str] = mapped_column(String(128), nullable=False)
    external_channel_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    expires_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    consumed_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    __table_args__ = (
        Index(
            "ix_messaging_pairing_codes_expiry",
            "expires_at",
            "workspace_id",
            "code_hash",
        ),
    )


class SqlMessagingThread(OmnigentBase):
    """A verified external thread mapped to one bot conversation session."""

    __tablename__ = "messaging_threads"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    mapping_key: Mapped[str] = mapped_column(String(64), nullable=False)
    owner_user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    bot_id: Mapped[str] = mapped_column(String(64), nullable=False)
    pairing_id: Mapped[str] = mapped_column(String(64), nullable=False)
    channel_id: Mapped[str] = mapped_column(String(64), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    external_workspace_id: Mapped[str] = mapped_column(String(128), nullable=False)
    external_channel_id: Mapped[str] = mapped_column(String(128), nullable=False)
    thread_key: Mapped[str] = mapped_column(String(256), nullable=False)
    channel_type: Mapped[str] = mapped_column(String(32), nullable=False)
    session_scope: Mapped[str] = mapped_column(String(16), nullable=False)
    session_id: Mapped[str] = mapped_column(String(128), nullable=False)
    last_order_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_order_event_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        UniqueConstraint("workspace_id", "mapping_key", name="uq_messaging_threads_mapping"),
        Index(
            "ix_messaging_threads_owner",
            "workspace_id",
            "owner_user_id",
            "bot_id",
            "updated_at",
            "id",
        ),
        Index(
            "ix_messaging_threads_session",
            "workspace_id",
            "session_id",
            "updated_at",
            "id",
        ),
    )


class SqlMessagingEvent(OmnigentBase):
    """Deduplication and audit record for a verified inbound provider event."""

    __tablename__ = "messaging_events"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    provider: Mapped[str] = mapped_column(String(32), primary_key=True)
    event_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    owner_user_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    channel_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    pairing_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    outcome: Mapped[str | None] = mapped_column(String(64), nullable=True)
    detail_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    received_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    expires_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        Index(
            "ix_messaging_events_expiry",
            "expires_at",
            "workspace_id",
            "provider",
            "event_id",
        ),
    )


class SqlMessagingDelivery(OmnigentBase):
    """Durable outbound delivery ledger with retries, rate limits and receipts."""

    __tablename__ = "messaging_deliveries"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    bot_id: Mapped[str] = mapped_column(String(64), nullable=False)
    channel_id: Mapped[str] = mapped_column(String(64), nullable=False)
    pairing_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    external_workspace_id: Mapped[str] = mapped_column(String(128), nullable=False)
    external_channel_id: Mapped[str] = mapped_column(String(128), nullable=False)
    thread_key: Mapped[str | None] = mapped_column(String(256), nullable=True)
    reply_to_message_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    delivery_key: Mapped[str] = mapped_column(String(128), nullable=False)
    operation: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    next_attempt_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    content_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_message_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    receipt_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    receipt_updated_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    expires_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "provider",
            "delivery_key",
            name="uq_messaging_deliveries_key",
        ),
        Index(
            "ix_messaging_deliveries_due",
            "workspace_id",
            "status",
            "next_attempt_at",
            "id",
        ),
        Index(
            "ix_messaging_deliveries_channel_hour",
            "workspace_id",
            "channel_id",
            "created_at",
            "id",
        ),
        Index(
            "ix_messaging_deliveries_message",
            "workspace_id",
            "channel_id",
            "provider_message_id",
            "id",
        ),
        Index(
            "ix_messaging_deliveries_provider_message",
            "workspace_id",
            "provider",
            "provider_message_id",
            "id",
        ),
        Index(
            "ix_messaging_deliveries_owner",
            "workspace_id",
            "owner_user_id",
            "bot_id",
            "channel_id",
            "id",
        ),
        Index(
            "ix_messaging_deliveries_expiry",
            "expires_at",
            "workspace_id",
            "id",
        ),
    )
