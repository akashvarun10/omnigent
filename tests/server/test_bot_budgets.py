"""Tests for per-bot daily budgets, reservations, ledger dedupe, and API."""

from __future__ import annotations

import concurrent.futures
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from omnigent.bot_budgets import (
    apply_active_override,
    resolve_period,
    suggest_cheaper_model,
)
from omnigent.entities.bot_budget import (
    BotBudgetConfig,
    BotBudgetFallbackPolicy,
    BotBudgetOverrideRecord,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.bot_budgets import BotBudgetService, record_conversation_usage
from omnigent.stores.bot_budget_store import BotBudgetStore
from omnigent.stores.bot_store import BotStore
from omnigent.stores.conversation_store import (
    BOT_ID_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_BOT = "bot_alpha"
_FALLBACK_BOT = "bot_fallback"
_NOW = 1_780_000_000


@pytest.fixture()
def conversation_store(db_uri: str) -> SqlAlchemyConversationStore:
    return SqlAlchemyConversationStore(db_uri)


def _budget(**overrides: object) -> BotBudgetConfig:
    data: dict[str, object] = {
        "daily_cost_limit_usd": 0.10,
        "daily_token_limit": 10_000,
        "reset_timezone": "UTC",
        "warning_thresholds_pct": [80.0],
        "mode": "enforce",
        "fallback": {"action": "pause", "allowed_models": []},
    }
    data.update(overrides)
    return BotBudgetConfig.model_validate(data)


def test_default_budget_has_no_enforced_cap() -> None:
    config = BotBudgetConfig()
    assert config.daily_cost_limit_usd is None
    assert config.daily_token_limit is None
    assert config.mode == "report_only"
    assert config.fallback.action == "pause"


def test_period_handles_dst_spring_forward_and_fall_back() -> None:
    tz = "America/Los_Angeles"
    # 2026-03-08 is a 23-hour spring-forward day; 2026-11-01 is 25 hours.
    spring_noon = int(datetime(2026, 3, 8, 12, 0, tzinfo=ZoneInfo(tz)).timestamp())
    spring_period = resolve_period(spring_noon, tz)
    assert spring_period.day_key == "2026-03-08"
    assert spring_period.ends_at - spring_period.starts_at == 23 * 3600

    fall_noon = int(datetime(2026, 11, 1, 12, 0, tzinfo=ZoneInfo(tz)).timestamp())
    fall_period = resolve_period(fall_noon, tz)
    assert fall_period.day_key == "2026-11-01"
    assert fall_period.ends_at - fall_period.starts_at == 25 * 3600

    # Local midnight reset: 23:30 local is still the old day, 00:30 is the new one.
    before = int(datetime(2026, 3, 7, 23, 30, tzinfo=ZoneInfo(tz)).timestamp())
    after = int(datetime(2026, 3, 8, 0, 30, tzinfo=ZoneInfo(tz)).timestamp())
    assert resolve_period(before, tz).day_key == "2026-03-07"
    assert resolve_period(after, tz).day_key == "2026-03-08"


def test_override_prefers_task_scope_and_ignores_expired() -> None:
    config = _budget()
    overrides = [
        BotBudgetOverrideRecord(
            id="bot-wide",
            bot_id=_BOT,
            daily_cost_limit_usd=0.50,
            created_at=10,
        ),
        BotBudgetOverrideRecord(
            id="task-a",
            bot_id=_BOT,
            task_id="task_a",
            daily_cost_limit_usd=0.75,
            created_at=20,
        ),
        BotBudgetOverrideRecord(
            id="expired",
            bot_id=_BOT,
            task_id="task_a",
            daily_cost_limit_usd=99.0,
            created_at=30,
            expires_at=100,
        ),
    ]
    task_a = apply_active_override(config, overrides, task_id="task_a", now=200)
    assert task_a.config.daily_cost_limit_usd == 0.75
    assert task_a.override is not None and task_a.override.id == "task-a"

    task_b = apply_active_override(config, overrides, task_id="task_b", now=200)
    assert task_b.config.daily_cost_limit_usd == 0.50
    assert task_b.override is not None and task_b.override.id == "bot-wide"


def test_fallback_suggestion_stays_in_allowlist_and_harness_family() -> None:
    fallback = BotBudgetFallbackPolicy(
        action="suggest_cheaper",
        allowed_models=[
            "system.ai.claude-sonnet-4-6",
            "system.ai.gpt-5-4-nano",
        ],
    )
    suggested = suggest_cheaper_model(
        current_model="system.ai.claude-opus-4-8",
        harness="claude-native",
        fallback=fallback,
    )
    assert suggested == "system.ai.claude-sonnet-4-6"

    # A GPT-only allow-list cannot silently change a Claude session's harness.
    gpt_only = BotBudgetFallbackPolicy(
        action="suggest_cheaper", allowed_models=["system.ai.gpt-5-4-nano"]
    )
    assert (
        suggest_cheaper_model(
            current_model="system.ai.claude-opus-4-8",
            harness="claude-native",
            fallback=gpt_only,
        )
        is None
    )


def test_reserve_reconcile_dedupe_and_parent_child_totals(
    db_uri: str, conversation_store: SqlAlchemyConversationStore
) -> None:
    store = BotBudgetStore(db_uri)
    config = _budget(daily_cost_limit_usd=1.0, daily_token_limit=100_000)

    decision = store.reserve_budget(
        "alice@example.com",
        bot_id=_BOT,
        config=config,
        session_id="child-session",
        task_id="task_nightly",
        parent_run_id="parent-run",
        estimated_cost_usd=0.20,
        estimated_tokens=2_000,
        now=_NOW,
    )
    assert decision.allowed and decision.reservation_id

    settled = store.reconcile_reservation(
        "alice@example.com",
        decision.reservation_id,
        actual_cost_usd=0.15,
        actual_tokens=1_500,
        value_kind="billed",
        provider_request_id="provider-req-1",
        budget=config,
        now=_NOW + 1,
    )
    assert settled.entry is not None and not settled.deduplicated

    # Retrying the same provider receipt must not double count.
    duplicate = store.record_usage(
        "alice@example.com",
        bot_id=_BOT,
        cost_usd=0.15,
        tokens=1_500,
        value_kind="billed",
        session_id="child-session",
        task_id="task_nightly",
        parent_run_id="parent-run",
        provider_request_id="provider-req-1",
        budget=config,
        now=_NOW + 2,
    )
    assert duplicate.deduplicated is True

    # A second reservation reconciled with a receipt already charged is released, not charged.
    second = store.reserve_budget(
        "alice@example.com",
        bot_id=_BOT,
        config=config,
        session_id="parent-session",
        task_id="task_other",
        parent_run_id="parent-run",
        estimated_cost_usd=0.20,
        estimated_tokens=2_000,
        now=_NOW + 3,
    )
    assert second.allowed
    replayed = store.reconcile_reservation(
        "alice@example.com",
        second.reservation_id,
        actual_cost_usd=0.15,
        actual_tokens=1_500,
        value_kind="billed",
        provider_request_id="provider-req-1",
        budget=config,
        now=_NOW + 4,
    )
    assert replayed.deduplicated is True
    assert replayed.released is True

    status = store.get_bot_status(
        "alice@example.com",
        bot_id=_BOT,
        name="Alpha",
        slug="alpha",
        config=config,
        now=_NOW + 5,
    )
    assert status.daily_cost_usd == pytest.approx(0.15)
    assert status.daily_tokens == 1_500
    assert status.reserved_cost_usd == 0.0
    assert status.reserved_tokens == 0
    assert status.value_totals.billed_cost_usd == pytest.approx(0.15)
    assert status.value_totals.entry_count == 1
    breakdown = {item.task_id: item for item in status.task_breakdown}
    assert breakdown["task_nightly"].cost_usd == pytest.approx(0.15)
    assert breakdown["task_nightly"].tokens == 1_500


def test_concurrent_reservations_near_cap_never_overcommit(db_uri: str) -> None:
    config = _budget(daily_cost_limit_usd=0.10, daily_token_limit=100_000)

    barrier = threading.Barrier(6)

    def attempt(index: int) -> bool:
        store = BotBudgetStore(db_uri)
        barrier.wait(timeout=10)
        decision = store.reserve_budget(
            "alice@example.com",
            bot_id=_BOT,
            config=config,
            session_id=f"session-{index}",
            estimated_cost_usd=0.02,
            estimated_tokens=10,
            now=_NOW + index,
            ttl_seconds=600,
        )
        return decision.allowed

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        allowed = list(pool.map(attempt, range(6)))

    # Five jobs at $0.02 reach $0.10 (blocked at >= limit) => only 4 may hold.
    assert allowed.count(True) == 4
    assert allowed.count(False) == 2
    status = BotBudgetStore(db_uri).get_bot_status(
        "alice@example.com",
        bot_id=_BOT,
        name="Alpha",
        slug="alpha",
        config=config,
        now=_NOW + 20,
    )
    assert status.reserved_cost_usd == pytest.approx(0.08)
    assert status.daily_cost_usd == 0.0
    assert status.would_block is False


def test_cancellation_releases_hold_and_partial_actual_is_counted_once(db_uri: str) -> None:
    store = BotBudgetStore(db_uri)
    config = _budget(daily_cost_limit_usd=1.0, daily_token_limit=10_000)

    unused = store.reserve_budget(
        "alice@example.com",
        bot_id=_BOT,
        config=config,
        estimated_cost_usd=0.20,
        now=_NOW,
    )
    released = store.release_reservation("alice@example.com", unused.reservation_id, now=_NOW + 1)
    assert released.released is True
    assert released.entry is None

    partial = store.reserve_budget(
        "alice@example.com",
        bot_id=_BOT,
        config=config,
        estimated_cost_usd=0.20,
        now=_NOW + 2,
    )
    cancelled = store.cancel_reservation(
        "alice@example.com",
        partial.reservation_id,
        actual_cost_usd=0.03,
        actual_tokens=300,
        value_kind="estimated",
        provider_request_id="cancel-receipt-1",
        now=_NOW + 3,
    )
    assert cancelled.entry is not None
    # Retrying cancellation with the same receipt is idempotent.
    again = store.cancel_reservation(
        "alice@example.com",
        partial.reservation_id,
        actual_cost_usd=0.03,
        actual_tokens=300,
        value_kind="estimated",
        provider_request_id="cancel-receipt-1",
        now=_NOW + 4,
    )
    assert again.deduplicated is True
    status = store.get_bot_status(
        "alice@example.com",
        bot_id=_BOT,
        name="Alpha",
        slug="alpha",
        config=config,
        now=_NOW + 5,
    )
    assert status.daily_cost_usd == pytest.approx(0.03)
    assert status.daily_tokens == 300
    assert status.reserved_cost_usd == 0.0


def test_missing_pricing_is_distinguished_and_fails_closed_only_in_enforce(
    db_uri: str,
) -> None:
    store = BotBudgetStore(db_uri)
    enforce = _budget(daily_cost_limit_usd=1.0, daily_token_limit=10_000, mode="enforce")
    store.record_usage(
        "alice@example.com",
        bot_id=_BOT,
        cost_usd=None,
        tokens=250,
        value_kind="unknown",
        provider_request_id="unknown-receipt",
        budget=enforce,
        now=_NOW,
    )
    status = store.get_bot_status(
        "alice@example.com",
        bot_id=_BOT,
        name="Alpha",
        slug="alpha",
        config=enforce,
        now=_NOW + 1,
    )
    assert status.value_totals.unknown_cost_count == 1
    assert status.value_totals.entry_count == 1
    assert status.daily_tokens == 250

    decision = store.check_budget("alice@example.com", bot_id=_BOT, config=enforce, now=_NOW + 2)
    assert decision.allowed is False
    assert decision.status == "paused"
    assert "unknown_pricing" in decision.limit_reasons

    report_only = _budget(daily_cost_limit_usd=1.0, daily_token_limit=10_000, mode="report_only")
    report = store.check_budget("alice@example.com", bot_id=_BOT, config=report_only, now=_NOW + 3)
    assert report.allowed is True
    assert report.report_only is True
    assert report.would_block is True
    assert "unknown_pricing" in report.limit_reasons


def test_warning_history_and_overrides_and_fallback_suggestion(db_uri: str) -> None:
    store = BotBudgetStore(db_uri)
    config = _budget(
        daily_cost_limit_usd=1.0,
        daily_token_limit=100_000,
        warning_thresholds_pct=[50.0, 80.0],
        fallback={"action": "suggest_cheaper", "allowed_models": ["system.ai.claude-sonnet-4-6"]},
    )
    first = store.record_usage(
        "alice@example.com",
        bot_id=_BOT,
        cost_usd=0.60,
        tokens=100,
        value_kind="estimated",
        task_id="task_a",
        provider_request_id="warn-1",
        budget=config,
        now=_NOW,
    )
    assert [w.threshold_value for w in first.warnings] == [pytest.approx(0.50)]
    second = store.record_usage(
        "alice@example.com",
        bot_id=_BOT,
        cost_usd=0.30,
        tokens=100,
        value_kind="estimated",
        task_id="task_a",
        provider_request_id="warn-2",
        budget=config,
        now=_NOW + 1,
    )
    # Both 50% and 80% rows are returned, but neither is duplicated.
    assert sorted(round(w.threshold_value, 2) for w in second.warnings) == [0.5, 0.8]

    warn_status = store.get_bot_status(
        "alice@example.com",
        bot_id=_BOT,
        name="Alpha",
        slug="alpha",
        config=config,
        now=_NOW + 2,
    )
    assert len(warn_status.warning_history) == 2

    # Over-cap enforce check suggests an allowed cheaper model on the active harness.
    special = _budget(
        daily_cost_limit_usd=0.10,
        daily_token_limit=100_000,
        mode="enforce",
        fallback={
            "action": "suggest_cheaper",
            "allowed_models": ["system.ai.claude-sonnet-4-6", "system.ai.claude-haiku-4-5"],
        },
    )
    store.record_usage(
        "alice@example.com",
        bot_id=_FALLBACK_BOT,
        cost_usd=0.10,
        tokens=10,
        value_kind="billed",
        provider_request_id="cap-1",
        budget=special,
        now=_NOW + 2,
    )
    decision = store.check_budget(
        "alice@example.com",
        bot_id=_FALLBACK_BOT,
        config=special,
        now=_NOW + 3,
        current_model="system.ai.claude-opus-4-8",
        harness="claude-native",
    )
    assert decision.allowed is False
    assert decision.status == "suggest_cheaper"
    assert decision.suggested_model == "system.ai.claude-sonnet-4-6"

    # An allowed cheaper model still cannot bypass the hard cap.
    still_blocked = store.check_budget(
        "alice@example.com",
        bot_id=_FALLBACK_BOT,
        config=special,
        now=_NOW + 4,
        current_model="system.ai.claude-sonnet-4-6",
        harness="claude-native",
    )
    assert still_blocked.allowed is False

    # Task-scoped override raises the cap only for that task.
    override = store.create_override(
        "alice@example.com",
        bot_id=_FALLBACK_BOT,
        task_id="task_a",
        daily_cost_limit_usd=0.50,
        reason="launch day",
        now=_NOW + 5,
    )
    allowed_task = store.check_budget(
        "alice@example.com",
        bot_id=_FALLBACK_BOT,
        config=special,
        task_id="task_a",
        now=_NOW + 6,
        current_model="system.ai.claude-opus-4-8",
        harness="claude-native",
    )
    assert allowed_task.allowed is True
    assert allowed_task.daily_cost_limit_usd == 0.50
    other_task = store.check_budget(
        "alice@example.com",
        bot_id=_FALLBACK_BOT,
        config=special,
        task_id="task_b",
        now=_NOW + 7,
        current_model="system.ai.claude-opus-4-8",
        harness="claude-native",
    )
    assert other_task.allowed is False

    status = store.get_bot_status(
        "alice@example.com",
        bot_id=_FALLBACK_BOT,
        name="Fallback",
        slug="fallback",
        config=special,
        task_id="task_a",
        now=_NOW + 8,
    )
    assert status.active_override_id == override.id
    assert len(status.overrides) == 1
    assert len(status.warning_history) == 1


def test_dst_day_reset_splits_usage_into_local_days(db_uri: str) -> None:
    store = BotBudgetStore(db_uri)
    tz = "America/Los_Angeles"
    config = _budget(
        daily_cost_limit_usd=1.0,
        daily_token_limit=100_000,
        reset_timezone=tz,
    )
    before = int(datetime(2026, 3, 7, 23, 30, tzinfo=ZoneInfo(tz)).timestamp())
    after = int(datetime(2026, 3, 8, 0, 30, tzinfo=ZoneInfo(tz)).timestamp())
    store.record_usage(
        "alice@example.com",
        bot_id=_BOT,
        cost_usd=0.20,
        tokens=20,
        value_kind="billed",
        provider_request_id="dst-before",
        budget=config,
        now=before,
        occurred_at=before,
    )
    store.record_usage(
        "alice@example.com",
        bot_id=_BOT,
        cost_usd=0.30,
        tokens=30,
        value_kind="billed",
        provider_request_id="dst-after",
        budget=config,
        now=after,
        occurred_at=after,
    )
    first_day = store.get_bot_status(
        "alice@example.com",
        bot_id=_BOT,
        name="Alpha",
        slug="alpha",
        config=config,
        now=before,
    )
    assert first_day.period_day == "2026-03-07"
    assert first_day.daily_cost_usd == pytest.approx(0.20)
    second_day = store.get_bot_status(
        "alice@example.com",
        bot_id=_BOT,
        name="Alpha",
        slug="alpha",
        config=config,
        now=after,
    )
    assert second_day.period_day == "2026-03-08"
    assert second_day.daily_cost_usd == pytest.approx(0.30)
    assert second_day.resets_at - resolve_period(after, tz).starts_at == 23 * 3600


def test_record_conversation_usage_attributes_bot_and_task_without_double_count(
    db_uri: str, conversation_store: SqlAlchemyConversationStore
) -> None:
    conv = conversation_store.create_conversation(
        title="scheduled run",
        labels={
            BOT_ID_LABEL_KEY: "bot_jarvis",
            SCHEDULED_TASK_ORIGIN_LABEL_KEY: "task_123",
        },
    )
    first = record_conversation_usage(
        conversation_store,
        conv,
        cost_usd=0.12,
        tokens=120,
        value_kind="estimated",
        provider_request_id="conv-receipt-1",
        occurred_at=_NOW,
    )
    assert first is not None and first.entry is not None
    duplicate = record_conversation_usage(
        conversation_store,
        conv,
        cost_usd=0.12,
        tokens=120,
        value_kind="estimated",
        provider_request_id="conv-receipt-1",
        occurred_at=_NOW,
    )
    assert duplicate is not None and duplicate.deduplicated is True

    # A sub-agent session inherits its root's bot/task attribution.
    child = conversation_store.create_conversation(
        kind="sub_agent", title="child", parent_conversation_id=conv.id
    )
    child_record = record_conversation_usage(
        conversation_store,
        child,
        cost_usd=0.08,
        tokens=80,
        value_kind="billed",
        provider_request_id="conv-receipt-child",
        occurred_at=_NOW,
    )
    assert child_record is not None and child_record.entry is not None
    assert child_record.entry.task_id == "task_123"

    bot_store = BotStore(db_uri)
    service = BotBudgetService(bot_store, BotBudgetStore(db_uri))
    bots = {item.bot_id: item for item in service.dashboard(None, now=_NOW + 1)}
    jarvis = bots["bot_jarvis"]
    assert jarvis.daily_cost_usd == pytest.approx(0.20)
    assert jarvis.daily_tokens == 200
    assert jarvis.value_totals.billed_cost_usd == pytest.approx(0.08)
    assert jarvis.value_totals.estimated_cost_usd == pytest.approx(0.12)
    breakdown = {item.task_id: item for item in jarvis.task_breakdown}
    assert breakdown["task_123"].cost_usd == pytest.approx(0.20)


@pytest.mark.asyncio
async def test_budget_api_routes_config_reserve_check_and_dashboard(
    client: httpx.AsyncClient,
) -> None:
    config_resp = await client.put(
        "/v1/bots/bot_jarvis/budget",
        json={
            "daily_cost_limit_usd": 1.0,
            "daily_token_limit": 50_000,
            "reset_timezone": "UTC",
            "warning_thresholds_pct": [80.0],
            "mode": "enforce",
            "fallback": {"action": "pause", "allowed_models": []},
        },
    )
    assert config_resp.status_code == 200, config_resp.text
    assert config_resp.json()["effective_mode"] == "enforce"

    usage_resp = await client.post(
        "/v1/bots/bot_jarvis/budget/usage",
        json={
            "cost_usd": 0.40,
            "tokens": 400,
            "value_kind": "billed",
            "session_id": "sess-1",
            "task_id": "task_1",
            "provider_request_id": "api-req-1",
        },
    )
    assert usage_resp.status_code == 200, usage_resp.text
    assert usage_resp.json()["deduplicated"] is False
    duplicate = await client.post(
        "/v1/bots/bot_jarvis/budget/usage",
        json={
            "cost_usd": 0.40,
            "tokens": 400,
            "value_kind": "billed",
            "provider_request_id": "api-req-1",
        },
    )
    assert duplicate.json()["deduplicated"] is True

    reserve = await client.post(
        "/v1/bots/bot_jarvis/budget/reservations",
        json={
            "estimated_cost_usd": 0.20,
            "estimated_tokens": 200,
            "session_id": "sess-2",
            "task_id": "task_1",
        },
    )
    assert reserve.status_code == 200, reserve.text
    decision = reserve.json()
    assert decision["allowed"] is True
    assert decision["reservation_id"]

    blocked = await client.post(
        "/v1/bots/bot_jarvis/budget/reservations",
        json={
            "estimated_cost_usd": 0.50,
            "estimated_tokens": 100,
            "session_id": "sess-3",
        },
    )
    assert blocked.status_code == 200
    assert blocked.json()["allowed"] is False
    assert blocked.json()["status"] == "paused"

    reconciled = await client.post(
        f"/v1/bots/bot_jarvis/budget/reservations/{decision['reservation_id']}/reconcile",
        json={
            "actual_cost_usd": 0.18,
            "actual_tokens": 180,
            "value_kind": "billed",
            "provider_request_id": "api-req-2",
        },
    )
    assert reconciled.status_code == 200, reconciled.text
    assert reconciled.json()["entry"]["cost_usd"] == pytest.approx(0.18)

    override = await client.post(
        "/v1/bots/bot_jarvis/budget/overrides",
        json={"daily_cost_limit_usd": 2.0, "reason": "temporary", "task_id": "task_1"},
    )
    assert override.status_code == 201, override.text
    override_id = override.json()["id"]

    status = await client.get("/v1/bots/bot_jarvis/budget?task_id=task_1")
    assert status.status_code == 200
    body = status.json()
    assert body["daily_cost_usd"] == pytest.approx(0.58)
    assert body["daily_tokens"] == 580
    assert body["reserved_cost_usd"] == 0.0
    assert body["active_override_id"] == override_id
    assert body["overrides"][0]["reason"] == "temporary"

    dashboard = await client.get("/v1/bot-budgets")
    assert dashboard.status_code == 200
    assert any(bot["bot_id"] == "bot_jarvis" for bot in dashboard.json()["bots"])

    harness = await client.get("/v1/harness-usage")
    assert harness.status_code == 200
    assert any(bot["bot_id"] == "bot_jarvis" for bot in harness.json()["bot_budgets"])

    deleted = await client.delete(f"/v1/bots/bot_jarvis/budget/overrides/{override_id}")
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True


def test_multiple_receipts_accumulate_then_complete_once(db_uri: str) -> None:
    store = BotBudgetStore(db_uri)
    config = _budget(daily_cost_limit_usd=1.0, daily_token_limit=10_000)
    reservation = store.reserve_budget(
        "alice@example.com",
        bot_id=_BOT,
        config=config,
        session_id="multi-session",
        estimated_cost_usd=0.20,
        estimated_tokens=2_000,
        now=_NOW,
    )
    assert reservation.allowed and reservation.reservation_id

    for index, (cost, tokens) in enumerate([(0.03, 300), (0.04, 400)], start=1):
        recorded = store.record_usage(
            "alice@example.com",
            bot_id=_BOT,
            cost_usd=cost,
            tokens=tokens,
            value_kind="estimated",
            session_id="multi-session",
            provider_request_id=f"multi-receipt-{index}",
            budget=config,
            now=_NOW + index,
        )
        assert recorded.entry is not None
        assert recorded.entry.reservation_id == reservation.reservation_id
        assert recorded.reservation is not None
        # Both receipts stay attached to the held job; the hold is not settled
        # by the first receipt.
        assert recorded.reservation.status == "reserved"

    mid = store.get_bot_status(
        "alice@example.com",
        bot_id=_BOT,
        name="Alpha",
        slug="alpha",
        config=config,
        now=_NOW + 3,
    )
    assert mid.daily_cost_usd == pytest.approx(0.07)
    assert mid.daily_tokens == 700
    assert mid.reserved_cost_usd == pytest.approx(0.13)
    assert mid.reserved_tokens == 1_300
    assert mid.value_totals.entry_count == 2

    completed = store.reconcile_reservation(
        "alice@example.com",
        reservation.reservation_id,
        actual_cost_usd=0.07,
        actual_tokens=700,
        budget=config,
        now=_NOW + 4,
    )
    assert completed.reservation is not None
    assert completed.reservation.status == "committed"
    final = store.get_bot_status(
        "alice@example.com",
        bot_id=_BOT,
        name="Alpha",
        slug="alpha",
        config=config,
        now=_NOW + 5,
    )
    assert final.daily_cost_usd == pytest.approx(0.07)
    assert final.daily_tokens == 700
    assert final.reserved_cost_usd == 0.0
    assert final.reserved_tokens == 0
    assert final.value_totals.entry_count == 2


def test_complete_session_reservations_releases_remaining_hold(db_uri: str) -> None:
    store = BotBudgetStore(db_uri)
    config = _budget(daily_cost_limit_usd=1.0, daily_token_limit=10_000)
    reservation = store.reserve_budget(
        "alice@example.com",
        bot_id=_BOT,
        config=config,
        session_id="complete-session",
        estimated_cost_usd=0.25,
        estimated_tokens=2_500,
        now=_NOW,
    )
    assert reservation.allowed
    store.record_usage(
        "alice@example.com",
        bot_id=_BOT,
        cost_usd=0.05,
        tokens=500,
        value_kind="estimated",
        session_id="complete-session",
        provider_request_id="complete-receipt",
        budget=config,
        now=_NOW + 1,
    )
    assert (
        store.complete_session_reservations("alice@example.com", "complete-session", now=_NOW + 2)
        == 1
    )
    saved = store.get_reservation("alice@example.com", reservation.reservation_id)
    assert saved is not None and saved.status == "committed"
    status = store.get_bot_status(
        "alice@example.com",
        bot_id=_BOT,
        name="Alpha",
        slug="alpha",
        config=config,
        now=_NOW + 3,
    )
    assert status.daily_cost_usd == pytest.approx(0.05)
    assert status.reserved_cost_usd == 0.0


def test_resolve_dispatch_estimates_bounds_missing_enforced_estimates() -> None:
    from omnigent.server.bot_budgets import (
        DEFAULT_DISPATCH_ESTIMATE_COST_USD,
        DEFAULT_DISPATCH_ESTIMATE_TOKENS,
        resolve_dispatch_estimates,
    )

    enforce = _budget(daily_cost_limit_usd=1.0, daily_token_limit=10_000)
    assert resolve_dispatch_estimates(enforce, None, None) == (
        DEFAULT_DISPATCH_ESTIMATE_COST_USD,
        DEFAULT_DISPATCH_ESTIMATE_TOKENS,
    )
    assert resolve_dispatch_estimates(enforce, 0.0, 0) == (
        DEFAULT_DISPATCH_ESTIMATE_COST_USD,
        DEFAULT_DISPATCH_ESTIMATE_TOKENS,
    )
    assert resolve_dispatch_estimates(enforce, 0.12, 345) == (0.12, 345)

    report_only = _budget(
        daily_cost_limit_usd=1.0,
        daily_token_limit=10_000,
        mode="report_only",
    )
    assert resolve_dispatch_estimates(report_only, None, None) == (0.0, 0)


def test_dispatch_budget_check_fails_closed_for_enforced_storage_failure(
    db_uri: str,
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server import bot_budgets
    from omnigent.server.bot_budgets import (
        dispatch_budget_check,
        guard_session_dispatch_budget,
    )

    bot_store = BotStore(db_uri)
    bot_store.ensure_jarvis(None)
    bot_store.update_bot(
        None,
        "bot_jarvis",
        budget=_budget(daily_cost_limit_usd=1.0, daily_token_limit=10_000),
    )
    monkeypatch.setattr(bot_budgets, "open_bot_budget_store", lambda _store: None)
    blocked = dispatch_budget_check(
        conversation_store,
        user_id=None,
        bot_id="bot_jarvis",
        session_id="sess-fail",
    )
    assert blocked is not None
    assert blocked.allowed is False
    assert "budget_unavailable" in blocked.limit_reasons

    # Report-only keeps its non-blocking behavior on a storage failure.
    bot_store.update_bot(
        None,
        "bot_jarvis",
        budget=_budget(
            daily_cost_limit_usd=1.0,
            daily_token_limit=10_000,
            mode="report_only",
        ),
    )
    assert (
        dispatch_budget_check(
            conversation_store,
            user_id=None,
            bot_id="bot_jarvis",
            session_id="sess-report",
        )
        is None
    )
    # The dispatch guard itself blocks the enforced bot on the same failure.
    bot_store.update_bot(
        None,
        "bot_jarvis",
        budget=_budget(daily_cost_limit_usd=1.0, daily_token_limit=10_000),
    )
    conv = conversation_store.create_conversation(
        title="Home Chat", labels={BOT_ID_LABEL_KEY: "bot_jarvis"}
    )
    with pytest.raises(OmnigentError) as exc_info:
        guard_session_dispatch_budget(conversation_store, conv)
    assert exc_info.value.code == ErrorCode.BUDGET_EXCEEDED


def test_dispatch_budget_check_blocks_unestimated_jobs_near_cap(db_uri: str) -> None:
    from omnigent.server.bot_budgets import (
        DEFAULT_DISPATCH_ESTIMATE_COST_USD,
        dispatch_budget_check,
    )

    bot_store = BotStore(db_uri)
    bot_store.ensure_jarvis(None)
    bot_store.update_bot(
        None,
        "bot_jarvis",
        budget=_budget(daily_cost_limit_usd=0.10, daily_token_limit=100_000),
    )
    conv_store = SqlAlchemyConversationStore(db_uri)
    first = dispatch_budget_check(
        conv_store,
        user_id=None,
        bot_id="bot_jarvis",
        session_id="sess-1",
    )
    assert first is not None and first.allowed is True
    assert first.reserved_cost_usd == 0.0
    assert first.reservation_id
    # The server-side bound was reserved even though no estimate was supplied.
    assert pytest.approx(0.05) == DEFAULT_DISPATCH_ESTIMATE_COST_USD
    second = dispatch_budget_check(
        conv_store,
        user_id=None,
        bot_id="bot_jarvis",
        session_id="sess-2",
    )
    assert second is not None and second.allowed is False
    assert second.status == "paused"


def test_dispatch_level_concurrent_requests_do_not_overcommit(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio as _asyncio

    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.routes._sessions.helpers import _SessionEventDispatchResult
    from omnigent.server.schemas import SessionEventInput

    bot_store = BotStore(db_uri)
    bot_store.ensure_jarvis(None)
    bot_store.update_bot(
        None,
        "bot_jarvis",
        budget=_budget(daily_cost_limit_usd=0.10, daily_token_limit=100_000),
    )
    conv_store = SqlAlchemyConversationStore(db_uri)
    conv = conv_store.create_conversation(
        title="Home Chat",
        labels={BOT_ID_LABEL_KEY: "bot_jarvis"},
    )

    async def fake_inner(*args: object, **kwargs: object) -> _SessionEventDispatchResult:
        return _SessionEventDispatchResult(item_id="item", pending_id=None)

    monkeypatch.setattr(orchestration, "_dispatch_session_event_to_runner_inner", fake_inner)

    async def run_all() -> list[object]:
        async def one(index: int) -> object:
            body = SessionEventInput(
                type="message",
                data={
                    "role": "user",
                    "content": [{"type": "input_text", "text": "hi"}],
                    "provider_request_id": f"dispatch-{index}",
                },
            )
            try:
                return await orchestration._dispatch_session_event_to_runner_impl(
                    conv.id,
                    conv,
                    body,
                    conv_store,
                    None,
                    agent_name=None,
                    file_store=None,
                    artifact_store=None,
                    factory=None,
                )
            except OmnigentError as exc:
                return exc.code

        return await _asyncio.gather(*(one(index) for index in range(4)))

    results = _asyncio.run(run_all())
    blocked = [item for item in results if item == ErrorCode.BUDGET_EXCEEDED]
    accepted = [
        item for item in results if isinstance(item, _SessionEventDispatchResult) and item.accepted
    ]
    # Two $0.05 unknown-estimate holds reach the $0.10 cap; only one may pass.
    assert len(accepted) == 1
    assert len(blocked) == 3
    status = BotBudgetStore(db_uri).get_bot_status(
        None,
        bot_id="bot_jarvis",
        name="Jarvis",
        slug="jarvis",
        config=bot_store.get_bot_readonly(None, "bot_jarvis").budget,
    )
    assert status.reserved_cost_usd == pytest.approx(0.05)


def test_dispatch_failure_releases_hold_and_ordinary_chat_is_unguarded(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio as _asyncio

    from omnigent.server.bot_budgets import guard_session_dispatch_budget
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.routes._sessions.helpers import _SessionEventDispatchResult
    from omnigent.server.schemas import SessionEventInput

    bot_store = BotStore(db_uri)
    bot_store.ensure_jarvis(None)
    config = _budget(daily_cost_limit_usd=1.0, daily_token_limit=100_000)
    bot_store.update_bot(None, "bot_jarvis", budget=config)
    conv_store = SqlAlchemyConversationStore(db_uri)
    bot_conv = conv_store.create_conversation(
        title="Home Chat", labels={BOT_ID_LABEL_KEY: "bot_jarvis"}
    )

    async def failing_inner(*args: object, **kwargs: object) -> _SessionEventDispatchResult:
        raise RuntimeError("runner refused")

    monkeypatch.setattr(orchestration, "_dispatch_session_event_to_runner_inner", failing_inner)
    body = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "content": [{"type": "input_text", "text": "hi"}],
            "provider_request_id": "fail-dispatch",
        },
    )
    with pytest.raises(RuntimeError):
        _asyncio.run(
            orchestration._dispatch_session_event_to_runner_impl(
                bot_conv.id,
                bot_conv,
                body,
                conv_store,
                None,
                agent_name=None,
                file_store=None,
                artifact_store=None,
                factory=None,
            )
        )
    status = BotBudgetStore(db_uri).get_bot_status(
        None,
        bot_id="bot_jarvis",
        name="Jarvis",
        slug="jarvis",
        config=config,
        now=_NOW,
    )
    assert status.reserved_cost_usd == 0.0
    assert status.reserved_tokens == 0

    # An ordinary unlabelled chat has no bot budget guard and no hold/ledger.
    ordinary = conv_store.create_conversation(title="ordinary chat")
    assert (
        guard_session_dispatch_budget(
            conv_store, ordinary, estimated_cost_usd=1.0, estimated_tokens=1000
        )
        is None
    )
    assert (
        record_conversation_usage(
            conv_store,
            ordinary,
            cost_usd=0.5,
            tokens=500,
            value_kind="estimated",
            provider_request_id="ordinary-receipt",
        )
        is None
    )

    async def ok_inner(*args: object, **kwargs: object) -> _SessionEventDispatchResult:
        return _SessionEventDispatchResult(item_id="ordinary", pending_id=None)

    monkeypatch.setattr(orchestration, "_dispatch_session_event_to_runner_inner", ok_inner)
    ordinary_body = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "content": [{"type": "input_text", "text": "hello"}],
            "provider_request_id": "ordinary-dispatch",
        },
    )
    ordinary_result = _asyncio.run(
        orchestration._dispatch_session_event_to_runner_impl(
            ordinary.id,
            ordinary,
            ordinary_body,
            conv_store,
            None,
            agent_name=None,
            file_store=None,
            artifact_store=None,
            factory=None,
        )
    )
    assert ordinary_result.accepted is True
    ordinary_status = BotBudgetStore(db_uri).get_bot_status(
        None,
        bot_id="bot_jarvis",
        name="Jarvis",
        slug="jarvis",
        config=config,
    )
    assert ordinary_status.reserved_cost_usd == 0.0
    assert ordinary_status.daily_cost_usd == 0.0


def test_unlabelled_schedule_is_not_assigned_to_jarvis(
    db_uri: str,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    from omnigent.server.bot_budgets import guard_session_dispatch_budget

    conv = conversation_store.create_conversation(
        title="nightly task",
        labels={SCHEDULED_TASK_ORIGIN_LABEL_KEY: "task_unlabelled"},
    )
    assert (
        guard_session_dispatch_budget(
            conversation_store, conv, estimated_cost_usd=1.0, estimated_tokens=1000
        )
        is None
    )
    recorded = record_conversation_usage(
        conversation_store,
        conv,
        cost_usd=0.25,
        tokens=250,
        value_kind="billed",
        provider_request_id="unlabelled-schedule-receipt",
        occurred_at=_NOW,
    )
    assert recorded is not None and recorded.entry is not None
    assert recorded.entry.bot_id is None
    assert recorded.entry.task_id == "task_unlabelled"

    service = BotBudgetService(BotStore(db_uri), BotBudgetStore(db_uri))
    jarvis = next(
        bot for bot in service.dashboard(None, now=_NOW + 1) if bot.bot_id == "bot_jarvis"
    )
    assert jarvis.daily_cost_usd == 0.0
    assert jarvis.daily_tokens == 0
    assert jarvis.reserved_cost_usd == 0.0
