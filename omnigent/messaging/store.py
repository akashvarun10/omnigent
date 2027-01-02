"""Durable storage for universal messaging channels, pairings and delivery ledgers."""

from __future__ import annotations

import hashlib
import json
import secrets
import time
import uuid
from dataclasses import dataclass
from typing import Any, Literal, TypeVar

from sqlalchemy import delete, func, select, tuple_, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from omnigent.db.account_authority import require_active_account
from omnigent.db.db_models import current_workspace_id
from omnigent.db.messaging_models import (
    SqlMessagingChannel,
    SqlMessagingDelivery,
    SqlMessagingEvent,
    SqlMessagingPairing,
    SqlMessagingPairingCode,
    SqlMessagingThread,
)
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)
from omnigent.messaging.contracts import (
    DeliveryResult,
    EventKind,
    Operation,
    OutboundMessage,
    Provider,
)
from omnigent.messaging.settings import ChannelSettings

_T = TypeVar("_T")

PAIRING_CODE_TTL_SECONDS = 600
EVENT_DEDUPE_TTL_SECONDS = 7 * 86_400
DELIVERY_RETENTION_SECONDS = 90 * 86_400
DELIVERY_MAX_ATTEMPTS = 5
DELIVERY_BACKOFF_BASE_SECONDS = 5
DELIVERY_BACKOFF_CAP_SECONDS = 3_600
_LIST_PAGE_MAX = 100


class MessagingStoreError(ValueError):
    """Base refusal from the messaging store."""


class ChannelUnavailableError(MessagingStoreError):
    """The destination channel is disconnected, revoked or missing."""


class DeliveryConflictError(MessagingStoreError):
    """A delivery key was reused with a different destination or body."""


class DeliveryRateLimitError(MessagingStoreError):
    """The channel's rolling hourly outbound limit is exhausted."""

    def __init__(self, message: str, *, retry_after_seconds: int) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


@dataclass(frozen=True)
class ChannelRecord:
    id: str
    owner_user_id: str
    bot_id: str
    provider: str
    external_workspace_id: str
    external_channel_id: str
    channel_type: str
    status: str
    settings: ChannelSettings
    created_at: int
    updated_at: int

    def to_json(self) -> dict[str, Any]:
        return {
            "object": "messaging.channel",
            "id": self.id,
            "bot_id": self.bot_id,
            "provider": self.provider,
            "external_workspace_id": self.external_workspace_id,
            "external_channel_id": self.external_channel_id,
            "channel_type": self.channel_type,
            "status": self.status,
            "settings": self.settings.to_json(),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class PairingRecord:
    id: str
    owner_user_id: str
    bot_id: str
    provider: str
    external_workspace_id: str
    external_user_id: str
    external_channel_id: str | None
    display_name: str | None
    status: str
    created_at: int
    updated_at: int
    revoked_at: int | None

    def to_json(self) -> dict[str, Any]:
        return {
            "object": "messaging.pairing",
            "id": self.id,
            "bot_id": self.bot_id,
            "provider": self.provider,
            "external_workspace_id": self.external_workspace_id,
            "external_user_id": self.external_user_id,
            "external_channel_id": self.external_channel_id,
            "display_name": self.display_name,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "revoked_at": self.revoked_at,
        }


@dataclass(frozen=True)
class ThreadRecord:
    id: str
    owner_user_id: str
    bot_id: str
    pairing_id: str
    channel_id: str
    provider: str
    external_workspace_id: str
    external_channel_id: str
    thread_key: str
    channel_type: str
    session_scope: str
    session_id: str
    last_order_ms: int | None
    last_order_event_id: str | None
    created_at: int
    updated_at: int

    def to_json(self) -> dict[str, Any]:
        return {
            "object": "messaging.thread",
            "id": self.id,
            "bot_id": self.bot_id,
            "pairing_id": self.pairing_id,
            "channel_id": self.channel_id,
            "provider": self.provider,
            "external_workspace_id": self.external_workspace_id,
            "external_channel_id": self.external_channel_id,
            "thread_key": self.thread_key,
            "channel_type": self.channel_type,
            "session_scope": self.session_scope,
            "session_id": self.session_id,
            "last_order_ms": self.last_order_ms,
            "last_order_event_id": self.last_order_event_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class InboundEventRecord:
    provider: str
    event_id: str
    owner_user_id: str | None
    channel_id: str | None
    pairing_id: str | None
    kind: str | None
    outcome: str | None
    detail: dict[str, Any]
    received_at: int
    expires_at: int

    def to_json(self) -> dict[str, Any]:
        return {
            "object": "messaging.event",
            "provider": self.provider,
            "event_id": self.event_id,
            "outcome": self.outcome,
            "kind": self.kind,
            "channel_id": self.channel_id,
            "pairing_id": self.pairing_id,
            "received_at": self.received_at,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class DeliveryRecord:
    id: str
    owner_user_id: str
    bot_id: str
    channel_id: str
    pairing_id: str | None
    provider: str
    external_workspace_id: str
    external_channel_id: str
    thread_key: str | None
    reply_to_message_id: str | None
    delivery_key: str
    operation: str
    status: str
    attempts: int
    max_attempts: int
    next_attempt_at: int
    payload: dict[str, Any]
    content_digest: str
    provider_message_id: str | None
    last_error_code: str | None
    last_http_status: int | None
    receipt_status: str | None
    receipt_updated_at: int | None
    expires_at: int
    created_at: int
    updated_at: int

    def to_json(self) -> dict[str, Any]:
        return {
            "object": "messaging.delivery",
            "id": self.id,
            "bot_id": self.bot_id,
            "channel_id": self.channel_id,
            "provider": self.provider,
            "delivery_key": self.delivery_key,
            "operation": self.operation,
            "status": self.status,
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "next_attempt_at": self.next_attempt_at,
            "provider_message_id": self.provider_message_id,
            "last_error_code": self.last_error_code,
            "last_http_status": self.last_http_status,
            "receipt_status": self.receipt_status,
            "receipt_updated_at": self.receipt_updated_at,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _channel_from_row(row: SqlMessagingChannel) -> ChannelRecord:
    try:
        settings = ChannelSettings.model_validate_json(row.settings_json)
    except Exception:  # noqa: BLE001 - fall back to safe defaults on damaged settings
        settings = ChannelSettings()
    return ChannelRecord(
        id=row.id,
        owner_user_id=row.owner_user_id,
        bot_id=row.bot_id,
        provider=row.provider,
        external_workspace_id=row.external_workspace_id,
        external_channel_id=row.external_channel_id,
        channel_type=row.channel_type,
        status=row.status,
        settings=settings,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _pairing_from_row(row: SqlMessagingPairing) -> PairingRecord:
    return PairingRecord(
        id=row.id,
        owner_user_id=row.owner_user_id,
        bot_id=row.bot_id,
        provider=row.provider,
        external_workspace_id=row.external_workspace_id,
        external_user_id=row.external_user_id,
        external_channel_id=row.external_channel_id,
        display_name=row.display_name,
        status=row.status,
        created_at=row.created_at,
        updated_at=row.updated_at,
        revoked_at=row.revoked_at,
    )


def _thread_from_row(row: SqlMessagingThread) -> ThreadRecord:
    return ThreadRecord(
        id=row.id,
        owner_user_id=row.owner_user_id,
        bot_id=row.bot_id,
        pairing_id=row.pairing_id,
        channel_id=row.channel_id,
        provider=row.provider,
        external_workspace_id=row.external_workspace_id,
        external_channel_id=row.external_channel_id,
        thread_key=row.thread_key,
        channel_type=row.channel_type,
        session_scope=row.session_scope,
        session_id=row.session_id,
        last_order_ms=row.last_order_ms,
        last_order_event_id=row.last_order_event_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _event_from_row(row: SqlMessagingEvent) -> InboundEventRecord:
    detail: dict[str, Any] = {}
    if row.detail_json:
        try:
            parsed = json.loads(row.detail_json)
            if isinstance(parsed, dict):
                detail = parsed
        except ValueError:
            detail = {}
    return InboundEventRecord(
        provider=row.provider,
        event_id=row.event_id,
        owner_user_id=row.owner_user_id,
        channel_id=row.channel_id,
        pairing_id=row.pairing_id,
        kind=row.kind,
        outcome=row.outcome,
        detail=detail,
        received_at=row.received_at,
        expires_at=row.expires_at,
    )


def _delivery_from_row(row: SqlMessagingDelivery) -> DeliveryRecord:
    payload: dict[str, Any] = {}
    try:
        parsed = json.loads(row.payload_json)
        if isinstance(parsed, dict):
            payload = parsed
    except ValueError:
        payload = {}
    return DeliveryRecord(
        id=row.id,
        owner_user_id=row.owner_user_id,
        bot_id=row.bot_id,
        channel_id=row.channel_id,
        pairing_id=row.pairing_id,
        provider=row.provider,
        external_workspace_id=row.external_workspace_id,
        external_channel_id=row.external_channel_id,
        thread_key=row.thread_key,
        reply_to_message_id=row.reply_to_message_id,
        delivery_key=row.delivery_key,
        operation=row.operation,
        status=row.status,
        attempts=row.attempts,
        max_attempts=row.max_attempts,
        next_attempt_at=row.next_attempt_at,
        payload=payload,
        content_digest=row.content_digest,
        provider_message_id=row.provider_message_id,
        last_error_code=row.last_error_code,
        last_http_status=row.last_http_status,
        receipt_status=row.receipt_status,
        receipt_updated_at=row.receipt_updated_at,
        expires_at=row.expires_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def thread_mapping_key(
    provider: str,
    external_workspace_id: str,
    external_channel_id: str,
    thread_key: str,
    pairing_id: str,
) -> str:
    raw = json.dumps(
        [provider, external_workspace_id, external_channel_id, thread_key, pairing_id],
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(raw).hexdigest()


def _delivery_digest(message: OutboundMessage) -> str:
    payload = {
        "operation": message.operation.value,
        "external_workspace_id": message.external_workspace_id,
        "external_channel_id": message.external_channel_id,
        "thread_key": message.thread_key,
        "reply_to_message_id": message.reply_to_message_id,
        "text": message.text,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _insert_if_missing(
    session: Session,
    model: type[SqlMessagingEvent],
    values: dict[str, Any],
    conflict_columns: list[str],
) -> bool:
    dialect = session.get_bind().dialect.name
    stmt: Any
    if dialect == "sqlite":
        stmt = (
            sqlite_insert(model)
            .values(**values)
            .on_conflict_do_nothing(index_elements=conflict_columns)
        )
    elif dialect == "mysql":
        stmt = (
            mysql_insert(model).values(**values).on_duplicate_key_update(event_id=model.event_id)
        )
    else:
        stmt = (
            pg_insert(model)
            .values(**values)
            .on_conflict_do_nothing(index_elements=conflict_columns)
        )
    result = session.execute(stmt)
    rowcount = getattr(result, "rowcount", 0)
    return isinstance(rowcount, int) and rowcount > 0


class MessagingStore:
    """Bounded CRUD for messaging channels, pairings, threads, events and deliveries."""

    def __init__(self, storage_location: str) -> None:
        self._engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.messaging_store"
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.messaging_store", immediate=True
        )

    @property
    def storage_location(self) -> str:
        return str(self._engine.url)

    # ── Channels ────────────────────────────────────────────────────────────

    def upsert_channel(
        self,
        owner_user_id: str | None,
        *,
        bot_id: str,
        provider: Provider | str,
        external_workspace_id: str,
        external_channel_id: str,
        channel_type: str,
        settings: ChannelSettings,
        now: int | None = None,
    ) -> ChannelRecord:
        provider_value = Provider(provider).value
        owner = owner_user_id or "local"
        timestamp = int(time.time()) if now is None else now

        def write(session: Session) -> ChannelRecord:
            require_active_account(session, owner_user_id)
            row = session.execute(
                select(SqlMessagingChannel)
                .where(
                    SqlMessagingChannel.workspace_id == current_workspace_id(),
                    SqlMessagingChannel.provider == provider_value,
                    SqlMessagingChannel.external_workspace_id == external_workspace_id,
                    SqlMessagingChannel.external_channel_id == external_channel_id,
                    SqlMessagingChannel.bot_id == bot_id,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if row is None:
                row = SqlMessagingChannel(
                    workspace_id=current_workspace_id(),
                    id=f"mch_{uuid.uuid4().hex}",
                    owner_user_id=owner,
                    bot_id=bot_id,
                    provider=provider_value,
                    external_workspace_id=external_workspace_id,
                    external_channel_id=external_channel_id,
                    channel_type=channel_type,
                    status="active",
                    settings_json=settings.model_dump_json(),
                    created_at=timestamp,
                    updated_at=timestamp,
                )
                session.add(row)
                session.flush()
            else:
                row.owner_user_id = owner
                row.channel_type = channel_type
                row.status = "active"
                row.settings_json = settings.model_dump_json()
                row.updated_at = timestamp
            return _channel_from_row(row)

        return run_write_transaction(self._session_immediate, "upsert_channel", write)

    def list_channels(
        self,
        owner_user_id: str | None,
        bot_id: str,
        *,
        after: str | None = None,
        limit: int = 50,
    ) -> tuple[list[ChannelRecord], str | None]:
        owner = owner_user_id or "local"
        page_size = max(1, min(limit, _LIST_PAGE_MAX))
        with self._session("list_channels") as session:
            stmt = (
                select(SqlMessagingChannel)
                .where(
                    SqlMessagingChannel.workspace_id == current_workspace_id(),
                    SqlMessagingChannel.owner_user_id == owner,
                    SqlMessagingChannel.bot_id == bot_id,
                )
                .order_by(SqlMessagingChannel.id)
                .limit(page_size + 1)
            )
            if after is not None:
                stmt = stmt.where(SqlMessagingChannel.id > after)
            rows = list(session.scalars(stmt).all())
        next_cursor = rows[page_size].id if len(rows) > page_size else None
        return [_channel_from_row(row) for row in rows[:page_size]], next_cursor

    def get_channel(
        self, owner_user_id: str | None, bot_id: str, channel_id: str
    ) -> ChannelRecord | None:
        owner = owner_user_id or "local"
        with self._session("get_channel") as session:
            row = session.scalar(
                select(SqlMessagingChannel).where(
                    SqlMessagingChannel.workspace_id == current_workspace_id(),
                    SqlMessagingChannel.owner_user_id == owner,
                    SqlMessagingChannel.bot_id == bot_id,
                    SqlMessagingChannel.id == channel_id,
                )
            )
        return _channel_from_row(row) if row is not None else None

    def get_channel_by_id(self, channel_id: str) -> ChannelRecord | None:
        with self._session("get_channel_by_id") as session:
            row = session.scalar(
                select(SqlMessagingChannel).where(
                    SqlMessagingChannel.workspace_id == current_workspace_id(),
                    SqlMessagingChannel.id == channel_id,
                )
            )
        return _channel_from_row(row) if row is not None else None

    def find_channels_by_destination(
        self,
        provider: Provider | str,
        external_workspace_id: str,
        external_channel_id: str,
    ) -> list[ChannelRecord]:
        provider_value = Provider(provider).value
        with self._session("find_channels_by_destination") as session:
            rows = session.scalars(
                select(SqlMessagingChannel)
                .where(
                    SqlMessagingChannel.workspace_id == current_workspace_id(),
                    SqlMessagingChannel.provider == provider_value,
                    SqlMessagingChannel.external_workspace_id == external_workspace_id,
                    SqlMessagingChannel.external_channel_id == external_channel_id,
                )
                .order_by(SqlMessagingChannel.id)
                .limit(5)
            ).all()
        return [_channel_from_row(row) for row in rows]

    def set_channel_status(
        self,
        owner_user_id: str | None,
        bot_id: str,
        channel_id: str,
        status: Literal["active", "disconnected", "revoked"],
        *,
        revoke_pairings: bool = False,
        now: int | None = None,
    ) -> ChannelRecord | None:
        owner = owner_user_id or "local"
        timestamp = int(time.time()) if now is None else now

        def write(session: Session) -> ChannelRecord | None:
            require_active_account(session, owner_user_id)
            row = session.execute(
                select(SqlMessagingChannel)
                .where(
                    SqlMessagingChannel.workspace_id == current_workspace_id(),
                    SqlMessagingChannel.owner_user_id == owner,
                    SqlMessagingChannel.bot_id == bot_id,
                    SqlMessagingChannel.id == channel_id,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if row is None:
                return None
            row.status = status
            row.updated_at = timestamp
            if revoke_pairings:
                pairings = session.scalars(
                    select(SqlMessagingPairing)
                    .where(
                        SqlMessagingPairing.workspace_id == current_workspace_id(),
                        SqlMessagingPairing.owner_user_id == owner,
                        SqlMessagingPairing.bot_id == bot_id,
                        SqlMessagingPairing.provider == row.provider,
                        SqlMessagingPairing.external_workspace_id == row.external_workspace_id,
                        (SqlMessagingPairing.external_channel_id == row.external_channel_id)
                        | (SqlMessagingPairing.external_channel_id.is_(None)),
                    )
                    .order_by(SqlMessagingPairing.id)
                    .limit(_LIST_PAGE_MAX)
                    .with_for_update()
                ).all()
                for pairing in pairings:
                    pairing.status = "revoked"
                    pairing.revoked_at = timestamp
                    pairing.updated_at = timestamp
                threads = session.scalars(
                    select(SqlMessagingThread)
                    .where(
                        SqlMessagingThread.workspace_id == current_workspace_id(),
                        SqlMessagingThread.provider == row.provider,
                        SqlMessagingThread.external_workspace_id == row.external_workspace_id,
                        SqlMessagingThread.external_channel_id == row.external_channel_id,
                    )
                    .order_by(SqlMessagingThread.id)
                    .limit(_LIST_PAGE_MAX)
                ).all()
                for thread in threads:
                    session.delete(thread)
            if status in ("disconnected", "revoked"):
                error_code = "access_revoked" if status == "revoked" else "channel_disconnected"
                deliveries = session.scalars(
                    select(SqlMessagingDelivery)
                    .where(
                        SqlMessagingDelivery.workspace_id == current_workspace_id(),
                        SqlMessagingDelivery.owner_user_id == owner,
                        SqlMessagingDelivery.bot_id == bot_id,
                        SqlMessagingDelivery.channel_id == channel_id,
                        SqlMessagingDelivery.status.in_(("pending", "retry_wait")),
                    )
                    .order_by(SqlMessagingDelivery.id)
                    .limit(_LIST_PAGE_MAX)
                    .with_for_update()
                ).all()
                for delivery in deliveries:
                    delivery.status = "denied"
                    delivery.last_error_code = error_code
                    delivery.updated_at = timestamp
            session.flush()
            return _channel_from_row(row)

        return run_write_transaction(self._session_immediate, "set_channel_status", write)

    # ── Pairings ────────────────────────────────────────────────────────────

    def create_pairing_code(
        self,
        owner_user_id: str | None,
        *,
        bot_id: str,
        provider: Provider | str,
        external_workspace_id: str,
        external_channel_id: str | None,
        ttl_seconds: int = PAIRING_CODE_TTL_SECONDS,
        now: int | None = None,
    ) -> tuple[str, int]:
        owner = owner_user_id or "local"
        timestamp = int(time.time()) if now is None else now
        expires_at = timestamp + ttl_seconds
        code = secrets.token_hex(6).upper()
        code_hash = hashlib.sha256(code.encode()).hexdigest()
        provider_value = Provider(provider).value

        def write(session: Session) -> None:
            require_active_account(session, owner_user_id)
            expired = session.scalars(
                select(SqlMessagingPairingCode)
                .where(
                    SqlMessagingPairingCode.workspace_id == current_workspace_id(),
                    SqlMessagingPairingCode.expires_at < timestamp,
                )
                .order_by(
                    SqlMessagingPairingCode.expires_at,
                    SqlMessagingPairingCode.code_hash,
                )
                .limit(100)
            ).all()
            for row in expired:
                session.delete(row)
            session.add(
                SqlMessagingPairingCode(
                    workspace_id=current_workspace_id(),
                    code_hash=code_hash,
                    owner_user_id=owner,
                    bot_id=bot_id,
                    provider=provider_value,
                    external_workspace_id=external_workspace_id,
                    external_channel_id=external_channel_id,
                    created_at=timestamp,
                    expires_at=expires_at,
                    consumed_at=None,
                )
            )
            session.flush()

        run_write_transaction(self._session_immediate, "create_pairing_code", write)
        return code, expires_at

    def consume_pairing_code(
        self,
        *,
        code: str,
        provider: Provider | str,
        external_workspace_id: str,
        external_channel_id: str,
        external_user_id: str,
        channel_bot_id: str,
        display_name: str | None = None,
        now: int | None = None,
    ) -> PairingRecord | None:
        timestamp = int(time.time()) if now is None else now
        provider_value = Provider(provider).value
        cleaned = code.strip().upper()
        code_hash = hashlib.sha256(cleaned.encode()).hexdigest()

        def write(session: Session) -> PairingRecord | None:
            code_row = session.execute(
                select(SqlMessagingPairingCode)
                .where(
                    SqlMessagingPairingCode.workspace_id == current_workspace_id(),
                    SqlMessagingPairingCode.code_hash == code_hash,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if (
                code_row is None
                or code_row.consumed_at is not None
                or code_row.expires_at < timestamp
                or code_row.provider != provider_value
                or code_row.external_workspace_id != external_workspace_id
                or code_row.bot_id != channel_bot_id
                or (
                    code_row.external_channel_id is not None
                    and code_row.external_channel_id != external_channel_id
                )
            ):
                return None
            require_active_account(session, code_row.owner_user_id)
            code_row.consumed_at = timestamp
            pairing_row = session.execute(
                select(SqlMessagingPairing)
                .where(
                    SqlMessagingPairing.workspace_id == current_workspace_id(),
                    SqlMessagingPairing.provider == provider_value,
                    SqlMessagingPairing.external_workspace_id == external_workspace_id,
                    SqlMessagingPairing.external_user_id == external_user_id,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if pairing_row is None:
                pairing_row = SqlMessagingPairing(
                    workspace_id=current_workspace_id(),
                    id=f"mpa_{uuid.uuid4().hex}",
                    owner_user_id=code_row.owner_user_id,
                    bot_id=code_row.bot_id,
                    provider=provider_value,
                    external_workspace_id=external_workspace_id,
                    external_user_id=external_user_id,
                    external_channel_id=external_channel_id,
                    display_name=display_name,
                    status="active",
                    created_at=timestamp,
                    updated_at=timestamp,
                    revoked_at=None,
                )
                session.add(pairing_row)
            else:
                pairing_row.owner_user_id = code_row.owner_user_id
                pairing_row.bot_id = code_row.bot_id
                pairing_row.external_channel_id = external_channel_id
                pairing_row.display_name = display_name
                pairing_row.status = "active"
                pairing_row.updated_at = timestamp
                pairing_row.revoked_at = None
            session.flush()
            return _pairing_from_row(pairing_row)

        return run_write_transaction(self._session_immediate, "consume_pairing_code", write)

    def find_pairing(
        self,
        provider: Provider | str,
        external_workspace_id: str,
        external_user_id: str,
    ) -> PairingRecord | None:
        provider_value = Provider(provider).value
        with self._session("find_pairing") as session:
            row = session.scalar(
                select(SqlMessagingPairing).where(
                    SqlMessagingPairing.workspace_id == current_workspace_id(),
                    SqlMessagingPairing.provider == provider_value,
                    SqlMessagingPairing.external_workspace_id == external_workspace_id,
                    SqlMessagingPairing.external_user_id == external_user_id,
                )
            )
        return _pairing_from_row(row) if row is not None else None

    def get_pairing_by_id(self, pairing_id: str) -> PairingRecord | None:
        with self._session("get_pairing_by_id") as session:
            row = session.scalar(
                select(SqlMessagingPairing).where(
                    SqlMessagingPairing.workspace_id == current_workspace_id(),
                    SqlMessagingPairing.id == pairing_id,
                )
            )
        return _pairing_from_row(row) if row is not None else None

    def list_pairings(
        self,
        owner_user_id: str | None,
        bot_id: str,
        *,
        after: str | None = None,
        limit: int = 50,
    ) -> tuple[list[PairingRecord], str | None]:
        owner = owner_user_id or "local"
        page_size = max(1, min(limit, _LIST_PAGE_MAX))
        with self._session("list_pairings") as session:
            stmt = (
                select(SqlMessagingPairing)
                .where(
                    SqlMessagingPairing.workspace_id == current_workspace_id(),
                    SqlMessagingPairing.owner_user_id == owner,
                    SqlMessagingPairing.bot_id == bot_id,
                )
                .order_by(SqlMessagingPairing.id)
                .limit(page_size + 1)
            )
            if after is not None:
                stmt = stmt.where(SqlMessagingPairing.id > after)
            rows = list(session.scalars(stmt).all())
        next_cursor = rows[page_size].id if len(rows) > page_size else None
        return [_pairing_from_row(row) for row in rows[:page_size]], next_cursor

    def revoke_pairing(
        self,
        owner_user_id: str | None,
        bot_id: str,
        pairing_id: str,
        *,
        now: int | None = None,
    ) -> PairingRecord | None:
        owner = owner_user_id or "local"
        timestamp = int(time.time()) if now is None else now

        def write(session: Session) -> PairingRecord | None:
            require_active_account(session, owner_user_id)
            row = session.execute(
                select(SqlMessagingPairing)
                .where(
                    SqlMessagingPairing.workspace_id == current_workspace_id(),
                    SqlMessagingPairing.owner_user_id == owner,
                    SqlMessagingPairing.bot_id == bot_id,
                    SqlMessagingPairing.id == pairing_id,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if row is None:
                return None
            row.status = "revoked"
            row.revoked_at = timestamp
            row.updated_at = timestamp
            threads = session.scalars(
                select(SqlMessagingThread)
                .where(
                    SqlMessagingThread.workspace_id == current_workspace_id(),
                    SqlMessagingThread.pairing_id == pairing_id,
                )
                .order_by(SqlMessagingThread.id)
                .limit(_LIST_PAGE_MAX)
            ).all()
            for thread in threads:
                session.delete(thread)
            session.flush()
            return _pairing_from_row(row)

        return run_write_transaction(self._session_immediate, "revoke_pairing", write)

    # ── Thread mappings ─────────────────────────────────────────────────────

    def get_thread_mapping(
        self,
        *,
        provider: Provider | str,
        external_workspace_id: str,
        external_channel_id: str,
        thread_key: str,
        pairing_id: str,
    ) -> ThreadRecord | None:
        key = thread_mapping_key(
            Provider(provider).value,
            external_workspace_id,
            external_channel_id,
            thread_key,
            pairing_id,
        )
        with self._session("get_thread_mapping") as session:
            row = session.scalar(
                select(SqlMessagingThread).where(
                    SqlMessagingThread.workspace_id == current_workspace_id(),
                    SqlMessagingThread.mapping_key == key,
                )
            )
        return _thread_from_row(row) if row is not None else None

    def create_thread_mapping(
        self,
        *,
        owner_user_id: str | None,
        bot_id: str,
        pairing_id: str,
        channel_id: str,
        provider: Provider | str,
        external_workspace_id: str,
        external_channel_id: str,
        thread_key: str,
        channel_type: str,
        session_scope: str,
        session_id: str,
        now: int | None = None,
    ) -> ThreadRecord:
        timestamp = int(time.time()) if now is None else now
        owner = owner_user_id or "local"
        provider_value = Provider(provider).value
        key = thread_mapping_key(
            provider_value,
            external_workspace_id,
            external_channel_id,
            thread_key,
            pairing_id,
        )

        def write(session: Session) -> ThreadRecord:
            existing = session.scalar(
                select(SqlMessagingThread).where(
                    SqlMessagingThread.workspace_id == current_workspace_id(),
                    SqlMessagingThread.mapping_key == key,
                )
            )
            if existing is not None:
                return _thread_from_row(existing)
            row = SqlMessagingThread(
                workspace_id=current_workspace_id(),
                id=f"mth_{uuid.uuid4().hex}",
                mapping_key=key,
                owner_user_id=owner,
                bot_id=bot_id,
                pairing_id=pairing_id,
                channel_id=channel_id,
                provider=provider_value,
                external_workspace_id=external_workspace_id,
                external_channel_id=external_channel_id,
                thread_key=thread_key,
                channel_type=channel_type,
                session_scope=session_scope,
                session_id=session_id,
                last_order_ms=None,
                last_order_event_id=None,
                created_at=timestamp,
                updated_at=timestamp,
            )
            session.add(row)
            session.flush()
            return _thread_from_row(row)

        return run_write_transaction(self._session_immediate, "create_thread_mapping", write)

    def get_thread_by_id(self, thread_id: str) -> ThreadRecord | None:
        with self._session("get_thread_by_id") as session:
            row = session.scalar(
                select(SqlMessagingThread).where(
                    SqlMessagingThread.workspace_id == current_workspace_id(),
                    SqlMessagingThread.id == thread_id,
                )
            )
        return _thread_from_row(row) if row is not None else None

    def latest_thread_for_session(self, session_id: str) -> ThreadRecord | None:
        with self._session("latest_thread_for_session") as session:
            row = session.scalar(
                select(SqlMessagingThread)
                .where(
                    SqlMessagingThread.workspace_id == current_workspace_id(),
                    SqlMessagingThread.session_id == session_id,
                )
                .order_by(
                    SqlMessagingThread.updated_at.desc(),
                    SqlMessagingThread.id.desc(),
                )
                .limit(1)
            )
        return _thread_from_row(row) if row is not None else None

    def advance_thread_order(
        self,
        thread_id: str,
        occurred_at_ms: int,
        event_id: str,
        *,
        now: int | None = None,
    ) -> bool:
        """Accept an event only if it is not older than the thread's high-water mark."""
        timestamp = int(time.time()) if now is None else now

        def write(session: Session) -> bool:
            row = session.execute(
                select(SqlMessagingThread)
                .where(
                    SqlMessagingThread.workspace_id == current_workspace_id(),
                    SqlMessagingThread.id == thread_id,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if row is None:
                return False
            if row.last_order_ms is not None and occurred_at_ms < row.last_order_ms:
                return False
            row.last_order_ms = occurred_at_ms
            row.last_order_event_id = event_id
            row.updated_at = timestamp
            return True

        return run_write_transaction(self._session_immediate, "advance_thread_order", write)

    # ── Inbound event dedupe ────────────────────────────────────────────────

    def claim_event(
        self,
        provider: Provider | str,
        event_id: str,
        kind: EventKind | str | None,
        *,
        now: int | None = None,
        ttl_seconds: int = EVENT_DEDUPE_TTL_SECONDS,
    ) -> bool:
        """Insert the provider event ID; False means it was already seen."""
        timestamp = int(time.time()) if now is None else now
        provider_value = Provider(provider).value
        kind_value = kind.value if isinstance(kind, EventKind) else kind

        def write(session: Session) -> bool:
            return _insert_if_missing(
                session,
                SqlMessagingEvent,
                {
                    "workspace_id": current_workspace_id(),
                    "provider": provider_value,
                    "event_id": event_id,
                    "owner_user_id": None,
                    "channel_id": None,
                    "pairing_id": None,
                    "kind": kind_value,
                    "outcome": None,
                    "detail_json": None,
                    "received_at": timestamp,
                    "expires_at": timestamp + ttl_seconds,
                },
                ["workspace_id", "provider", "event_id"],
            )

        return run_write_transaction(self._session_immediate, "claim_event", write)

    def record_event_outcome(
        self,
        provider: Provider | str,
        event_id: str,
        *,
        owner_user_id: str | None = None,
        channel_id: str | None = None,
        pairing_id: str | None = None,
        outcome: str,
        detail: dict[str, Any] | None = None,
    ) -> None:
        provider_value = Provider(provider).value
        detail_json = json.dumps(detail or {}, separators=(",", ":"), default=str)[:4000]

        def write(session: Session) -> None:
            session.execute(
                update(SqlMessagingEvent)
                .where(
                    SqlMessagingEvent.workspace_id == current_workspace_id(),
                    SqlMessagingEvent.provider == provider_value,
                    SqlMessagingEvent.event_id == event_id,
                )
                .values(
                    owner_user_id=owner_user_id,
                    channel_id=channel_id,
                    pairing_id=pairing_id,
                    outcome=outcome,
                    detail_json=detail_json,
                )
            )

        run_write_transaction(self._session_immediate, "record_event_outcome", write)

    def get_event(self, provider: Provider | str, event_id: str) -> InboundEventRecord | None:
        provider_value = Provider(provider).value
        with self._session("get_event") as session:
            row = session.scalar(
                select(SqlMessagingEvent).where(
                    SqlMessagingEvent.workspace_id == current_workspace_id(),
                    SqlMessagingEvent.provider == provider_value,
                    SqlMessagingEvent.event_id == event_id,
                )
            )
        return _event_from_row(row) if row is not None else None

    # ── Delivery ledger ─────────────────────────────────────────────────────

    def enqueue_delivery(
        self,
        owner_user_id: str | None,
        *,
        channel_id: str,
        message: OutboundMessage,
        pairing_id: str | None = None,
        max_attempts: int = DELIVERY_MAX_ATTEMPTS,
        now: int | None = None,
    ) -> tuple[DeliveryRecord, bool]:
        owner = owner_user_id or "local"
        timestamp = int(time.time()) if now is None else now
        digest = _delivery_digest(message)

        def write(session: Session) -> tuple[DeliveryRecord, bool]:
            require_active_account(session, owner_user_id)
            channel = session.execute(
                select(SqlMessagingChannel)
                .where(
                    SqlMessagingChannel.workspace_id == current_workspace_id(),
                    SqlMessagingChannel.owner_user_id == owner,
                    SqlMessagingChannel.id == channel_id,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if channel is None:
                raise ChannelUnavailableError("Messaging channel not found")
            if channel.status != "active":
                raise ChannelUnavailableError(
                    f"Messaging channel is {channel.status}; reconnect before sending"
                )
            provider_value_local = channel.provider
            existing = session.scalar(
                select(SqlMessagingDelivery).where(
                    SqlMessagingDelivery.workspace_id == current_workspace_id(),
                    SqlMessagingDelivery.provider == provider_value_local,
                    SqlMessagingDelivery.delivery_key == message.delivery_key,
                )
            )
            if existing is not None:
                if existing.content_digest != digest:
                    raise DeliveryConflictError(
                        "A delivery key was reused with different content or destination"
                    )
                return _delivery_from_row(existing), False
            try:
                settings = ChannelSettings.model_validate_json(channel.settings_json)
            except Exception:  # noqa: BLE001
                settings = ChannelSettings()
            hour_start = timestamp - DELIVERY_BACKOFF_CAP_SECONDS
            count = (
                session.scalar(
                    select(func.count())
                    .select_from(SqlMessagingDelivery)
                    .where(
                        SqlMessagingDelivery.workspace_id == current_workspace_id(),
                        SqlMessagingDelivery.channel_id == channel_id,
                        SqlMessagingDelivery.created_at >= hour_start,
                    )
                )
                or 0
            )
            if count >= settings.rate_limit_per_hour:
                oldest = session.scalar(
                    select(func.min(SqlMessagingDelivery.created_at)).where(
                        SqlMessagingDelivery.workspace_id == current_workspace_id(),
                        SqlMessagingDelivery.channel_id == channel_id,
                        SqlMessagingDelivery.created_at >= hour_start,
                    )
                )
                retry_after = max(1, int(oldest or timestamp) + 3600 - timestamp)
                raise DeliveryRateLimitError(
                    "Messaging channel outbound rate limit reached; retry later",
                    retry_after_seconds=retry_after,
                )
            payload = {
                "text": message.text,
                "operation": message.operation.value,
                "thread_key": message.thread_key,
                "reply_to_message_id": message.reply_to_message_id,
            }
            row = SqlMessagingDelivery(
                workspace_id=current_workspace_id(),
                id=f"mdl_{uuid.uuid4().hex}",
                owner_user_id=owner,
                bot_id=channel.bot_id,
                channel_id=channel.id,
                pairing_id=pairing_id,
                provider=provider_value_local,
                external_workspace_id=channel.external_workspace_id,
                external_channel_id=channel.external_channel_id,
                thread_key=message.thread_key,
                reply_to_message_id=message.reply_to_message_id,
                delivery_key=message.delivery_key,
                operation=message.operation.value,
                status="pending",
                attempts=0,
                max_attempts=max_attempts,
                next_attempt_at=timestamp,
                payload_json=json.dumps(payload, separators=(",", ":")),
                content_digest=digest,
                provider_message_id=None,
                last_error_code=None,
                last_http_status=None,
                receipt_status=None,
                receipt_updated_at=None,
                expires_at=timestamp + DELIVERY_RETENTION_SECONDS,
                created_at=timestamp,
                updated_at=timestamp,
            )
            session.add(row)
            session.flush()
            return _delivery_from_row(row), True

        return run_write_transaction(self._session_immediate, "enqueue_delivery", write)

    def claim_delivery(self, delivery_id: str, *, now: int | None = None) -> DeliveryRecord | None:
        timestamp = int(time.time()) if now is None else now

        def write(session: Session) -> DeliveryRecord | None:
            row = session.execute(
                select(SqlMessagingDelivery)
                .where(
                    SqlMessagingDelivery.workspace_id == current_workspace_id(),
                    SqlMessagingDelivery.id == delivery_id,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if row is None:
                return None
            if row.status in ("pending", "retry_wait") and row.attempts >= row.max_attempts:
                row.status = "failed"
                row.last_error_code = "retry_exhausted"
                row.updated_at = timestamp
                session.flush()
                return None
            if row.status not in ("pending", "retry_wait") or row.next_attempt_at > timestamp:
                return None
            row.status = "sending"
            row.attempts += 1
            row.updated_at = timestamp
            session.flush()
            return _delivery_from_row(row)

        return run_write_transaction(self._session_immediate, "claim_delivery", write)

    def list_due_delivery_ids(self, *, now: int | None = None, limit: int = 20) -> list[str]:
        timestamp = int(time.time()) if now is None else now
        page = max(1, min(limit, 100))
        with self._session("list_due_delivery_ids") as session:
            return list(
                session.scalars(
                    select(SqlMessagingDelivery.id)
                    .where(
                        SqlMessagingDelivery.workspace_id == current_workspace_id(),
                        SqlMessagingDelivery.status.in_(("pending", "retry_wait")),
                        SqlMessagingDelivery.next_attempt_at <= timestamp,
                    )
                    .order_by(
                        SqlMessagingDelivery.next_attempt_at,
                        SqlMessagingDelivery.id,
                    )
                    .limit(page)
                ).all()
            )

    def next_delivery_due_at(self) -> int | None:
        with self._session("next_delivery_due_at") as session:
            return session.scalar(
                select(SqlMessagingDelivery.next_attempt_at)
                .where(
                    SqlMessagingDelivery.workspace_id == current_workspace_id(),
                    SqlMessagingDelivery.status.in_(("pending", "retry_wait")),
                )
                .order_by(
                    SqlMessagingDelivery.next_attempt_at,
                    SqlMessagingDelivery.id,
                )
                .limit(1)
            )

    def record_delivery_outcome(
        self,
        delivery_id: str,
        result: DeliveryResult,
        *,
        now: int | None = None,
    ) -> DeliveryRecord | None:
        timestamp = int(time.time()) if now is None else now

        def write(session: Session) -> DeliveryRecord | None:
            row = session.execute(
                select(SqlMessagingDelivery)
                .where(
                    SqlMessagingDelivery.workspace_id == current_workspace_id(),
                    SqlMessagingDelivery.id == delivery_id,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if row is None or row.status != "sending":
                return None
            if result.ok:
                row.status = "delivered"
                row.provider_message_id = result.provider_message_id
                row.last_error_code = None
                row.last_http_status = result.http_status
            elif result.retryable and row.attempts < row.max_attempts:
                row.status = "retry_wait"
                if result.retry_after_seconds is not None and result.retry_after_seconds > 0:
                    delay = int(result.retry_after_seconds)
                else:
                    delay = min(
                        DELIVERY_BACKOFF_CAP_SECONDS,
                        DELIVERY_BACKOFF_BASE_SECONDS * (2 ** max(0, row.attempts - 1)),
                    )
                row.next_attempt_at = timestamp + delay
                row.last_error_code = result.error_code or "transient_failure"
                row.last_http_status = result.http_status
            elif result.error_code in (
                "access_revoked",
                "channel_disconnected",
                "pairing_revoked",
                "replies_disabled",
            ):
                row.status = "denied"
                row.last_error_code = result.error_code
                row.last_http_status = result.http_status
            else:
                row.status = "failed"
                row.last_error_code = result.error_code or (
                    "retry_exhausted" if result.retryable else "permanent_failure"
                )
                row.last_http_status = result.http_status
            row.updated_at = timestamp
            session.flush()
            return _delivery_from_row(row)

        return run_write_transaction(self._session_immediate, "record_delivery_outcome", write)

    def record_receipt(
        self,
        provider: Provider | str,
        provider_message_id: str,
        receipt_status: str,
        *,
        now: int | None = None,
    ) -> int:
        timestamp = int(time.time()) if now is None else now
        provider_value = Provider(provider).value

        def write(session: Session) -> int:
            rows = session.scalars(
                select(SqlMessagingDelivery)
                .where(
                    SqlMessagingDelivery.workspace_id == current_workspace_id(),
                    SqlMessagingDelivery.provider == provider_value,
                    SqlMessagingDelivery.provider_message_id == provider_message_id,
                )
                .order_by(SqlMessagingDelivery.id)
                .limit(10)
                .with_for_update()
            ).all()
            for row in rows:
                row.receipt_status = receipt_status
                row.receipt_updated_at = timestamp
                row.updated_at = timestamp
            return len(rows)

        return run_write_transaction(self._session_immediate, "record_receipt", write)

    def get_delivery(self, delivery_id: str) -> DeliveryRecord | None:
        with self._session("get_delivery") as session:
            row = session.scalar(
                select(SqlMessagingDelivery).where(
                    SqlMessagingDelivery.workspace_id == current_workspace_id(),
                    SqlMessagingDelivery.id == delivery_id,
                )
            )
        return _delivery_from_row(row) if row is not None else None

    def find_delivery_by_provider_message(
        self, channel_id: str, provider_message_id: str
    ) -> DeliveryRecord | None:
        with self._session("find_delivery_by_provider_message") as session:
            row = session.scalar(
                select(SqlMessagingDelivery).where(
                    SqlMessagingDelivery.workspace_id == current_workspace_id(),
                    SqlMessagingDelivery.channel_id == channel_id,
                    SqlMessagingDelivery.provider_message_id == provider_message_id,
                )
            )
        return _delivery_from_row(row) if row is not None else None

    def list_deliveries(
        self,
        owner_user_id: str | None,
        bot_id: str,
        channel_id: str,
        *,
        after: str | None = None,
        limit: int = 50,
    ) -> tuple[list[DeliveryRecord], str | None]:
        owner = owner_user_id or "local"
        page_size = max(1, min(limit, _LIST_PAGE_MAX))
        with self._session("list_deliveries") as session:
            stmt = (
                select(SqlMessagingDelivery)
                .where(
                    SqlMessagingDelivery.workspace_id == current_workspace_id(),
                    SqlMessagingDelivery.owner_user_id == owner,
                    SqlMessagingDelivery.bot_id == bot_id,
                    SqlMessagingDelivery.channel_id == channel_id,
                )
                .order_by(SqlMessagingDelivery.id)
                .limit(page_size + 1)
            )
            if after is not None:
                stmt = stmt.where(SqlMessagingDelivery.id > after)
            rows = list(session.scalars(stmt).all())
        next_cursor = rows[page_size].id if len(rows) > page_size else None
        return [_delivery_from_row(row) for row in rows[:page_size]], next_cursor

    # ── Retention ───────────────────────────────────────────────────────────

    def prune_expired(self, *, now: int | None = None, limit: int = 100) -> dict[str, int]:
        """Delete bounded batches of expired dedupe, code and delivery rows."""
        timestamp = int(time.time()) if now is None else now
        batch = max(1, min(limit, 200))

        def write(session: Session) -> dict[str, int]:
            event_rows = session.scalars(
                select(SqlMessagingEvent)
                .where(
                    SqlMessagingEvent.workspace_id == current_workspace_id(),
                    SqlMessagingEvent.expires_at < timestamp,
                )
                .order_by(
                    SqlMessagingEvent.expires_at,
                    SqlMessagingEvent.provider,
                    SqlMessagingEvent.event_id,
                )
                .limit(batch)
            ).all()
            if event_rows:
                session.execute(
                    delete(SqlMessagingEvent).where(
                        SqlMessagingEvent.workspace_id == current_workspace_id(),
                        tuple_(
                            SqlMessagingEvent.provider,
                            SqlMessagingEvent.event_id,
                        ).in_([(row.provider, row.event_id) for row in event_rows]),
                    )
                )
            code_rows = session.scalars(
                select(SqlMessagingPairingCode)
                .where(
                    SqlMessagingPairingCode.workspace_id == current_workspace_id(),
                    SqlMessagingPairingCode.expires_at < timestamp,
                )
                .order_by(
                    SqlMessagingPairingCode.expires_at,
                    SqlMessagingPairingCode.code_hash,
                )
                .limit(batch)
            ).all()
            if code_rows:
                session.execute(
                    delete(SqlMessagingPairingCode).where(
                        SqlMessagingPairingCode.workspace_id == current_workspace_id(),
                        SqlMessagingPairingCode.code_hash.in_(
                            [row.code_hash for row in code_rows]
                        ),
                    )
                )
            delivery_rows = session.scalars(
                select(SqlMessagingDelivery)
                .where(
                    SqlMessagingDelivery.workspace_id == current_workspace_id(),
                    SqlMessagingDelivery.expires_at < timestamp,
                )
                .order_by(
                    SqlMessagingDelivery.expires_at,
                    SqlMessagingDelivery.id,
                )
                .limit(batch)
            ).all()
            if delivery_rows:
                session.execute(
                    delete(SqlMessagingDelivery).where(
                        SqlMessagingDelivery.workspace_id == current_workspace_id(),
                        SqlMessagingDelivery.id.in_([row.id for row in delivery_rows]),
                    )
                )
            return {
                "events": len(event_rows),
                "pairing_codes": len(code_rows),
                "deliveries": len(delivery_rows),
            }

        return run_write_transaction(self._session_immediate, "prune_expired", write)


def message_from_delivery(record: DeliveryRecord) -> OutboundMessage:
    """Reconstruct the normalized outbound message stored with a delivery."""
    return OutboundMessage(
        operation=Operation(record.operation),
        external_workspace_id=record.external_workspace_id,
        external_channel_id=record.external_channel_id,
        thread_key=record.thread_key,
        text=str(record.payload.get("text") or ""),
        delivery_key=record.delivery_key,
        reply_to_message_id=record.reply_to_message_id,
    )
