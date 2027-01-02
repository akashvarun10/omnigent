"""Acceptance tests for verified handoffs and Home Chat promotion."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.entities import MessageData, NewConversationItem
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.bot_store import PRIMARY_BOT_ID, clear_bot_store_cache
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store import (
    HANDOFF_SOURCE_LABEL_KEY,
    HANDOFF_STATUS_LABEL_KEY,
    HANDOFF_TRANSFER_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.conftest import ControllableMockClient, _app_client
from tests.server.helpers import create_test_agent

pytestmark = pytest.mark.asyncio

_OWNER = "alice@example.com"
_OWNER_HEADERS = {"X-Forwarded-Email": _OWNER}
_UNIQUE_FACT = "The deployment codename is ORCHID-742."


@pytest_asyncio.fixture()
async def verified_env(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    mock_llm: ControllableMockClient,
) -> AsyncIterator[dict[str, Any]]:
    clear_bot_store_cache(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    conv_store = SqlAlchemyConversationStore(db_uri)
    agent_store = SqlAlchemyAgentStore(db_uri)
    app = create_app(
        agent_store=agent_store,
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conv_store,
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        comment_store=SqlAlchemyCommentStore(db_uri),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        project_store=SqlAlchemyProjectStore(db_uri),
        host_store=HostStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
    )
    async with _app_client(app, mock_llm, tmp_path) as client:
        yield {
            "app": app,
            "client": client,
            "conv_store": conv_store,
            "bot_store": app.state.bot_store,
            "db_uri": db_uri,
        }
    clear_bot_store_cache(db_uri)


def _append_message(
    conv_store: SqlAlchemyConversationStore,
    session_id: str,
    role: str,
    text: str,
    *,
    stable_id: str | None = None,
    agent: str | None = None,
) -> Any:
    response_id = f"resp_{uuid.uuid4().hex}"
    data = MessageData(
        role=role,
        agent=agent,
        content=[{"type": "input_text" if role == "user" else "output_text", "text": text}],
    )
    stored = conv_store.append(
        session_id,
        [
            NewConversationItem(
                type="message",
                response_id=response_id,
                data=data,
                stable_id=stable_id,
            )
        ],
    )
    return stored[0]


class FakeReceiver:
    """Persist received transfer inputs and optionally produce assistant summaries."""

    def __init__(self, summary_for: Any = None) -> None:
        self.summary_for = summary_for
        self.dispatches: list[dict[str, Any]] = []
        self.conv_store: SqlAlchemyConversationStore | None = None

    async def dispatch(self, ctx: Any, session_id: str, event_body: Any) -> dict[str, Any]:
        text = event_body.data["content"][0]["text"]
        stable_id = event_body.data.get("stable_id") or getattr(ctx, "input_id", None)
        record = {
            "session_id": session_id,
            "text": text,
            "stable_id": stable_id,
            "tools": event_body.tools,
        }
        self.dispatches.append(record)
        assert self.conv_store is not None
        user_item = _append_message(self.conv_store, session_id, "user", text, stable_id=stable_id)
        summary = None if self.summary_for is None else self.summary_for(record)
        if summary is not None:
            _append_message(self.conv_store, session_id, "assistant", summary, agent="receiver")
        return {"queued": True, "item_id": user_item.id}


async def _setup_bot(
    env: dict[str, Any],
    *,
    source_harness: str,
    target_harness: str,
    fact: str = _UNIQUE_FACT,
) -> dict[str, Any]:
    client: httpx.AsyncClient = env["client"]
    conv_store: SqlAlchemyConversationStore = env["conv_store"]
    source_agent = await create_test_agent(
        client,
        name=f"source-{source_harness}",
        user=_OWNER,
        executor={"type": "omnigent", "config": {"harness": source_harness}},
    )
    target_agent = await create_test_agent(
        client,
        name=f"target-{target_harness}",
        user=_OWNER,
        executor={"type": "omnigent", "config": {"harness": target_harness}},
    )
    await client.get("/v1/bots", headers=_OWNER_HEADERS)
    ensure = await client.post(
        f"/v1/bots/{PRIMARY_BOT_ID}/ensure-session",
        headers=_OWNER_HEADERS,
        json={"agent_id": source_agent["id"], "host_type": "external"},
    )
    assert ensure.status_code == 201, ensure.text
    home_id = ensure.json()["session_id"]
    _append_message(conv_store, home_id, "user", fact)
    _append_message(
        conv_store,
        home_id,
        "assistant",
        "Tracked the deployment codename and next steps.",
        agent=source_harness,
    )
    return {
        "source_agent": source_agent,
        "target_agent": target_agent,
        "home_id": home_id,
    }


def _complete_summary(record: dict[str, Any], fact: str = _UNIQUE_FACT) -> str:
    return (
        f"Goal: {fact} Constraints: none. "
        "Artifacts: none. Next step: continue the deployment work."
    )


@pytest.mark.parametrize(
    ("source_harness", "target_harness"),
    [("pi-native", "claude-native"), ("claude-native", "pi-native")],
)
async def test_verified_switch_pi_claude_round_trip_promotes_only_after_match(
    verified_env: dict[str, Any], source_harness: str, target_harness: str
) -> None:
    env = verified_env
    app: FastAPI = env["app"]
    client: httpx.AsyncClient = env["client"]
    conv_store: SqlAlchemyConversationStore = env["conv_store"]
    setup = await _setup_bot(env, source_harness=source_harness, target_harness=target_harness)
    home_id = setup["home_id"]
    receiver = FakeReceiver(lambda record: _complete_summary(record))
    receiver.conv_store = conv_store
    original_dispatch = app.state.session_event_dispatch
    app.state.session_event_dispatch = receiver.dispatch
    try:
        response = await client.post(
            f"/v1/bots/{PRIMARY_BOT_ID}/switch-runtime",
            headers=_OWNER_HEADERS,
            json={
                "agent_id": setup["target_agent"]["id"],
                "context_mode": "status",
                "host_type": "external",
                "model_override": "provider/verified-model",
                "reasoning_effort": "high",
                "idempotency_key": f"switch-{source_harness}-{target_harness}",
            },
        )
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["switched_in_place"] is False
        assert body["transfer_status"] == "delivered"
        assert body["transfer"]["delivery_status"] == "accepted"
        assert body["transfer"]["source_revision"]
        assert _UNIQUE_FACT in body["transfer"]["transfer_prompt"]
        assert "## Structured transfer" in body["transfer"]["transfer_prompt"]
        assert "## Receiver verification (tool-free)" in body["transfer"]["transfer_prompt"]
        target_id = body["session_id"]
        assert target_id != home_id
        # Old Home Chat remains active until verification promotes the target.
        bot_before = (
            await client.get(f"/v1/bots/{PRIMARY_BOT_ID}", headers=_OWNER_HEADERS)
        ).json()["bot"]
        assert bot_before["home_session_id"] == home_id
        target_conv = conv_store.get_conversation(target_id)
        assert target_conv is not None
        assert target_conv.labels[HANDOFF_SOURCE_LABEL_KEY] == home_id
        assert target_conv.labels[HANDOFF_TRANSFER_LABEL_KEY] == body["transfer_id"]
        assert target_conv.labels[HANDOFF_STATUS_LABEL_KEY] == "pending"
        assert len(receiver.dispatches) == 1
        assert receiver.dispatches[0]["session_id"] == target_id
        assert receiver.dispatches[0]["tools"] == []
        assert _UNIQUE_FACT in receiver.dispatches[0]["text"]

        # Duplicate start with the same idempotency key reuses the pending target.
        replay = await client.post(
            f"/v1/bots/{PRIMARY_BOT_ID}/switch-runtime",
            headers=_OWNER_HEADERS,
            json={
                "agent_id": setup["target_agent"]["id"],
                "context_mode": "status",
                "host_type": "external",
                "model_override": "provider/verified-model",
                "reasoning_effort": "high",
                "idempotency_key": f"switch-{source_harness}-{target_harness}",
            },
        )
        assert replay.status_code == 201, replay.text
        assert replay.json()["transfer_id"] == body["transfer_id"]
        assert replay.json()["session_id"] == target_id
        assert len(receiver.dispatches) == 1

        verified = await client.post(
            f"/v1/bots/{PRIMARY_BOT_ID}/handoffs/{body['transfer_id']}/verify",
            headers=_OWNER_HEADERS,
        )
        assert verified.status_code == 200, verified.text
        vbody = verified.json()
        assert vbody["transfer_status"] == "promoted"
        assert vbody["verified"] is True
        assert vbody["missing_facts"] == []
        assert vbody["transfer"]["verification_status"] == "matched"

        bot_after = (
            await client.get(f"/v1/bots/{PRIMARY_BOT_ID}", headers=_OWNER_HEADERS)
        ).json()["bot"]
        assert bot_after["home_session_id"] == target_id
        assert bot_after["default_agent_id"] == setup["target_agent"]["id"]
        assert bot_after["default_model"] == "provider/verified-model"
        assert bot_after["default_reasoning_effort"] == "high"
        assert home_id in bot_after["thread_session_ids"]
        promoted_target = conv_store.get_conversation(target_id)
        assert promoted_target is not None
        assert promoted_target.model_override == "provider/verified-model"
        assert promoted_target.reasoning_effort == "high"
        assert promoted_target.labels[HANDOFF_STATUS_LABEL_KEY] == "promoted"

        # Duplicate receipt/verify is idempotent: no second promotion or exchange.
        before_exchanges = (
            await client.get(
                f"/v1/bots/{PRIMARY_BOT_ID}/exchanges?scope=all",
                headers=_OWNER_HEADERS,
            )
        ).json()["exchanges"]
        again = await client.post(
            f"/v1/bots/{PRIMARY_BOT_ID}/handoffs/{body['transfer_id']}/verify",
            headers=_OWNER_HEADERS,
        )
        assert again.status_code == 200, again.text
        assert again.json()["transfer_status"] == "promoted"
        after_exchanges = (
            await client.get(
                f"/v1/bots/{PRIMARY_BOT_ID}/exchanges?scope=all",
                headers=_OWNER_HEADERS,
            )
        ).json()["exchanges"]
        assert len(after_exchanges) == len(before_exchanges)
        bot_replay = (
            await client.get(f"/v1/bots/{PRIMARY_BOT_ID}", headers=_OWNER_HEADERS)
        ).json()["bot"]
        assert bot_replay["home_session_id"] == target_id
        assert bot_replay["thread_session_ids"].count(home_id) == 1

        # Retrying a promoted transfer is a no-op too.
        retried = await client.post(
            f"/v1/bots/{PRIMARY_BOT_ID}/handoffs/{body['transfer_id']}/retry",
            headers=_OWNER_HEADERS,
            json={"idempotency_key": "retry-after-promote"},
        )
        assert retried.status_code == 200, retried.text
        assert retried.json()["transfer_status"] == "promoted"
        assert len(receiver.dispatches) == 1
    finally:
        app.state.session_event_dispatch = original_dispatch


async def test_transcript_only_receiver_mismatch_keeps_old_home_and_requires_confirm(
    verified_env: dict[str, Any],
) -> None:
    env = verified_env
    app: FastAPI = env["app"]
    client: httpx.AsyncClient = env["client"]
    conv_store: SqlAlchemyConversationStore = env["conv_store"]
    setup = await _setup_bot(env, source_harness="pi-native", target_harness="claude-native")
    home_id = setup["home_id"]

    # Receiver got only a vague transcript echo and missed the unique prior fact.
    receiver = FakeReceiver(
        lambda _record: "I received the transcript and will continue the work."
    )
    receiver.conv_store = conv_store
    original_dispatch = app.state.session_event_dispatch
    app.state.session_event_dispatch = receiver.dispatch
    try:
        started = await client.post(
            f"/v1/bots/{PRIMARY_BOT_ID}/switch-runtime",
            headers=_OWNER_HEADERS,
            json={"agent_id": setup["target_agent"]["id"], "host_type": "external"},
        )
        assert started.status_code == 201, started.text
        transfer_id = started.json()["transfer_id"]
        target_id = started.json()["session_id"]

        mismatch = await client.post(
            f"/v1/bots/{PRIMARY_BOT_ID}/handoffs/{transfer_id}/verify",
            headers=_OWNER_HEADERS,
        )
        assert mismatch.status_code == 200, mismatch.text
        mbody = mismatch.json()
        assert mbody["transfer_status"] == "mismatch"
        assert mbody["verified"] is False
        assert mbody["missing_facts"]
        assert mbody["transfer"]["verification_status"] == "mismatch"
        bot_still_old = (
            await client.get(f"/v1/bots/{PRIMARY_BOT_ID}", headers=_OWNER_HEADERS)
        ).json()["bot"]
        assert bot_still_old["home_session_id"] == home_id
        assert bot_still_old["home_session_id"] != target_id

        # Incomplete context needs explicit confirmation.
        unconfirmed = await client.post(
            f"/v1/bots/{PRIMARY_BOT_ID}/handoffs/{transfer_id}/confirm",
            headers=_OWNER_HEADERS,
            json={"confirm_incomplete": False},
        )
        assert unconfirmed.status_code == 400
        bot_after_refusal = (
            await client.get(f"/v1/bots/{PRIMARY_BOT_ID}", headers=_OWNER_HEADERS)
        ).json()["bot"]
        assert bot_after_refusal["home_session_id"] == home_id

        confirmed = await client.post(
            f"/v1/bots/{PRIMARY_BOT_ID}/handoffs/{transfer_id}/confirm",
            headers=_OWNER_HEADERS,
            json={"confirm_incomplete": True, "idempotency_key": "confirm-once"},
        )
        assert confirmed.status_code == 200, confirmed.text
        cbody = confirmed.json()
        assert cbody["transfer_status"] == "promoted"
        assert cbody["transfer"]["confirmed_incomplete"] is True
        assert cbody["transfer"]["missing_facts"]
        bot_promoted = (
            await client.get(f"/v1/bots/{PRIMARY_BOT_ID}", headers=_OWNER_HEADERS)
        ).json()["bot"]
        assert bot_promoted["home_session_id"] == target_id
    finally:
        app.state.session_event_dispatch = original_dispatch


async def test_timeout_and_retry_keep_old_home_active(
    verified_env: dict[str, Any],
) -> None:
    env = verified_env
    app: FastAPI = env["app"]
    client: httpx.AsyncClient = env["client"]
    conv_store: SqlAlchemyConversationStore = env["conv_store"]
    setup = await _setup_bot(env, source_harness="pi-native", target_harness="claude-native")
    home_id = setup["home_id"]

    responses = iter(
        [
            None,
            "Goal: " + _UNIQUE_FACT + " Constraints: none. Artifacts: none. Next step: continue.",
        ]
    )
    receiver = FakeReceiver(lambda _record: next(responses))
    receiver.conv_store = conv_store
    original_dispatch = app.state.session_event_dispatch
    app.state.session_event_dispatch = receiver.dispatch
    app.state.handoff_verification_timeout_s = 0
    try:
        started = await client.post(
            f"/v1/bots/{PRIMARY_BOT_ID}/switch-runtime",
            headers=_OWNER_HEADERS,
            json={"agent_id": setup["target_agent"]["id"], "host_type": "external"},
        )
        assert started.status_code == 201, started.text
        transfer_id = started.json()["transfer_id"]
        target_id = started.json()["session_id"]

        timed_out = await client.post(
            f"/v1/bots/{PRIMARY_BOT_ID}/handoffs/{transfer_id}/verify",
            headers=_OWNER_HEADERS,
        )
        assert timed_out.status_code == 200, timed_out.text
        tbody = timed_out.json()
        assert tbody["transfer_status"] == "timeout"
        assert tbody["transfer"]["verification_status"] == "timeout"
        assert tbody["missing_facts"]
        assert tbody["verified"] is False
        bot_still_old = (
            await client.get(f"/v1/bots/{PRIMARY_BOT_ID}", headers=_OWNER_HEADERS)
        ).json()["bot"]
        assert bot_still_old["home_session_id"] == home_id

        # Idempotent retry with the same key does not dispatch twice.
        retried = await client.post(
            f"/v1/bots/{PRIMARY_BOT_ID}/handoffs/{transfer_id}/retry",
            headers=_OWNER_HEADERS,
            json={"idempotency_key": "retry-1"},
        )
        assert retried.status_code == 200, retried.text
        assert retried.json()["transfer_status"] == "delivered"
        assert len(receiver.dispatches) == 2
        replay = await client.post(
            f"/v1/bots/{PRIMARY_BOT_ID}/handoffs/{transfer_id}/retry",
            headers=_OWNER_HEADERS,
            json={"idempotency_key": "retry-1"},
        )
        assert replay.status_code == 200, replay.text
        assert len(receiver.dispatches) == 2

        verified = await client.post(
            f"/v1/bots/{PRIMARY_BOT_ID}/handoffs/{transfer_id}/verify",
            headers=_OWNER_HEADERS,
        )
        assert verified.status_code == 200, verified.text
        assert verified.json()["transfer_status"] == "promoted"
        bot_promoted = (
            await client.get(f"/v1/bots/{PRIMARY_BOT_ID}", headers=_OWNER_HEADERS)
        ).json()["bot"]
        assert bot_promoted["home_session_id"] == target_id
    finally:
        app.state.session_event_dispatch = original_dispatch
        app.state.handoff_verification_timeout_s = 120.0


async def test_source_message_race_blocks_promotion_and_return_control(
    verified_env: dict[str, Any],
) -> None:
    env = verified_env
    app: FastAPI = env["app"]
    client: httpx.AsyncClient = env["client"]
    conv_store: SqlAlchemyConversationStore = env["conv_store"]
    setup = await _setup_bot(env, source_harness="claude-native", target_harness="pi-native")
    home_id = setup["home_id"]
    receiver = FakeReceiver(lambda record: _complete_summary(record))
    receiver.conv_store = conv_store
    original_dispatch = app.state.session_event_dispatch
    app.state.session_event_dispatch = receiver.dispatch
    try:
        started = await client.post(
            f"/v1/bots/{PRIMARY_BOT_ID}/switch-runtime",
            headers=_OWNER_HEADERS,
            json={"agent_id": setup["target_agent"]["id"], "host_type": "external"},
        )
        assert started.status_code == 201, started.text
        transfer_id = started.json()["transfer_id"]
        target_id = started.json()["session_id"]

        # A new source message races the verification.
        _append_message(
            conv_store, home_id, "user", "New requirement: also update the rollback plan."
        )
        stale = await client.post(
            f"/v1/bots/{PRIMARY_BOT_ID}/handoffs/{transfer_id}/verify",
            headers=_OWNER_HEADERS,
        )
        assert stale.status_code == 200, stale.text
        sbody = stale.json()
        assert sbody["transfer_status"] == "stale_source"
        assert sbody["verified"] is False
        bot_old = (await client.get(f"/v1/bots/{PRIMARY_BOT_ID}", headers=_OWNER_HEADERS)).json()[
            "bot"
        ]
        assert bot_old["home_session_id"] == home_id
        assert bot_old["home_session_id"] != target_id

        returned = await client.post(
            f"/v1/bots/{PRIMARY_BOT_ID}/handoffs/{transfer_id}/return-to-source",
            headers=_OWNER_HEADERS,
            json={"idempotency_key": "return-1"},
        )
        assert returned.status_code == 200, returned.text
        rbody = returned.json()
        assert rbody["transfer_status"] == "returned"
        assert rbody["home_session_id"] == home_id
        retargeted = conv_store.get_conversation(target_id)
        assert retargeted is not None
        assert retargeted.labels[HANDOFF_STATUS_LABEL_KEY] == "returned"
        # Return-to-source is idempotent.
        returned_again = await client.post(
            f"/v1/bots/{PRIMARY_BOT_ID}/handoffs/{transfer_id}/return-to-source",
            headers=_OWNER_HEADERS,
            json={"idempotency_key": "return-1"},
        )
        assert returned_again.status_code == 200, returned_again.text
        assert returned_again.json()["transfer_status"] == "returned"
    finally:
        app.state.session_event_dispatch = original_dispatch


async def test_runner_boundary_failure_keeps_old_home_active(
    verified_env: dict[str, Any],
) -> None:
    env = verified_env
    app: FastAPI = env["app"]
    client: httpx.AsyncClient = env["client"]
    setup = await _setup_bot(env, source_harness="pi-native", target_harness="claude-native")
    home_id = setup["home_id"]
    original_dispatch = app.state.session_event_dispatch

    async def unavailable(_ctx: Any, _session_id: str, _event_body: Any) -> dict[str, Any]:
        raise OmnigentError("No runner attached", code=ErrorCode.RUNNER_UNAVAILABLE)

    app.state.session_event_dispatch = unavailable
    try:
        response = await client.post(
            f"/v1/bots/{PRIMARY_BOT_ID}/switch-runtime",
            headers=_OWNER_HEADERS,
            json={"agent_id": setup["target_agent"]["id"], "host_type": "external"},
        )
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["transfer_status"] == "failed"
        assert body["transfer"]["delivery_status"] == "unavailable"
        assert body["delivered"] is False
        bot = (await client.get(f"/v1/bots/{PRIMARY_BOT_ID}", headers=_OWNER_HEADERS)).json()[
            "bot"
        ]
        assert bot["home_session_id"] == home_id
        assert bot["home_session_id"] != body["session_id"]
    finally:
        app.state.session_event_dispatch = original_dispatch


async def test_manual_session_to_bot_handoff_waits_for_verification_then_promotes(
    verified_env: dict[str, Any],
) -> None:
    env = verified_env
    app: FastAPI = env["app"]
    client: httpx.AsyncClient = env["client"]
    conv_store: SqlAlchemyConversationStore = env["conv_store"]
    await client.get("/v1/bots", headers=_OWNER_HEADERS)
    target_agent = await create_test_agent(
        client,
        name="manual-target",
        user=_OWNER,
        executor={"type": "omnigent", "config": {"harness": "claude-native"}},
    )
    bot_resp = await client.post(
        "/v1/bots",
        headers=_OWNER_HEADERS,
        json={
            "slug": "handoff-bot",
            "name": "Handoff Bot",
            "default_agent_id": target_agent["id"],
        },
    )
    assert bot_resp.status_code == 201, bot_resp.text
    bot_id = bot_resp.json()["id"]
    source_agent = await create_test_agent(
        client,
        name="manual-source",
        user=_OWNER,
        executor={"type": "omnigent", "config": {"harness": "pi-native"}},
    )
    source = await client.post(
        "/v1/sessions",
        headers=_OWNER_HEADERS,
        json={"agent_id": source_agent["id"], "title": "Manual handoff source"},
    )
    assert source.status_code == 201, source.text
    source_id = source.json()["id"]
    _append_message(conv_store, source_id, "user", _UNIQUE_FACT)

    receiver = FakeReceiver(
        lambda record: _complete_summary(record) + " Task: Continue the rollout."
    )
    receiver.conv_store = conv_store
    original_dispatch = app.state.session_event_dispatch
    app.state.session_event_dispatch = receiver.dispatch
    try:
        started = await client.post(
            f"/v1/bots/{bot_id}/handoff-session",
            headers=_OWNER_HEADERS,
            json={
                "direction": "session_to_bot",
                "source_session_id": source_id,
                "task": "Continue the rollout",
                "context_mode": "status",
                "send_immediately": True,
                "idempotency_key": "manual-handoff-1",
            },
        )
        assert started.status_code == 201, started.text
        sbody = started.json()
        assert sbody["status"] == "delivered"
        assert sbody["transfer_status"] == "delivered"
        target_id = sbody["session_id"]
        assert target_id != source_id
        assert _UNIQUE_FACT in sbody["transfer"]["transfer_prompt"]
        assert "Continue the rollout" in sbody["transfer"]["transfer_prompt"]
        assert receiver.dispatches[0]["tools"] == []
        assert receiver.dispatches[0]["session_id"] == target_id
        # Target is not Home Chat yet.
        bot_pending = (await client.get(f"/v1/bots/{bot_id}", headers=_OWNER_HEADERS)).json()[
            "bot"
        ]
        assert bot_pending["home_session_id"] != target_id
        pending_target = conv_store.get_conversation(target_id)
        assert pending_target is not None
        assert pending_target.labels[HANDOFF_TRANSFER_LABEL_KEY] == sbody["transfer_id"]

        # Replaying the same start key does not redispatch.
        replay = await client.post(
            f"/v1/bots/{bot_id}/handoff-session",
            headers=_OWNER_HEADERS,
            json={
                "direction": "session_to_bot",
                "source_session_id": source_id,
                "task": "Continue the rollout",
                "context_mode": "status",
                "send_immediately": True,
                "idempotency_key": "manual-handoff-1",
            },
        )
        assert replay.status_code == 201, replay.text
        assert replay.json()["transfer_id"] == sbody["transfer_id"]
        assert len(receiver.dispatches) == 1

        verified = await client.post(
            f"/v1/bots/{bot_id}/handoffs/{sbody['transfer_id']}/verify",
            headers=_OWNER_HEADERS,
        )
        assert verified.status_code == 200, verified.text
        assert verified.json()["transfer_status"] == "promoted"
        bot_after = (await client.get(f"/v1/bots/{bot_id}", headers=_OWNER_HEADERS)).json()["bot"]
        assert bot_after["home_session_id"] == target_id
        # The transferred task runs only after promotion, with tools available.
        assert len(receiver.dispatches) == 2
        assert "Continue the rollout" in receiver.dispatches[1]["text"]
        assert receiver.dispatches[1]["tools"] is None
    finally:
        app.state.session_event_dispatch = original_dispatch
