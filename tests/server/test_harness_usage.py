"""Tests for ``GET /v1/harness-usage``."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent._wrapper_labels import WRAPPER_LABEL_KEY
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.routes.harness_usage import (
    HARNESS_ORDER,
    _build_harness_usage_report,
    classify_harness,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

ROUTE = "/v1/harness-usage"
_AGENT_ID = "0123456789abcdef0123456789abcdef"
_NOW = 1_780_000_000


def _create_conv(
    store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    *,
    ts: int,
    title: str,
    harness_override: str | None = None,
    labels: dict[str, str] | None = None,
    live_status: str | None = None,
    blocked_on: str | None = None,
    archived: bool = False,
    tokens: int = 0,
    cost_usd: float = 0.0,
    session_state: dict[str, object] | None = None,
    kind: str = "default",
) -> str:
    monkeypatch.setattr(
        "omnigent.stores.conversation_store.sqlalchemy_store.now_epoch",
        lambda: ts,
    )
    conv = store.create_conversation(
        title=title,
        agent_id=_AGENT_ID,
        harness_override=harness_override,
        labels=labels,
        kind=kind,
    )
    if tokens > 0 or cost_usd > 0:
        store.set_session_usage(
            conv.id,
            {
                "input_tokens": tokens // 2,
                "output_tokens": tokens - (tokens // 2),
                "total_tokens": tokens,
                "total_cost_usd": cost_usd,
            },
        )
    if live_status is not None:
        store.set_session_live_status(conv.id, live_status)
    if blocked_on is not None:
        store.set_blocked_on(conv.id, blocked_on)
    if session_state is not None:
        store.set_session_state(conv.id, session_state)
    if archived:
        store.update_conversation(conv.id, archived=True)
    return conv.id


@pytest.fixture()
def multi_user_stores(
    db_uri: str,
) -> tuple[SqlAlchemyConversationStore, SqlAlchemyPermissionStore]:
    return SqlAlchemyConversationStore(db_uri), SqlAlchemyPermissionStore(db_uri)


@pytest.fixture()
def multi_user_app(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    multi_user_stores: tuple[SqlAlchemyConversationStore, SqlAlchemyPermissionStore],
) -> FastAPI:
    conv_store, perm_store = multi_user_stores
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conv_store,
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=perm_store,
    )


@pytest_asyncio.fixture()
async def multi_user_client(multi_user_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=multi_user_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def test_empty_harness_usage_endpoint(client: httpx.AsyncClient) -> None:
    response = await client.get(ROUTE)
    assert response.status_code == 200
    body = response.json()
    assert isinstance(body["generated_at"], int)
    harnesses = body["harnesses"]
    assert [entry["harness"] for entry in harnesses] == list(HARNESS_ORDER)
    for entry in harnesses:
        assert entry["active_sessions"] == 0
        assert entry["total_sessions"] == 0
        assert entry["sessions_5h"] == 0
        assert entry["sessions_7d"] == 0
        assert entry["rate_limit_status"] == "ok"
        assert entry["concurrency_limit"] > 0
        assert entry["window_5h"]["window_hours"] == 5
        assert entry["window_5h"]["utilization_pct"] == 0.0
        assert entry["window_5h"]["resets_at"] is None
        assert entry["window_7d"]["window_hours"] == 168
        assert entry["window_7d"]["utilization_pct"] == 0.0
        assert entry["rate_limit_mechanism"]
        assert entry["plan_tiers_summary"]
        assert len(entry["source_notes"]) >= 2


@pytest.mark.parametrize(
    ("harness_override", "wrapper", "expected"),
    [
        ("codex", None, "codex"),
        ("codex-native", None, "codex"),
        (None, "codex-native-ui", "codex"),
        (None, "codex-native-ui-subagent", "codex"),
        ("claude-sdk", None, "claude"),
        ("claude-native", None, "claude"),
        (None, "claude-code-native-ui", "claude"),
        (None, "claude-code-native-ui-subagent", "claude"),
        ("antigravity", None, "antigravity"),
        ("antigravity-native", None, "antigravity"),
        ("agy-native", None, "antigravity"),
        (None, "antigravity-native-ui", "antigravity"),
        ("pi", None, "pi"),
        ("pi-native", None, "pi"),
        ("native-pi", None, "pi"),
        (None, "pi-native-ui", "pi"),
        ("cursor-native", None, None),
    ],
)
def test_classify_harness_variants(
    db_uri: str,
    harness_override: str | None,
    wrapper: str | None,
    expected: str | None,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(
        title="classify",
        harness_override=harness_override,
        labels={WRAPPER_LABEL_KEY: wrapper} if wrapper else None,
    )
    assert classify_harness(conv) == expected


def test_aggregates_rolling_windows_active_and_costs(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    monkeypatch.setattr("omnigent.server.routes.harness_usage.now_epoch", lambda: _NOW)

    # Codex: 1 running in 5h, 1 completed in 5h, 1 in 7d (outside 5h), 1 older (>7d)
    _create_conv(
        store,
        monkeypatch,
        ts=_NOW - 1800,
        title="codex active",
        labels={WRAPPER_LABEL_KEY: "codex-native-ui"},
        live_status="running",
        tokens=1000,
        cost_usd=0.25,
    )
    _create_conv(
        store,
        monkeypatch,
        ts=_NOW - 7200,
        title="codex idle",
        harness_override="codex-native",
        live_status="idle",
        tokens=500,
        cost_usd=0.10,
    )
    _create_conv(
        store,
        monkeypatch,
        ts=_NOW - 2 * 86400,
        title="codex 2d ago",
        harness_override="codex",
        live_status="idle",
        tokens=2000,
        cost_usd=0.50,
    )
    _create_conv(
        store,
        monkeypatch,
        ts=_NOW - 10 * 86400,
        title="codex 10d ago",
        harness_override="codex",
        live_status="idle",
        tokens=4000,
        cost_usd=1.00,
    )
    # Archived running session should NOT count toward active_sessions,
    # but DOES still count toward historical 5h/7d quota.
    _create_conv(
        store,
        monkeypatch,
        ts=_NOW - 600,
        title="codex archived",
        harness_override="codex",
        live_status="running",
        archived=True,
        tokens=200,
        cost_usd=0.05,
    )

    # Antigravity: 1 waiting session
    _create_conv(
        store,
        monkeypatch,
        ts=_NOW - 300,
        title="agy waiting",
        labels={WRAPPER_LABEL_KEY: "antigravity-native-ui"},
        live_status="waiting",
        tokens=300,
        cost_usd=0.02,
    )

    report = _build_harness_usage_report(store, None)
    by_id = {entry.harness: entry for entry in report.harnesses}

    codex = by_id["codex"]
    assert codex.active_sessions == 1
    assert codex.total_sessions == 5
    assert codex.sessions_5h == 3
    assert codex.sessions_7d == 4
    assert codex.tokens_5h == 1700
    assert codex.tokens_7d == 3700
    assert codex.total_tokens == 7700
    assert codex.cost_5h_usd == pytest.approx(0.40)
    assert codex.cost_7d_usd == pytest.approx(0.90)
    assert codex.total_cost_usd == pytest.approx(1.90)
    assert codex.window_5h.resets_at == (_NOW - 7200) + 5 * 3600
    assert codex.window_7d.resets_at == (_NOW - 2 * 86400) + 7 * 86400
    assert codex.rate_limit_status == "ok"

    agy = by_id["antigravity"]
    assert agy.active_sessions == 1
    assert agy.sessions_5h == 1
    assert agy.rate_limit_status == "ok"


def test_rate_limit_statuses_approaching_and_rate_limited(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    monkeypatch.setattr("omnigent.server.routes.harness_usage.now_epoch", lambda: _NOW)

    # Claude: hit concurrency limit (4 active running sessions) -> approaching
    for idx in range(4):
        _create_conv(
            store,
            monkeypatch,
            ts=_NOW - (idx + 1) * 60,
            title=f"claude active {idx}",
            labels={WRAPPER_LABEL_KEY: "claude-code-native-ui"},
            live_status="running",
        )

    # Pi: a session blocked on a 429 rate limit -> rate_limited
    _create_conv(
        store,
        monkeypatch,
        ts=_NOW - 120,
        title="pi rate limited",
        harness_override="pi-native",
        live_status="failed",
        blocked_on="HTTP 429 rate_limit exceeded",
    )

    report = _build_harness_usage_report(store, None)
    by_id = {entry.harness: entry for entry in report.harnesses}

    assert by_id["claude"].active_sessions == 4
    assert by_id["claude"].rate_limit_status == "approaching"

    assert by_id["pi"].failed_sessions_5h == 1
    assert by_id["pi"].rate_limited_sessions_5h == 1
    assert by_id["pi"].rate_limit_status == "rate_limited"


async def test_multi_user_isolation_and_auth(
    multi_user_stores: tuple[SqlAlchemyConversationStore, SqlAlchemyPermissionStore],
    multi_user_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Unauthenticated request must fail closed with 401.
    unauth = await multi_user_client.get(ROUTE)
    assert unauth.status_code == 401

    # Seed one session owned by Alice and verify Bob does not see it.
    monkeypatch.setattr(
        "omnigent.stores.conversation_store.sqlalchemy_store.now_epoch",
        lambda: _NOW,
    )
    monkeypatch.setattr("omnigent.server.routes.harness_usage.now_epoch", lambda: _NOW)
    store, perm_store = multi_user_stores
    conv = store.create_conversation(title="Alice codex", harness_override="codex")
    perm_store.grant("alice@example.com", conv.id, LEVEL_OWNER)

    alice_resp = await multi_user_client.get(
        ROUTE, headers={"X-Forwarded-Email": "alice@example.com"}
    )
    bob_resp = await multi_user_client.get(ROUTE, headers={"X-Forwarded-Email": "bob@example.com"})
    assert alice_resp.status_code == 200
    assert bob_resp.status_code == 200

    alice_codex = next(h for h in alice_resp.json()["harnesses"] if h["harness"] == "codex")
    bob_codex = next(h for h in bob_resp.json()["harnesses"] if h["harness"] == "codex")
    assert alice_codex["total_sessions"] == 1
    assert bob_codex["total_sessions"] == 0
