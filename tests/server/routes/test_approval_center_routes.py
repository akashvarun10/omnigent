"""Tests for the Approval Center queue, decision binding and audit trail."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.runtime import pending_elicitations
from omnigent.server.app import create_app
from omnigent.server.approval_center import canonical_payload_digest
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, LEVEL_READ, UnifiedAuthProvider
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.approval_decision_store import SqlAlchemyApprovalDecisionStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.debug_log_helpers import capture_debug_rows

_AGENT_ID = "a" * 32
_BUNDLE = f"{_AGENT_ID}/{'b' * 64}"
_TOKEN = "approval-center-runner-token"


class _AgentCacheStub:
    def load(self, *_args: Any, **_kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(spec=SimpleNamespace())


@pytest.fixture()
def stores(db_uri: str) -> SimpleNamespace:
    agents = SqlAlchemyAgentStore(db_uri)
    agents.create(_AGENT_ID, "approval-bot", _BUNDLE)
    return SimpleNamespace(
        db_uri=db_uri,
        agents=agents,
        conversations=SqlAlchemyConversationStore(db_uri),
        permissions=SqlAlchemyPermissionStore(db_uri),
        decisions=SqlAlchemyApprovalDecisionStore(db_uri),
    )


def _app(stores: SimpleNamespace, tmp_path: Path, *, auth: bool = False) -> FastAPI:
    extra: dict[str, Any] = {}
    if auth:
        extra["auth_provider"] = UnifiedAuthProvider(source="header", local_single_user=False)
        extra["permission_store"] = stores.permissions
    return create_app(
        agent_store=stores.agents,
        file_store=SqlAlchemyFileStore(stores.db_uri),
        conversation_store=stores.conversations,
        artifact_store=LocalArtifactStore(str(tmp_path / "artifacts")),
        agent_cache=_AgentCacheStub(),  # type: ignore[arg-type]
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": ""}),
        **extra,
    )


@pytest_asyncio.fixture()
async def client(stores: SimpleNamespace, tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=_app(stores, tmp_path))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as api:
        yield api


@pytest_asyncio.fixture()
async def auth_client(stores: SimpleNamespace, tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=_app(stores, tmp_path, auth=True))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as api:
        yield api


def _session(
    stores: SimpleNamespace,
    *,
    title: str = "Approval session",
    runner_id: str | None = None,
) -> str:
    return stores.conversations.create_conversation(
        agent_id=_AGENT_ID, title=title, runner_id=runner_id
    ).id


def _park(
    session_id: str,
    elicitation_id: str | None = None,
    *,
    extra_params: dict[str, Any] | None = None,
) -> str:
    eid = elicitation_id or f"elicit_{uuid.uuid4().hex}"
    params: dict[str, Any] = {
        "message": "Approval required",
        "mode": "form",
        "requestedSchema": {},
        "phase": "tool_call",
        "policy_name": "approval_policy",
        "content_preview": 'Bash({"command": "echo hello"})',
        "cwd": "/work/project",
        "expires_at": int(time.time()) + 600,
    }
    if extra_params:
        params.update(extra_params)
    event = {
        "type": "response.elicitation_request",
        "elicitation_id": eid,
        "params": params,
    }
    pending_elicitations.record_publish(session_id, event)
    return eid


def _digest(session_id: str, elicitation_id: str, params: dict[str, Any]) -> str:
    return canonical_payload_digest(
        session_id,
        elicitation_id,
        {"elicitation_id": elicitation_id, "params": params},
    )


def _event_params(session_id: str, elicitation_id: str) -> dict[str, Any]:
    found = pending_elicitations.lookup(elicitation_id, conversation_id=session_id)
    assert found is not None
    return found[1]["params"]


async def _queue(
    client: httpx.AsyncClient, headers: dict[str, str] | None = None
) -> dict[str, Any]:
    response = await client.get("/v1/approvals", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def _decide(
    client: httpx.AsyncClient,
    session_id: str,
    elicitation_id: str,
    digest: str,
    decision: str = "approve",
    *,
    comment: str | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    body: dict[str, Any] = {"decision": decision, "expected_digest": digest}
    if comment is not None:
        body["comment"] = comment
    return await client.post(
        f"/v1/approvals/{session_id}/{elicitation_id}/decision",
        json=body,
        headers=headers,
    )


async def test_queue_normalizes_action_and_redacts_secrets(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    session_id = _session(stores, title="Release thread")
    secret = "sk-approvalcenter1234567890"
    command = f'curl -H "Authorization: Bearer {secret}" https://example.com'
    eid = _park(
        session_id,
        extra_params={
            "content_preview": 'Bash({"command": "' + command.replace('"', '\\"') + '"})',
            "command": None,
            "turn_id": "turn_7",
            "item_id": "item_9",
        },
    )
    # A command with a bearer secret stays displayable but redacted; the digest
    # still fingerprints the exact unredacted payload.
    event = pending_elicitations.lookup(eid, conversation_id=session_id)
    assert event is not None
    expected_digest = canonical_payload_digest(session_id, eid, event[1])

    queue = await _queue(client)
    assert queue["pending_count"] == 1
    [action] = queue["data"]
    assert action["id"] == eid
    assert action["session_id"] == session_id
    assert action["status"] == "pending"
    assert action["connection"] == "connected"
    assert action["payload_digest"] == expected_digest
    assert action["risk"] == "medium"
    assert action["required_approver"] == "editor"
    assert action["target"]["kind"] == "command"
    assert "curl" in action["target"]["command"]
    assert secret not in action["target"]["command"]
    assert action["target"]["redacted"] is True
    assert action["target"]["cwd"] == "/work/project"
    assert action["thread"]["title"] == "Release thread"
    assert action["thread"]["link"] == f"/c/{session_id}"
    assert action["requester"]["link"] == f"/c/{session_id}#item_9"
    assert action["requester"]["turn_id"] == "turn_7"
    assert action["bot"]["agent_id"] == _AGENT_ID
    assert action["bot"]["name"] == "approval-bot"
    assert "host" in action
    assert action["expires_at"] > action["created_at"]


@pytest.mark.parametrize(
    ("proposed_action", "expected_kind", "expected_risk", "expected_approver"),
    [
        (
            {
                "kind": "payment",
                "amount": 42.5,
                "currency": "USD",
                "recipient": "vendor@example.com",
            },
            "payment",
            "critical",
            "owner",
        ),
        (
            {"kind": "deletion", "paths": ["/tmp/a", "/tmp/b"]},
            "deletion",
            "critical",
            "owner",
        ),
        (
            {
                "kind": "deployment",
                "environment": "production",
                "service": "billing",
                "diff": "+ deploy billing\n- old billing",
            },
            "deployment",
            "critical",
            "owner",
        ),
        (
            {"kind": "message", "recipient": "#ops", "body": "Deploying now"},
            "message",
            "medium",
            "editor",
        ),
    ],
)
async def test_queue_shows_structured_action_kinds(
    client: httpx.AsyncClient,
    stores: SimpleNamespace,
    proposed_action: dict[str, Any],
    expected_kind: str,
    expected_risk: str,
    expected_approver: str,
) -> None:
    session_id = _session(stores)
    eid = _park(session_id, extra_params={"proposed_action": proposed_action})

    [action] = (await _queue(client))["data"]
    assert action["id"] == eid
    assert action["target"]["kind"] == expected_kind
    assert action["target"]["summary"]
    assert action["risk"] == expected_risk
    assert action["required_approver"] == expected_approver


async def test_changed_amount_or_recipient_requires_a_new_decision(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    session_id = _session(stores)
    original = {
        "kind": "payment",
        "amount": 10,
        "currency": "USD",
        "recipient": "alice@example.com",
    }
    eid = _park(session_id, extra_params={"proposed_action": original})
    first_digest = _digest(session_id, eid, _event_params(session_id, eid))

    approved = await _decide(client, session_id, eid, first_digest)
    assert approved.status_code == 200, approved.text
    assert approved.json()["decision"]["decision"] == "approve"

    changed = {
        "kind": "payment",
        "amount": 100,
        "currency": "USD",
        "recipient": "mallory@example.com",
    }
    _park(session_id, eid, extra_params={"proposed_action": changed})
    second_digest = _digest(session_id, eid, _event_params(session_id, eid))
    assert second_digest != first_digest

    [queued] = (await _queue(client))["data"]
    assert queued["target"]["amount"] == 100
    assert queued["target"]["recipient"] == "mallory@example.com"
    assert queued["payload_digest"] == second_digest

    stale = await _decide(client, session_id, eid, first_digest)
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["details"]["reason"] == "payload_changed"
    assert pending_elicitations.lookup(eid, conversation_id=session_id) is not None

    fresh = await _decide(client, session_id, eid, second_digest)
    assert fresh.status_code == 200, fresh.text
    assert fresh.json()["decision"]["payload_digest"] == second_digest
    assert pending_elicitations.lookup(eid, conversation_id=session_id) is None

    replay = await _decide(client, session_id, eid, second_digest)
    assert replay.status_code == 409, replay.text
    assert replay.json()["error"]["details"]["reason"] == "already_decided"
    # The first decision still names the old payload; the changed payment has
    # its own bound decision and was never approved by the earlier one.
    assert stores.decisions.get_for_payload(session_id, eid, first_digest) is not None
    fresh_record = stores.decisions.get_for_payload(session_id, eid, second_digest)
    assert fresh_record is not None
    assert fresh_record.target["amount"] == 100
    assert fresh_record.target["recipient"] == "mallory@example.com"


async def test_stale_digest_rejected_when_payload_mutates_before_decision(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    session_id = _session(stores)
    eid = _park(
        session_id,
        extra_params={
            "proposed_action": {
                "kind": "payment",
                "amount": 5,
                "currency": "USD",
                "recipient": "vendor-a@example.com",
            }
        },
    )
    old_digest = _digest(session_id, eid, _event_params(session_id, eid))
    _park(
        session_id,
        eid,
        extra_params={
            "proposed_action": {
                "kind": "payment",
                "amount": 500,
                "currency": "USD",
                "recipient": "vendor-b@example.com",
            }
        },
    )
    current_digest = _digest(session_id, eid, _event_params(session_id, eid))

    stale = await _decide(client, session_id, eid, old_digest)
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["details"]["reason"] == "payload_changed"
    assert pending_elicitations.lookup(eid, conversation_id=session_id) is not None
    current = await _decide(client, session_id, eid, current_digest)
    assert current.status_code == 200, current.text


@pytest.mark.parametrize("pair", [("approve", "approve"), ("approve", "deny")])
async def test_concurrent_decisions_claim_once_and_execute_once(
    client: httpx.AsyncClient,
    stores: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    pair: tuple[str, str],
) -> None:
    import omnigent.server.routes._sessions.orchestration as orchestration_module

    session_id = _session(stores)
    eid = _park(session_id)
    digest = _digest(session_id, eid, _event_params(session_id, eid))
    original = orchestration_module._resolve_elicitation
    calls = 0

    async def counting_resolve(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return await original(*args, **kwargs)

    monkeypatch.setattr(orchestration_module, "_resolve_elicitation", counting_resolve)

    first, second = await asyncio.gather(
        _decide(client, session_id, eid, digest, pair[0]),
        _decide(client, session_id, eid, digest, pair[1]),
    )
    statuses = sorted([first.status_code, second.status_code])
    assert statuses == [200, 409], (first.text, second.text)
    assert calls == 1
    assert pending_elicitations.lookup(eid, conversation_id=session_id) is None
    record = stores.decisions.get_for_payload(session_id, eid, digest)
    assert record is not None
    winner = first if first.status_code == 200 else second
    assert record.decision == winner.json()["decision"]["decision"]
    assert record.execution_status == "succeeded"


async def test_unauthorized_users_cannot_see_or_decide_sensitive_actions(
    auth_client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    session_id = _session(stores)
    stores.permissions.grant("alice@example.com", session_id, LEVEL_OWNER)
    stores.permissions.grant("reader@example.com", session_id, LEVEL_READ)
    stores.permissions.grant("editor@example.com", session_id, LEVEL_EDIT)
    eid = _park(
        session_id,
        extra_params={
            "proposed_action": {
                "kind": "payment",
                "amount": 99,
                "currency": "USD",
                "recipient": "vendor@example.com",
            }
        },
    )
    digest = _digest(session_id, eid, _event_params(session_id, eid))

    alice = {"X-Forwarded-Email": "alice@example.com"}
    editor = {"X-Forwarded-Email": "editor@example.com"}
    reader = {"X-Forwarded-Email": "reader@example.com"}
    stranger = {"X-Forwarded-Email": "stranger@example.com"}

    assert (await auth_client.get("/v1/approvals")).status_code == 401
    assert (await auth_client.get("/v1/approvals", headers=stranger)).json()["data"] == []
    assert (await auth_client.get("/v1/approvals", headers=reader)).json()["data"] == []
    # Editors can see and answer ordinary actions, not owner-only payments.
    assert (await auth_client.get("/v1/approvals", headers=editor)).json()["data"] == []
    assert "data" in (await auth_client.get("/v1/approvals", headers=alice)).json()
    assert len((await auth_client.get("/v1/approvals", headers=alice)).json()["data"]) == 1

    stranger_response = await _decide(auth_client, session_id, eid, digest, headers=stranger)
    assert stranger_response.status_code == 404
    reader_response = await _decide(auth_client, session_id, eid, digest, headers=reader)
    assert reader_response.status_code == 403
    editor_response = await _decide(auth_client, session_id, eid, digest, headers=editor)
    assert editor_response.status_code == 403
    owner = await _decide(auth_client, session_id, eid, digest, headers=alice)
    assert owner.status_code == 200, owner.text
    assert owner.json()["decision"]["actor"] == "alice@example.com"


async def test_expired_action_is_listed_and_refused(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    session_id = _session(stores)
    eid = _park(session_id, extra_params={"expires_at": int(time.time()) - 5})
    digest = _digest(session_id, eid, _event_params(session_id, eid))

    queue = await _queue(client)
    [action] = queue["data"]
    assert action["status"] == "expired"
    assert queue["pending_count"] == 0
    assert queue["expired_count"] == 1

    denied = await _decide(client, session_id, eid, digest)
    assert denied.status_code == 409, denied.text
    assert denied.json()["error"]["details"]["reason"] == "expired"
    assert stores.decisions.get_latest(session_id, eid) is None


async def test_disconnect_after_approval_is_recorded(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    runner_id = f"runner-{uuid.uuid4().hex}"
    session_id = _session(stores, runner_id=runner_id)
    stores.conversations.touch_runner_liveness([runner_id], now=int(time.time()) - 1000)
    eid = _park(session_id)
    digest = _digest(session_id, eid, _event_params(session_id, eid))

    [queued] = (await _queue(client))["data"]
    assert queued["connection"] == "disconnected"
    assert queued["host"]["online"] is False

    with capture_debug_rows("server") as rows:
        response = await _decide(client, session_id, eid, digest)
    assert response.status_code == 200, response.text
    decision = response.json()["decision"]
    assert decision["execution_status"] == "disconnected"
    assert decision["execution_result"]["reason"] == "runner_disconnected"
    assert pending_elicitations.lookup(eid, conversation_id=session_id) is None

    [event] = [row for row in rows if row["event_name"] == "approval_decision"]
    attrs = event["attributes"]
    assert attrs["decision"] == "approve"
    assert attrs["execution_status"] == "disconnected"
    assert attrs["actor"] == "local"
    assert event["session_id"] == session_id
    assert attrs["elicitation_id"] == eid


async def test_request_changes_resumes_with_feedback_and_logs_decision(
    client: httpx.AsyncClient, stores: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import omnigent.server.routes._sessions.orchestration as orchestration_module

    session_id = _session(stores)
    eid = _park(
        session_id,
        extra_params={
            "command": "curl -H 'Authorization: Bearer sk-secret-1234567890' https://example.com"
        },
    )
    digest = _digest(session_id, eid, _event_params(session_id, eid))
    captured: list[dict[str, Any]] = []
    original = orchestration_module._resolve_elicitation

    async def capture_resolve(*args: Any, **kwargs: Any) -> Any:
        captured.append(dict(args[1]))
        return await original(*args, **kwargs)

    monkeypatch.setattr(orchestration_module, "_resolve_elicitation", capture_resolve)

    with capture_debug_rows("server") as rows:
        response = await _decide(
            client,
            session_id,
            eid,
            digest,
            decision="request_changes",
            comment="Use a safer command",
        )
    assert response.status_code == 200, response.text
    decision = response.json()["decision"]
    assert decision["decision"] == "request_changes"
    assert decision["comment"] == "Use a safer command"
    assert decision["execution_status"] == "succeeded"
    assert decision["target"]["redacted"] is True
    assert "sk-secret" not in str(decision)
    assert captured == [
        {
            "elicitation_id": eid,
            "action": "decline",
            "content": {
                "feedback": "Use a safer command",
                "request_changes": True,
            },
        }
    ]
    [event] = [row for row in rows if row["event_name"] == "approval_decision"]
    assert event["attributes"]["decision"] == "request_changes"
    assert event["attributes"]["execution_status"] == "succeeded"
    assert "sk-secret" not in str(event)


async def test_legacy_resolve_uses_the_same_decision_ledger(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    session_id = _session(stores)
    eid = _park(session_id)
    digest = _digest(session_id, eid, _event_params(session_id, eid))

    response = await client.post(
        f"/v1/sessions/{session_id}/elicitations/{eid}/resolve",
        json={"action": "accept"},
    )
    assert response.status_code == 202, response.text
    record = stores.decisions.get_for_payload(session_id, eid, digest)
    assert record is not None
    assert record.decision == "approve"
    assert record.execution_status == "succeeded"
    assert record.actor == "local"


async def test_queue_count_and_revision_sync_across_clients(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    session_id = _session(stores)
    eid = _park(session_id)
    digest = _digest(session_id, eid, _event_params(session_id, eid))

    first = await client.get("/v1/approvals/count")
    second = await client.get("/v1/approvals/count")
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["pending_count"] == 1
    assert first.json()["revision"] == second.json()["revision"]
    before_revision = first.json()["revision"]

    decided = await _decide(client, session_id, eid, digest)
    assert decided.status_code == 200, decided.text
    after = decided.json()
    assert after["pending_count"] == 0
    assert after["revision"] != before_revision

    for _ in range(2):
        response = await client.get("/v1/approvals/count")
        assert response.json()["pending_count"] == 0
        assert response.json()["revision"] == after["revision"]


async def test_legacy_resolve_also_refuses_an_expired_action(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    session_id = _session(stores)
    eid = _park(session_id, extra_params={"expires_at": int(time.time()) - 5})

    response = await client.post(
        f"/v1/sessions/{session_id}/elicitations/{eid}/resolve",
        json={"action": "accept"},
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["details"]["reason"] == "expired"
    assert stores.decisions.get_latest(session_id, eid) is None


async def test_changed_payment_cannot_be_approved_through_legacy_resolve(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    from omnigent.runner.identity import (
        ORCHESTRATION_SOURCE_HEADER,
        RUNNER_TUNNEL_TOKEN_HEADER,
    )

    session_id = _session(stores)
    eid = _park(
        session_id,
        extra_params={
            "proposed_action": {
                "kind": "payment",
                "amount": 10,
                "currency": "USD",
                "recipient": "alice@example.com",
            }
        },
    )
    old_digest = _digest(session_id, eid, _event_params(session_id, eid))
    _park(
        session_id,
        eid,
        extra_params={
            "proposed_action": {
                "kind": "payment",
                "amount": 100,
                "currency": "USD",
                "recipient": "mallory@example.com",
            }
        },
    )
    new_digest = _digest(session_id, eid, _event_params(session_id, eid))
    assert new_digest != old_digest

    # A legacy resolve without the current digest fails closed for sensitive actions.
    no_digest = await client.post(
        f"/v1/sessions/{session_id}/elicitations/{eid}/resolve",
        json={"action": "accept"},
    )
    assert no_digest.status_code == 409, no_digest.text
    assert no_digest.json()["error"]["details"]["reason"] == "digest_required"
    assert pending_elicitations.lookup(eid, conversation_id=session_id) is not None

    # The old digest is stale: the mutated amount/recipient needs a new decision.
    stale = await client.post(
        f"/v1/sessions/{session_id}/elicitations/{eid}/resolve",
        json={"action": "accept", "expected_digest": old_digest},
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["details"]["reason"] == "payload_changed"
    assert pending_elicitations.lookup(eid, conversation_id=session_id) is not None

    # Supplying the current digest allows the legacy client to proceed bound to the new payload.
    current = await client.post(
        f"/v1/sessions/{session_id}/elicitations/{eid}/resolve",
        json={"action": "accept", "expected_digest": new_digest},
    )
    assert current.status_code == 202, current.text
    assert stores.decisions.get_for_payload(session_id, eid, new_digest) is not None

    # An agent/bot caller cannot decide its own payment through either path.
    other_eid = _park(
        session_id,
        extra_params={
            "proposed_action": {
                "kind": "payment",
                "amount": 5,
                "currency": "USD",
                "recipient": "vendor@example.com",
            }
        },
    )
    other_digest = _digest(session_id, other_eid, _event_params(session_id, other_eid))
    agent_headers = {
        ORCHESTRATION_SOURCE_HEADER: session_id,
        RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN,
    }
    bot_decision = await _decide(
        client, session_id, other_eid, other_digest, headers=agent_headers
    )
    assert bot_decision.status_code == 403, bot_decision.text
    bot_legacy = await client.post(
        f"/v1/sessions/{session_id}/elicitations/{other_eid}/resolve",
        json={"action": "accept", "expected_digest": other_digest},
        headers=agent_headers,
    )
    assert bot_legacy.status_code == 403, bot_legacy.text
    assert pending_elicitations.lookup(other_eid, conversation_id=session_id) is not None


async def test_decision_preserves_content_and_meta_for_inline_options(
    client: httpx.AsyncClient, stores: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import omnigent.server.routes._sessions.orchestration as orchestration_module

    session_id = _session(stores)
    eid = _park(session_id)
    digest = _digest(session_id, eid, _event_params(session_id, eid))
    captured: list[dict[str, Any]] = []
    original = orchestration_module._resolve_elicitation

    async def capture_resolve(*args: Any, **kwargs: Any) -> Any:
        captured.append(dict(args[1]))
        return await original(*args, **kwargs)

    monkeypatch.setattr(orchestration_module, "_resolve_elicitation", capture_resolve)
    response = await client.post(
        f"/v1/approvals/{session_id}/{eid}/decision",
        json={
            "decision": "approve",
            "expected_digest": digest,
            "content": {"allow_all_edits": True},
            "_meta": {"persist": "session"},
        },
    )
    assert response.status_code == 200, response.text
    assert captured == [
        {
            "elicitation_id": eid,
            "action": "accept",
            "content": {"allow_all_edits": True},
            "_meta": {"persist": "session"},
        }
    ]


async def test_session_snapshot_stamps_approval_binding_on_pending_events(
    stores: SimpleNamespace,
) -> None:
    from omnigent.server.routes._sessions.helpers import _pending_elicitation_snapshot_for_session

    session_id = _session(stores)
    eid = _park(session_id)
    expected_digest = _digest(session_id, eid, _event_params(session_id, eid))
    conversation = stores.conversations.get_conversation(session_id)
    assert conversation is not None

    pending = _pending_elicitation_snapshot_for_session(stores.conversations, conversation)
    [event] = [entry for entry in pending if entry.get("elicitation_id") == eid]
    assert event["approval"] == {
        "session_id": session_id,
        "payload_digest": expected_digest,
    }


async def test_mutated_payment_cannot_be_approved_through_approval_event(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    session_id = _session(stores)
    eid = _park(
        session_id,
        extra_params={
            "proposed_action": {
                "kind": "payment",
                "amount": 10,
                "currency": "USD",
                "recipient": "alice@example.com",
            }
        },
    )
    old_digest = _digest(session_id, eid, _event_params(session_id, eid))
    _park(
        session_id,
        eid,
        extra_params={
            "proposed_action": {
                "kind": "payment",
                "amount": 100,
                "currency": "USD",
                "recipient": "mallory@example.com",
            }
        },
    )
    new_digest = _digest(session_id, eid, _event_params(session_id, eid))

    no_digest = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "approval", "data": {"elicitation_id": eid, "action": "accept"}},
    )
    assert no_digest.status_code == 409, no_digest.text
    assert no_digest.json()["error"]["details"]["reason"] == "digest_required"

    stale = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "approval",
            "data": {
                "elicitation_id": eid,
                "action": "accept",
                "expected_digest": old_digest,
            },
        },
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["details"]["reason"] == "payload_changed"

    current = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "approval",
            "data": {
                "elicitation_id": eid,
                "action": "accept",
                "expected_digest": new_digest,
            },
        },
    )
    assert current.status_code == 202, current.text
    assert stores.decisions.get_for_payload(session_id, eid, new_digest) is not None
