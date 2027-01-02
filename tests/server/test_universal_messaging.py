"""Universal messaging adapter contracts, pairing, identity boundaries and delivery ledger."""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI

from omnigent.messaging.adapters import get_adapter
from omnigent.messaging.contracts import (
    AdapterConfigurationError,
    ChannelType,
    DeliveryResult,
    EventKind,
    InvalidSignatureError,
    Operation,
    OutboundMessage,
    Provider,
    VerifiedInboundEvent,
    WebhookRejected,
)
from omnigent.messaging.delivery import attempt_delivery
from omnigent.messaging.fixtures import (
    RecordingTransport,
    slack_message_event,
    slack_signed_request,
    telegram_signed_request,
    whatsapp_signed_request,
)
from omnigent.messaging.identity import (
    sanitize_remote_content,
)
from omnigent.messaging.service import MessagingService
from omnigent.messaging.settings import ChannelSettings, validate_channel_settings
from omnigent.messaging.store import (
    DeliveryConflictError,
    DeliveryRateLimitError,
    MessagingStore,
    thread_mapping_key,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.bot_store import PRIMARY_BOT_ID, BotStore, clear_bot_store_cache
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.conftest import ControllableMockClient, _app_client
from tests.server.helpers import create_test_session

ALICE = "alice@example.com"
BOB = "bob@example.com"
SLACK_SECRET = "slack-signing-secret"
TELEGRAM_SECRET = "telegram-secret-token"
WHATSAPP_SECRET = "whatsapp-app-secret"
SLACK_OWNER_HEADERS = {"X-Forwarded-Email": ALICE}
SLACK_BOB_HEADERS = {"X-Forwarded-Email": BOB}


def _slack_channel_settings(**overrides: Any) -> ChannelSettings:
    return ChannelSettings(**overrides)


def _setup_channel_and_pairing(
    store: MessagingStore,
    *,
    owner: str = ALICE,
    bot_id: str = PRIMARY_BOT_ID,
    provider: Provider = Provider.SLACK,
    workspace: str = "T0TEST",
    channel: str = "C0TEST",
    channel_type: str = "private_channel",
    user: str = "U0ALICE",
    settings: ChannelSettings | None = None,
):
    channel_record = store.upsert_channel(
        owner,
        bot_id=bot_id,
        provider=provider,
        external_workspace_id=workspace,
        external_channel_id=channel,
        channel_type=channel_type,
        settings=settings or _slack_channel_settings(),
    )
    code, _ = store.create_pairing_code(
        owner,
        bot_id=bot_id,
        provider=provider,
        external_workspace_id=workspace,
        external_channel_id=channel,
    )
    pairing = store.consume_pairing_code(
        code=code,
        provider=provider,
        external_workspace_id=workspace,
        external_channel_id=channel,
        external_user_id=user,
        channel_bot_id=bot_id,
        display_name="Alice",
    )
    assert pairing is not None
    return channel_record, pairing


def _service(
    store: MessagingStore,
    *,
    dispatches: list[tuple[str, str, VerifiedInboundEvent]] | None = None,
    sessions: list[str] | None = None,
    approval_gate=None,
    access_checker=None,
    permission_store=None,
    conversation_store=None,
) -> MessagingService:
    del sessions
    counter = {"n": 0}

    async def create_session(event, channel, pairing) -> str:
        counter["n"] += 1
        return f"conv_{counter['n']}"

    async def dispatch(
        session_id: str,
        envelope: str,
        event: VerifiedInboundEvent,
        channel,
        pairing,
    ) -> bool:
        del channel, pairing
        if dispatches is not None:
            dispatches.append((session_id, envelope, event))
        return True

    return MessagingService(
        store,
        session_creator=create_session,
        dispatcher=dispatch,
        approval_gate=approval_gate,
        access_checker=access_checker,
        permission_store=permission_store,
        conversation_store=conversation_store,
    )


# ── Adapter contracts ───────────────────────────────────────────────────────


def test_forged_signatures_are_rejected_for_every_provider() -> None:
    slack = get_adapter(Provider.SLACK)
    headers = {
        "X-Slack-Request-Timestamp": str(int(time.time())),
        "X-Slack-Signature": "v0=deadbeef",
    }
    with pytest.raises(InvalidSignatureError):
        slack.verify_inbound(headers, b"{}", SLACK_SECRET)
    with pytest.raises(AdapterConfigurationError):
        slack.verify_inbound(headers, b"{}", "")
    stale_headers, stale_body = slack_signed_request(
        {"type": "url_verification", "challenge": "x"},
        SLACK_SECRET,
        timestamp=1,
    )
    with pytest.raises(InvalidSignatureError):
        slack.verify_inbound(stale_headers, stale_body, SLACK_SECRET)

    telegram = get_adapter(Provider.TELEGRAM)
    with pytest.raises(InvalidSignatureError):
        telegram.verify_inbound(
            {"X-Telegram-Bot-Api-Secret-Token": "wrong"}, b"{}", TELEGRAM_SECRET
        )

    whatsapp = get_adapter(Provider.WHATSAPP)
    headers, raw = whatsapp_signed_request({"entry": []}, WHATSAPP_SECRET)
    tampered = raw + b" "
    with pytest.raises(InvalidSignatureError):
        whatsapp.verify_inbound(headers, tampered, WHATSAPP_SECRET)
    with pytest.raises(InvalidSignatureError):
        whatsapp.verify_inbound({"X-Hub-Signature-256": "sha256=bad"}, raw, WHATSAPP_SECRET)

    private_key = Ed25519PrivateKey.generate()
    public_hex = (
        private_key.public_key()
        .public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        .hex()
    )
    discord = get_adapter(Provider.DISCORD)
    raw = b'{"type":1}'
    timestamp = "1700000000"
    signature = private_key.sign(timestamp.encode() + raw).hex()
    discord.verify_inbound(
        {"X-Signature-Ed25519": signature, "X-Signature-Timestamp": timestamp},
        raw,
        public_hex,
    )
    with pytest.raises(InvalidSignatureError):
        discord.verify_inbound(
            {"X-Signature-Ed25519": signature, "X-Signature-Timestamp": timestamp},
            raw + b" ",
            public_hex,
        )


def test_slack_adapter_covers_message_edit_reply_attachment_and_receipt() -> None:
    adapter = get_adapter(Provider.SLACK)
    headers, raw = slack_signed_request(
        slack_message_event(event_id="Ev1", text="hello"), SLACK_SECRET
    )
    adapter.verify_inbound(headers, raw, SLACK_SECRET)
    parsed = adapter.parse_inbound(headers, raw)
    assert len(parsed.events) == 1
    message = parsed.events[0]
    assert message.kind is EventKind.MESSAGE
    assert message.provider is Provider.SLACK
    assert message.thread_key == "1700000000.000100"
    assert message.external_user_id == "U0ALICE"
    assert message.channel_type is ChannelType.GROUP

    edit_body = {
        "type": "event_callback",
        "event_id": "Ev2",
        "team_id": "T0TEST",
        "event": {
            "type": "message",
            "subtype": "message_changed",
            "channel": "C0TEST",
            "event_ts": "1700000005.000000",
            "message": {"ts": "1700000000.000100", "user": "U0ALICE", "text": "edited"},
        },
    }
    parsed_edit = adapter.parse_inbound({}, json.dumps(edit_body).encode())
    assert parsed_edit.events[0].kind is EventKind.EDIT
    assert parsed_edit.events[0].text == "edited"

    reply = adapter.parse_inbound(
        {},
        json.dumps(
            slack_message_event(
                event_id="Ev3",
                text="reply",
                ts="1700000006.000000",
                thread_ts="1700000000.000100",
            )
        ).encode(),
    ).events[0]
    assert reply.kind is EventKind.REPLY
    assert reply.reply_to_message_id == "1700000000.000100"
    assert reply.thread_key == "1700000000.000100"

    attachment = adapter.parse_inbound(
        {},
        json.dumps(
            slack_message_event(
                event_id="Ev4",
                text="",
                ts="1700000007.000000",
                files=[{"id": "F1", "name": "note.txt", "mimetype": "text/plain", "size": 12}],
            )
        ).encode(),
    ).events[0]
    assert attachment.kind is EventKind.ATTACHMENT
    assert attachment.attachments[0].filename == "note.txt"
    assert attachment.attachments[0].size_bytes == 12

    receipt = adapter.parse_inbound(
        {},
        json.dumps(
            {
                "type": "event_callback",
                "event_id": "Ev5",
                "team_id": "T0TEST",
                "event": {
                    "type": "delivery_receipt",
                    "message_ts": "1700000000.000100",
                    "status": "read",
                    "event_ts": "1700000008.000000",
                },
            }
        ).encode(),
    ).events[0]
    assert receipt.kind is EventKind.DELIVERY_RECEIPT
    assert receipt.provider_message_id == "1700000000.000100"
    assert receipt.delivery_status == "read"

    challenge = adapter.parse_inbound(
        {}, json.dumps({"type": "url_verification", "challenge": "abc"}).encode()
    )
    assert challenge.response_body == {"challenge": "abc"}


def test_telegram_adapter_covers_message_edit_reply_attachment_and_receipt() -> None:
    adapter = get_adapter(Provider.TELEGRAM)
    headers, raw = telegram_signed_request(
        {
            "update_id": 10,
            "message": {
                "message_id": 1,
                "date": 1700000000,
                "chat": {"id": -1001, "type": "supergroup"},
                "from": {"id": 42, "is_bot": False, "username": "alice"},
                "text": "hello",
            },
        },
        TELEGRAM_SECRET,
    )
    adapter.verify_inbound(headers, raw, TELEGRAM_SECRET)
    event = adapter.parse_inbound(headers, raw).events[0]
    assert event.kind is EventKind.MESSAGE
    assert event.channel_type is ChannelType.GROUP
    assert event.thread_key == "1"

    edit = adapter.parse_inbound(
        {},
        json.dumps(
            {
                "update_id": 11,
                "edited_message": {
                    "message_id": 1,
                    "edit_date": 1700000005,
                    "chat": {"id": -1001, "type": "supergroup"},
                    "from": {"id": 42},
                    "text": "edited",
                },
            }
        ).encode(),
    ).events[0]
    assert edit.kind is EventKind.EDIT

    reply = adapter.parse_inbound(
        {},
        json.dumps(
            {
                "update_id": 12,
                "message": {
                    "message_id": 2,
                    "date": 1700000006,
                    "chat": {"id": -1001, "type": "supergroup"},
                    "from": {"id": 42},
                    "reply_to_message": {"message_id": 1},
                    "text": "reply",
                },
            }
        ).encode(),
    ).events[0]
    assert reply.kind is EventKind.REPLY
    assert reply.reply_to_message_id == "1"

    attachment = adapter.parse_inbound(
        {},
        json.dumps(
            {
                "update_id": 13,
                "message": {
                    "message_id": 3,
                    "date": 1700000007,
                    "chat": {"id": -1001, "type": "supergroup"},
                    "from": {"id": 42},
                    "document": {
                        "file_id": "doc1",
                        "file_name": "report.pdf",
                        "mime_type": "application/pdf",
                        "file_size": 1024,
                    },
                },
            }
        ).encode(),
    ).events[0]
    assert attachment.kind is EventKind.ATTACHMENT
    assert attachment.attachments[0].filename == "report.pdf"

    receipt = adapter.parse_inbound(
        {},
        json.dumps(
            {
                "update_id": 14,
                "delivery_receipt": {
                    "message_id": "msg-1",
                    "chat_id": 42,
                    "status": "delivered",
                    "date": 1700000008,
                },
            }
        ).encode(),
    ).events[0]
    assert receipt.kind is EventKind.DELIVERY_RECEIPT
    assert receipt.delivery_status == "delivered"


def test_discord_and_whatsapp_adapters_parse_and_document_limits() -> None:
    private_key = Ed25519PrivateKey.generate()
    public_hex = (
        private_key.public_key()
        .public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        .hex()
    )
    discord = get_adapter(Provider.DISCORD)
    raw = json.dumps({"type": 1}).encode()
    timestamp = "1700000000"
    signature = private_key.sign(timestamp.encode() + raw).hex()
    headers = {"X-Signature-Ed25519": signature, "X-Signature-Timestamp": timestamp}
    discord.verify_inbound(headers, raw, public_hex)
    assert discord.parse_inbound(headers, raw).response_body == {"type": 1}
    assert "No native" not in " ".join(discord.capabilities.limitations)
    assert any("Gateway" in note for note in discord.capabilities.limitations)

    message_raw = json.dumps(
        {
            "t": "MESSAGE_CREATE",
            "d": {
                "id": "d1",
                "channel_id": "c1",
                "guild_id": "g1",
                "author": {"id": "u1", "username": "alice", "bot": False},
                "content": "hello",
                "timestamp": "2024-01-01T00:00:00Z",
            },
        }
    ).encode()
    event = discord.parse_inbound({}, message_raw).events[0]
    assert event.kind is EventKind.MESSAGE
    assert event.provider is Provider.DISCORD

    whatsapp = get_adapter(Provider.WHATSAPP)
    body = {
        "entry": [
            {
                "id": "waba",
                "changes": [
                    {
                        "value": {
                            "metadata": {"phone_number_id": "phone1"},
                            "contacts": [{"wa_id": "15550001", "profile": {"name": "Alice"}}],
                            "messages": [
                                {
                                    "id": "wamid.1",
                                    "from": "15550001",
                                    "timestamp": "1700000000",
                                    "type": "text",
                                    "text": {"body": "hello"},
                                }
                            ],
                            "statuses": [
                                {
                                    "id": "wamid.1",
                                    "status": "delivered",
                                    "timestamp": "1700000001",
                                    "recipient_id": "15550001",
                                }
                            ],
                        }
                    }
                ],
            }
        ]
    }
    headers, raw = whatsapp_signed_request(body, WHATSAPP_SECRET)
    whatsapp.verify_inbound(headers, raw, WHATSAPP_SECRET)
    events = whatsapp.parse_inbound(headers, raw).events
    assert {event.kind for event in events} == {
        EventKind.MESSAGE,
        EventKind.DELIVERY_RECEIPT,
    }
    assert whatsapp.capabilities.native_delivery_receipts is True
    assert whatsapp.capabilities.native_edits is False
    assert any("16 MB" in note for note in whatsapp.capabilities.limitations)


def test_outbound_preview_is_provider_specific_and_sanitized() -> None:
    settings = ChannelSettings()
    text = sanitize_remote_content(
        "visible <private>secret</private><tool_result>hidden</tool_result>", settings
    )
    assert text == "visible"
    for provider, expected_method in (
        (Provider.SLACK, "chat.postMessage"),
        (Provider.TELEGRAM, "sendMessage"),
        (Provider.DISCORD, "POST /channels/{channel_id}/messages"),
        (Provider.WHATSAPP, "POST /{phone_number_id}/messages"),
    ):
        adapter = get_adapter(provider)
        message = OutboundMessage(
            operation=Operation.SEND,
            external_workspace_id="ws",
            external_channel_id="ch",
            thread_key=None,
            text=text,
            delivery_key="preview",
        )
        preview = adapter.format_outbound(
            message, max_chars=2000, content_visibility="public_only"
        )
        assert preview["provider"] == provider.value
        assert preview["method"] == expected_method
        assert "secret" not in json.dumps(preview)


# ── Service/store acceptance journeys ───────────────────────────────────────


@pytest.mark.asyncio
async def test_duplicate_webhooks_and_forged_signatures_are_idempotent(
    db_uri: str,
) -> None:
    store = MessagingStore(db_uri)
    channel, pairing = _setup_channel_and_pairing(store)
    dispatches: list[tuple[str, str, VerifiedInboundEvent]] = []
    service = _service(store, dispatches=dispatches)
    body = slack_message_event(event_id="EvDup", text="hello", channel=channel.external_channel_id)
    headers, raw = slack_signed_request(body, SLACK_SECRET)
    first = await service.handle_webhook(Provider.SLACK, headers, raw, SLACK_SECRET, now=1000)
    second = await service.handle_webhook(Provider.SLACK, headers, raw, SLACK_SECRET, now=1001)
    assert first.events[0]["outcome"] == "dispatched"
    assert second.events[0]["outcome"] == "duplicate"
    assert len(dispatches) == 1
    assert dispatches[0][0] == "conv_1"
    thread = store.get_thread_mapping(
        provider=Provider.SLACK,
        external_workspace_id="T0TEST",
        external_channel_id="C0TEST",
        thread_key="1700000000.000100",
        pairing_id=pairing.id,
    )
    assert thread is not None and thread.session_id == "conv_1"

    forged_headers, forged_raw = slack_signed_request(body, "wrong-secret")
    with pytest.raises(InvalidSignatureError):
        await service.handle_webhook(
            Provider.SLACK, forged_headers, forged_raw, SLACK_SECRET, now=1002
        )
    assert len(dispatches) == 1


@pytest.mark.asyncio
async def test_out_of_order_replies_do_not_overwrite_thread_progress(db_uri: str) -> None:
    store = MessagingStore(db_uri)
    channel, pairing = _setup_channel_and_pairing(store)
    dispatches: list[tuple[str, str, VerifiedInboundEvent]] = []
    service = _service(store, dispatches=dispatches)
    newer = slack_message_event(
        event_id="EvNewer",
        text="newer",
        ts="1700000002.000000",
        thread_ts="1700000000.000000",
    )
    older = slack_message_event(
        event_id="EvOlder",
        text="older",
        ts="1700000001.000000",
        thread_ts="1700000000.000000",
    )
    headers, raw = slack_signed_request(newer, SLACK_SECRET)
    result = await service.handle_webhook(Provider.SLACK, headers, raw, SLACK_SECRET, now=1000)
    assert result.events[0]["outcome"] == "dispatched"
    headers, raw = slack_signed_request(older, SLACK_SECRET)
    result = await service.handle_webhook(Provider.SLACK, headers, raw, SLACK_SECRET, now=1001)
    assert result.events[0]["outcome"] == "out_of_order"
    assert len(dispatches) == 1
    thread = store.get_thread_mapping(
        provider=Provider.SLACK,
        external_workspace_id="T0TEST",
        external_channel_id=channel.external_channel_id,
        thread_key="1700000000.000000",
        pairing_id=pairing.id,
    )
    assert thread is not None
    assert thread.last_order_ms == 1700000002000
    assert thread.last_order_event_id == "EvNewer"


@pytest.mark.asyncio
async def test_revoked_pairing_and_channel_deny_access(db_uri: str) -> None:
    store = MessagingStore(db_uri)
    channel, pairing = _setup_channel_and_pairing(store)
    dispatches: list[tuple[str, str, VerifiedInboundEvent]] = []
    service = _service(store, dispatches=dispatches)
    store.revoke_pairing(ALICE, PRIMARY_BOT_ID, pairing.id)
    headers, raw = slack_signed_request(
        slack_message_event(event_id="EvRevoked", text="blocked"), SLACK_SECRET
    )
    with pytest.raises(WebhookRejected) as exc_info:
        await service.handle_webhook(Provider.SLACK, headers, raw, SLACK_SECRET, now=1000)
    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "access_revoked"
    assert dispatches == []

    # Re-pairing and then revoking the whole channel also denies.
    code, _ = store.create_pairing_code(
        ALICE,
        bot_id=PRIMARY_BOT_ID,
        provider=Provider.SLACK,
        external_workspace_id="T0TEST",
        external_channel_id=channel.external_channel_id,
    )
    assert store.consume_pairing_code(
        code=code,
        provider=Provider.SLACK,
        external_workspace_id="T0TEST",
        external_channel_id=channel.external_channel_id,
        external_user_id="U0ALICE",
        channel_bot_id=PRIMARY_BOT_ID,
    )
    store.set_channel_status(ALICE, PRIMARY_BOT_ID, channel.id, "revoked", revoke_pairings=True)
    headers, raw = slack_signed_request(
        slack_message_event(event_id="EvChannelRevoked", text="blocked"), SLACK_SECRET
    )
    with pytest.raises(WebhookRejected) as exc_info:
        await service.handle_webhook(Provider.SLACK, headers, raw, SLACK_SECRET, now=1001)
    assert exc_info.value.code == "access_revoked"


@pytest.mark.asyncio
async def test_attachment_limits_reject_before_dispatch(db_uri: str) -> None:
    store = MessagingStore(db_uri)
    settings = ChannelSettings(
        allow_attachments=True,
        max_attachments=1,
        max_attachment_bytes=100,
        allowed_attachment_types=["text/plain"],
    )
    channel, _ = _setup_channel_and_pairing(store, settings=settings)
    dispatches: list[tuple[str, str, VerifiedInboundEvent]] = []
    service = _service(store, dispatches=dispatches)

    async def send(event_id: str, files: list[dict[str, Any]]):
        body = slack_message_event(
            event_id=event_id,
            text="see file",
            ts=f"17000000{len(event_id):02d}.000000",
            files=files,
            channel=channel.external_channel_id,
        )
        headers, raw = slack_signed_request(body, SLACK_SECRET)
        return await service.handle_webhook(Provider.SLACK, headers, raw, SLACK_SECRET, now=2000)

    with pytest.raises(WebhookRejected) as exc_info:
        await send(
            "EvTooBig",
            [{"id": "F1", "name": "big.txt", "mimetype": "text/plain", "size": 101}],
        )
    assert exc_info.value.status_code == 413
    assert exc_info.value.code == "attachment_too_large"
    with pytest.raises(WebhookRejected) as exc_info:
        await send(
            "EvTooMany",
            [
                {"id": "F1", "name": "a.txt", "mimetype": "text/plain", "size": 10},
                {"id": "F2", "name": "b.txt", "mimetype": "text/plain", "size": 10},
            ],
        )
    assert exc_info.value.code == "attachment_limit_exceeded"
    with pytest.raises(WebhookRejected) as exc_info:
        await send(
            "EvType",
            [{"id": "F1", "name": "a.png", "mimetype": "image/png", "size": 10}],
        )
    assert exc_info.value.status_code == 415
    assert exc_info.value.code == "attachment_type_not_allowed"
    assert dispatches == []
    result = await send(
        "EvAllowed",
        [{"id": "F1", "name": "a.txt", "mimetype": "text/plain", "size": 10}],
    )
    assert result.events[0]["outcome"] == "dispatched"
    assert len(dispatches) == 1


@pytest.mark.asyncio
async def test_two_users_sharing_a_group_get_separate_sessions_and_no_private_memory(
    db_uri: str,
) -> None:
    store = MessagingStore(db_uri)
    bot_store = BotStore(db_uri)
    bot_store.ensure_jarvis(ALICE)
    bot_store.put_memory(
        ALICE,
        PRIMARY_BOT_ID,
        "private/top-secret",
        "TOP-SECRET-MEMORY-DO-NOT-LEAK",
        description="private",
    )
    bot_store.put_core_memory(ALICE, PRIMARY_BOT_ID, ["CORE-SECRET-MEMORY"])
    bot_store.put_shared_profile(ALICE, ["PROFILE-SECRET-MEMORY"])
    settings = ChannelSettings(session_scope="channel")
    _channel, alice_pairing = _setup_channel_and_pairing(
        store,
        workspace="T0GROUP",
        channel="G0GROUP",
        channel_type="mpim",
        user="U0ALICE",
        settings=settings,
    )
    code, _ = store.create_pairing_code(
        ALICE,
        bot_id=PRIMARY_BOT_ID,
        provider=Provider.SLACK,
        external_workspace_id="T0GROUP",
        external_channel_id="G0GROUP",
    )
    bob_pairing = store.consume_pairing_code(
        code=code,
        provider=Provider.SLACK,
        external_workspace_id="T0GROUP",
        external_channel_id="G0GROUP",
        external_user_id="U0BOB",
        channel_bot_id=PRIMARY_BOT_ID,
        display_name="Bob",
    )
    assert bob_pairing is not None
    dispatches: list[tuple[str, str, VerifiedInboundEvent]] = []
    service = _service(store, dispatches=dispatches)

    alice_body = slack_message_event(
        event_id="EvAlice",
        text="my private bank balance is 1 <private>hidden</private>",
        workspace="T0GROUP",
        channel="G0GROUP",
        channel_type="mpim",
        user="U0ALICE",
        ts="1700000010.000000",
    )
    bob_body = slack_message_event(
        event_id="EvBob",
        text="hello thread",
        workspace="T0GROUP",
        channel="G0GROUP",
        channel_type="mpim",
        user="U0BOB",
        ts="1700000011.000000",
        thread_ts="1700000010.000000",
    )
    for body, now in ((alice_body, 3000), (bob_body, 3001)):
        headers, raw = slack_signed_request(body, SLACK_SECRET)
        result = await service.handle_webhook(Provider.SLACK, headers, raw, SLACK_SECRET, now=now)
        assert result.events[0]["outcome"] == "dispatched"
    assert len(dispatches) == 2
    alice_session, alice_envelope, _ = dispatches[0]
    bob_session, bob_envelope, _ = dispatches[1]
    assert alice_session != bob_session
    combined = alice_envelope + "\n" + bob_envelope
    for secret in (
        "TOP-SECRET-MEMORY-DO-NOT-LEAK",
        "CORE-SECRET-MEMORY",
        "PROFILE-SECRET-MEMORY",
        "hidden",
    ):
        assert secret not in combined
    assert 'channel_type="group"' in combined
    assert 'session_scope="channel"' in combined
    # Two pairings and two separate thread mappings in the same group channel.
    assert alice_pairing.id != bob_pairing.id
    assert thread_mapping_key(
        Provider.SLACK.value, "T0GROUP", "G0GROUP", "1700000010.000000", alice_pairing.id
    ) != thread_mapping_key(
        Provider.SLACK.value, "T0GROUP", "G0GROUP", "1700000010.000000", bob_pairing.id
    )
    with pytest.raises(ValueError):
        validate_channel_settings({"session_scope": "home"}, ChannelType.GROUP)


@pytest.mark.asyncio
async def test_remote_tool_actions_are_denied_when_approval_is_unavailable(
    db_uri: str,
) -> None:
    store = MessagingStore(db_uri)
    _channel, _ = _setup_channel_and_pairing(
        store,
        provider=Provider.TELEGRAM,
        workspace="1001",
        channel="1001",
        channel_type="dm",
        user="42",
    )
    dispatches: list[tuple[str, str, VerifiedInboundEvent]] = []
    service = _service(store, dispatches=dispatches)
    body = {
        "update_id": 501,
        "callback_query": {
            "id": "cb1",
            "from": {"id": 42, "username": "alice"},
            "message": {
                "message_id": 10,
                "chat": {"id": 1001, "type": "private"},
            },
            "data": "approve_edit",
        },
    }
    headers, raw = telegram_signed_request(body, TELEGRAM_SECRET)
    with pytest.raises(WebhookRejected) as exc_info:
        await service.handle_webhook(Provider.TELEGRAM, headers, raw, TELEGRAM_SECRET, now=4000)
    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "approval_unavailable"
    assert dispatches == []

    allowed_service = _service(
        store,
        dispatches=dispatches,
        approval_gate=lambda event, settings: True,
    )
    body["update_id"] = 502
    body["callback_query"]["id"] = "cb2"
    headers, raw = telegram_signed_request(body, TELEGRAM_SECRET)
    result = await allowed_service.handle_webhook(
        Provider.TELEGRAM, headers, raw, TELEGRAM_SECRET, now=4001
    )
    assert result.events[0]["outcome"] == "dispatched"

    denied_service = _service(
        store,
        dispatches=dispatches,
        approval_gate=lambda event, settings: False,
    )
    body["update_id"] = 503
    body["callback_query"]["id"] = "cb3"
    headers, raw = telegram_signed_request(body, TELEGRAM_SECRET)
    with pytest.raises(WebhookRejected) as exc_info:
        await denied_service.handle_webhook(
            Provider.TELEGRAM, headers, raw, TELEGRAM_SECRET, now=4002
        )
    assert exc_info.value.code == "approval_denied"


@pytest.mark.asyncio
async def test_permission_check_denies_unowned_session(db_uri: str) -> None:
    store = MessagingStore(db_uri)
    _, pairing = _setup_channel_and_pairing(store)
    dispatches: list[tuple[str, str, VerifiedInboundEvent]] = []
    service = _service(
        store,
        dispatches=dispatches,
        permission_store=SqlAlchemyPermissionStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
    )
    store.create_thread_mapping(
        owner_user_id=ALICE,
        bot_id=PRIMARY_BOT_ID,
        pairing_id=pairing.id,
        provider=Provider.SLACK,
        external_workspace_id="T0TEST",
        external_channel_id="C0TEST",
        thread_key="1700000000.000100",
        channel_type="private_channel",
        session_scope="channel",
        session_id="a" * 32,
    )
    headers, raw = slack_signed_request(
        slack_message_event(event_id="EvNoGrant", text="hello"), SLACK_SECRET
    )
    with pytest.raises(WebhookRejected) as exc_info:
        await service.handle_webhook(Provider.SLACK, headers, raw, SLACK_SECRET, now=5000)
    assert exc_info.value.code == "session_access_denied"
    assert dispatches == []


@pytest.mark.asyncio
async def test_delivery_ledger_retries_rate_limits_echo_and_receipts(db_uri: str) -> None:
    store = MessagingStore(db_uri)
    settings = ChannelSettings(rate_limit_per_hour=2)
    channel, pairing = _setup_channel_and_pairing(store, settings=settings)
    message = OutboundMessage(
        operation=Operation.SEND,
        external_workspace_id=channel.external_workspace_id,
        external_channel_id=channel.external_channel_id,
        thread_key="thread-1",
        text="hello",
        delivery_key="delivery-1",
    )
    delivery, created = store.enqueue_delivery(
        ALICE, channel_id=channel.id, message=message, now=1000
    )
    assert created is True
    duplicate, created_again = store.enqueue_delivery(
        ALICE, channel_id=channel.id, message=message, now=1001
    )
    assert created_again is False
    assert duplicate.id == delivery.id
    with pytest.raises(DeliveryConflictError):
        store.enqueue_delivery(
            ALICE,
            channel_id=channel.id,
            message=OutboundMessage(
                operation=Operation.SEND,
                external_workspace_id=channel.external_workspace_id,
                external_channel_id=channel.external_channel_id,
                thread_key="thread-1",
                text="different",
                delivery_key="delivery-1",
            ),
            now=1002,
        )

    transport = RecordingTransport(
        [
            DeliveryResult(
                ok=False,
                retryable=True,
                retry_after_seconds=30,
                error_code="rate_limited",
                http_status=429,
            ),
            DeliveryResult(ok=True, provider_message_id="provider-1", http_status=200),
        ]
    )
    first = attempt_delivery(store, delivery.id, transport=transport, now=1000)
    assert first is not None
    assert first.status == "retry_wait"
    assert first.attempts == 1
    assert first.next_attempt_at == 1030
    assert first.last_http_status == 429
    early = attempt_delivery(store, delivery.id, transport=transport, now=1010)
    assert early is not None and early.status == "retry_wait"
    assert len(transport.attempts) == 1
    second = attempt_delivery(store, delivery.id, transport=transport, now=1030)
    assert second is not None
    assert second.status == "delivered"
    assert second.provider_message_id == "provider-1"
    assert second.attempts == 2
    assert len(transport.attempts) == 2

    # The second delivery consumes the second hourly slot; the third is rate limited.
    second_message = OutboundMessage(
        operation=Operation.SEND,
        external_workspace_id=channel.external_workspace_id,
        external_channel_id=channel.external_channel_id,
        thread_key="thread-1",
        text="second",
        delivery_key="delivery-2",
    )
    store.enqueue_delivery(ALICE, channel_id=channel.id, message=second_message, now=1050)
    with pytest.raises(DeliveryRateLimitError) as exc_info:
        store.enqueue_delivery(
            ALICE,
            channel_id=channel.id,
            message=OutboundMessage(
                operation=Operation.SEND,
                external_workspace_id=channel.external_workspace_id,
                external_channel_id=channel.external_channel_id,
                thread_key="thread-1",
                text="third",
                delivery_key="delivery-3",
            ),
            now=1060,
        )
    assert exc_info.value.retry_after_seconds > 0

    dispatches: list[tuple[str, str, VerifiedInboundEvent]] = []
    service = _service(store, dispatches=dispatches)
    # Echo loop: a bot-authored event and a provider message ID from the ledger are ignored.
    echo_body = slack_message_event(
        event_id="EvEcho",
        text="hello",
        ts="1700000020.000000",
        bot_id="B0BOT",
    )
    headers, raw = slack_signed_request(echo_body, SLACK_SECRET)
    result = await service.handle_webhook(Provider.SLACK, headers, raw, SLACK_SECRET, now=2000)
    assert result.events[0]["outcome"] == "echo_ignored"
    ledger_echo_body = slack_message_event(
        event_id="EvLedgerEcho",
        text="hello",
        ts="1700000021.000000",
    )
    ledger_echo_body["event"]["ts"] = "provider-1"
    ledger_echo_body["event"]["event_ts"] = "1700000021.000000"
    headers, raw = slack_signed_request(ledger_echo_body, SLACK_SECRET)
    result = await service.handle_webhook(Provider.SLACK, headers, raw, SLACK_SECRET, now=2001)
    assert result.events[0]["outcome"] == "echo_ignored"
    assert dispatches == []

    receipt_body = {
        "type": "event_callback",
        "event_id": "EvReceipt",
        "team_id": "T0TEST",
        "event": {
            "type": "delivery_receipt",
            "message_ts": "provider-1",
            "channel": channel.external_channel_id,
            "status": "read",
            "event_ts": "1700000022.000000",
        },
    }
    headers, raw = slack_signed_request(receipt_body, SLACK_SECRET)
    result = await service.handle_webhook(Provider.SLACK, headers, raw, SLACK_SECRET, now=2002)
    assert result.events[0]["outcome"] == "receipt_recorded"
    stored = store.get_delivery(delivery.id)
    assert stored is not None
    assert stored.receipt_status == "read"
    assert stored.receipt_updated_at == 2002

    # State survives a new store instance (durable ledger).
    reopened = MessagingStore(db_uri)
    assert reopened.get_delivery(delivery.id).status == "delivered"
    assert reopened.get_channel(ALICE, PRIMARY_BOT_ID, channel.id).status == "active"
    assert reopened.find_pairing(Provider.SLACK, "T0TEST", "U0ALICE").id == pairing.id


# ── Bot-level API routes ────────────────────────────────────────────────────


def _messaging_app(db_uri: str, tmp_path: Path, features: str = "universal_messaging") -> FastAPI:
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        comment_store=SqlAlchemyCommentStore(db_uri),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        project_store=SqlAlchemyProjectStore(db_uri),
        host_store=HostStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": features}),
    )


@pytest_asyncio.fixture
async def messaging_env(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    mock_llm: ControllableMockClient,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[dict[str, Any]]:
    clear_bot_store_cache(db_uri)
    monkeypatch.setenv("OMNIGENT_MESSAGING_SLACK_SIGNING_SECRET", SLACK_SECRET)
    monkeypatch.setenv("OMNIGENT_MESSAGING_TELEGRAM_WEBHOOK_SECRET", TELEGRAM_SECRET)
    app = _messaging_app(db_uri, tmp_path)
    async with _app_client(app, mock_llm, tmp_path) as client:
        yield {
            "app": app,
            "client": client,
            "db_uri": db_uri,
            "store": MessagingStore(db_uri),
        }
    clear_bot_store_cache(db_uri)


@pytest.mark.asyncio
async def test_bot_channel_routes_settings_preview_pairing_and_revocation(
    messaging_env: dict[str, Any],
) -> None:
    app: FastAPI = messaging_env["app"]
    client: httpx.AsyncClient = messaging_env["client"]
    store: MessagingStore = messaging_env["store"]
    # Create a real session and make the messaging session bridge return it.
    client.headers.update(SLACK_OWNER_HEADERS)
    session = await create_test_session(client, title="remote channel")
    session_id = session["id"]
    app.state.permission_store.grant(ALICE, session_id, LEVEL_OWNER)
    app.state.messaging_session_resolver = lambda request, user_id, bot, event: session_id
    dispatched_messages: list[tuple[str, str]] = []

    def record_dispatch(request, user_id, session_id, envelope, event):
        del request, user_id, event
        dispatched_messages.append((session_id, envelope))
        return True

    app.state.messaging_dispatcher = record_dispatch

    created = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/channels",
        json={
            "provider": "slack",
            "external_workspace_id": "T0API",
            "external_channel_id": "C0API",
            "channel_type": "private_channel",
        },
    )
    assert created.status_code == 201, created.text
    channel = created.json()
    channel_id = channel["id"]
    assert channel["settings"]["content_visibility"] == "public_only"
    # Another user cannot see or manage Alice's bot channel.
    denied = await client.get(
        f"/v1/bots/{PRIMARY_BOT_ID}/channels/{channel_id}",
        headers=SLACK_BOB_HEADERS,
    )
    assert denied.status_code == 404

    patched = await client.patch(
        f"/v1/bots/{PRIMARY_BOT_ID}/channels/{channel_id}",
        json={"content_visibility": "summary", "rate_limit_per_hour": 10},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["settings"]["content_visibility"] == "summary"
    invalid_home = await client.patch(
        f"/v1/bots/{PRIMARY_BOT_ID}/channels/{channel_id}",
        json={"session_scope": "home"},
    )
    assert invalid_home.status_code == 400

    preview = await client.get(
        f"/v1/bots/{PRIMARY_BOT_ID}/channels/{channel_id}/preview",
        params={"text": "hello <private>secret</private>"},
    )
    assert preview.status_code == 200, preview.text
    preview_body = preview.json()
    assert preview_body["sent"] is False
    assert preview_body["capabilities"]["provider"] == "slack"
    assert preview_body["capabilities"]["limitations"]
    assert "secret" not in json.dumps(preview_body["preview"])
    assert preview_body["preview"]["method"] == "chat.postMessage"

    unpaired_body = slack_message_event(
        event_id="EvUnpairedApi",
        text="hello before pairing",
        workspace="T0API",
        channel="C0API",
        team="T0API",
        user="U0OTHER",
        ts="1700000029.000000",
    )
    headers, raw = slack_signed_request(unpaired_body, SLACK_SECRET)
    unpaired = await client.post("/v1/messaging/webhooks/slack", content=raw, headers=headers)
    assert unpaired.status_code == 200, unpaired.text
    assert unpaired.json()["events"][0]["outcome"] == "unpaired_sender"
    assert dispatched_messages == []

    code_resp = await client.post(f"/v1/bots/{PRIMARY_BOT_ID}/channels/{channel_id}/pairing-code")
    assert code_resp.status_code == 201, code_resp.text
    code = code_resp.json()["code"]

    pair_body = slack_message_event(
        event_id="EvPairApi",
        text=f"pair {code}",
        workspace="T0API",
        channel="C0API",
        team="T0API",
        user="U0API",
        ts="1700000030.000000",
    )
    headers, raw = slack_signed_request(pair_body, SLACK_SECRET)
    paired = await client.post(
        "/v1/messaging/webhooks/slack",
        content=raw,
        headers=headers,
    )
    assert paired.status_code == 200, paired.text
    assert paired.json()["events"][0]["outcome"] == "paired"
    pairings = await client.get(f"/v1/bots/{PRIMARY_BOT_ID}/pairings")
    assert pairings.status_code == 200
    assert len(pairings.json()["data"]) == 1
    pairing_id = pairings.json()["data"][0]["id"]

    message_body = slack_message_event(
        event_id="EvDispatchApi",
        text="hello from slack",
        workspace="T0API",
        channel="C0API",
        team="T0API",
        user="U0API",
        ts="1700000031.000000",
    )
    headers, raw = slack_signed_request(message_body, SLACK_SECRET)
    delivered = await client.post(
        "/v1/messaging/webhooks/slack",
        content=raw,
        headers=headers,
    )
    assert delivered.status_code == 200, delivered.text
    assert delivered.json()["events"][0]["outcome"] == "dispatched"
    assert delivered.json()["events"][0]["detail"]["session_id"] == session_id
    assert dispatched_messages and dispatched_messages[0][0] == session_id
    assert "hello from slack" in dispatched_messages[0][1]

    # Enqueue and preview-attempt a delivery without making any real outbound call.
    transport = RecordingTransport()
    app.state.messaging_transport = transport
    delivery_resp = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/channels/{channel_id}/deliveries",
        json={
            "text": "outbound <private>hidden</private>",
            "delivery_key": "api-delivery-1",
            "attempt_now": True,
        },
    )
    assert delivery_resp.status_code == 201, delivery_resp.text
    payload = delivery_resp.json()
    assert payload["created"] is True
    assert payload["delivery"]["status"] == "delivered"
    assert payload["delivery"]["provider_message_id"] == "provider-msg-1"
    assert "hidden" not in json.dumps(transport.attempts[0].preview)
    listed = await client.get(f"/v1/bots/{PRIMARY_BOT_ID}/channels/{channel_id}/deliveries")
    assert listed.status_code == 200
    assert len(listed.json()["data"]) == 1

    # Disconnect then revoke stops webhook access.
    disconnected = await client.delete(f"/v1/bots/{PRIMARY_BOT_ID}/channels/{channel_id}")
    assert disconnected.status_code == 200
    assert disconnected.json()["status"] == "disconnected"
    body = slack_message_event(
        event_id="EvAfterDisconnect",
        text="ignored",
        workspace="T0API",
        channel="C0API",
        team="T0API",
        user="U0API",
        ts="1700000032.000000",
    )
    headers, raw = slack_signed_request(body, SLACK_SECRET)
    ignored = await client.post("/v1/messaging/webhooks/slack", content=raw, headers=headers)
    assert ignored.status_code == 200
    assert ignored.json()["events"][0]["outcome"] == "channel_disconnected"

    await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/channels",
        json={
            "provider": "slack",
            "external_workspace_id": "T0API",
            "external_channel_id": "C0API",
            "channel_type": "private_channel",
        },
    )
    revoked = await client.post(f"/v1/bots/{PRIMARY_BOT_ID}/channels/{channel_id}/revoke")
    assert revoked.status_code == 200
    assert revoked.json()["status"] == "revoked"
    pairings_after = await client.get(f"/v1/bots/{PRIMARY_BOT_ID}/pairings")
    assert pairings_after.json()["data"][0]["status"] == "revoked"
    body["event_id"] = "EvAfterRevoke"
    body["event"]["ts"] = "1700000033.000000"
    body["event"]["event_ts"] = "1700000033.000000"
    headers, raw = slack_signed_request(body, SLACK_SECRET)
    denied_after_revoke = await client.post(
        "/v1/messaging/webhooks/slack", content=raw, headers=headers
    )
    assert denied_after_revoke.status_code == 403
    assert denied_after_revoke.json()["error"]["code"] == "access_revoked"
    revoke_pairing = await client.delete(f"/v1/bots/{PRIMARY_BOT_ID}/pairings/{pairing_id}")
    assert revoke_pairing.status_code == 200
    assert revoke_pairing.json()["status"] == "revoked"
    assert store.get_channel(ALICE, PRIMARY_BOT_ID, channel_id).status == "revoked"


@pytest.mark.asyncio
async def test_messaging_routes_are_gated_off_without_load(
    runtime_init: None, db_uri: str, tmp_path: Path, mock_llm: ControllableMockClient
) -> None:
    app = _messaging_app(db_uri, tmp_path, features="")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            f"/v1/bots/{PRIMARY_BOT_ID}/channels", headers=SLACK_OWNER_HEADERS
        )
        assert response.status_code == 404
        webhook = await client.post(
            "/v1/messaging/webhooks/slack",
            content=b"{}",
            headers={"X-Slack-Request-Timestamp": "1", "X-Slack-Signature": "v0=bad"},
        )
        assert webhook.status_code == 404
    del mock_llm
