"""REST API for per-bot spending limits, checks, reservations, and overrides."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from omnigent.entities.bot_budget import (
    BotBudgetConfig,
    BotBudgetDecision,
    BotBudgetOverrideRecord,
    BotBudgetOverviewResponse,
    BotBudgetReservationRecord,
    BotBudgetStatus,
    BotBudgetWarningRecord,
    BotUsageLedgerEntry,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import AuthProvider
from omnigent.server.bot_budgets import (
    BotBudgetService,
    open_bot_budget_store,
)
from omnigent.server.routes._auth_helpers import require_user
from omnigent.stores import ConversationStore
from omnigent.stores.bot_budget_store import UsageRecordResult
from omnigent.stores.bot_store import BotStore


class BudgetCheckRequest(BaseModel):
    """Body for a read-only budget check (also used by #32/#37)."""

    model_config = ConfigDict(extra="ignore")

    task_id: str | None = None
    session_id: str | None = None
    parent_run_id: str | None = None
    provider_request_id: str | None = None
    estimated_cost_usd: float | None = Field(default=None, ge=0)
    estimated_tokens: int | None = Field(default=None, ge=0)
    current_model: str | None = None
    harness: str | None = None
    candidate_models: list[str] | None = None


class BudgetReserveRequest(BudgetCheckRequest):
    """Body for an atomic reservation before dispatch."""

    ttl_seconds: int | None = Field(default=None, gt=0)


class BudgetUsageRequest(BaseModel):
    """Body for recording one deduplicated usage receipt."""

    model_config = ConfigDict(extra="ignore")

    cost_usd: float | None = Field(default=None, ge=0)
    tokens: int | None = Field(default=None, ge=0)
    value_kind: str | None = None
    session_id: str | None = None
    task_id: str | None = None
    parent_run_id: str | None = None
    provider_request_id: str | None = None
    reservation_id: str | None = None
    occurred_at: int | None = None


class BudgetReconcileRequest(BaseModel):
    """Body for reconciling, cancelling, or releasing a reservation."""

    model_config = ConfigDict(extra="ignore")

    actual_cost_usd: float | None = Field(default=None, ge=0)
    actual_tokens: int | None = Field(default=None, ge=0)
    value_kind: str | None = None
    provider_request_id: str | None = None
    failed: bool = False


class BudgetOverrideRequest(BaseModel):
    """Body for creating a temporary bot/task ceiling override."""

    model_config = ConfigDict(extra="ignore")

    daily_cost_limit_usd: float | None = Field(default=None, gt=0)
    daily_token_limit: int | None = Field(default=None, gt=0)
    task_id: str | None = None
    reason: str = Field(default="", max_length=512)
    expires_at: int | None = None


class UsageRecordResponse(BaseModel):
    """Serialized result of recording or reconciling usage."""

    entry: BotUsageLedgerEntry | None = None
    deduplicated: bool = False
    warnings: list[BotBudgetWarningRecord] = Field(default_factory=list)
    reservation: BotBudgetReservationRecord | None = None
    released: bool = False


def _usage_response(result: UsageRecordResult) -> UsageRecordResponse:
    return UsageRecordResponse(
        entry=result.entry,
        deduplicated=result.deduplicated,
        warnings=result.warnings,
        reservation=result.reservation,
        released=result.released,
    )


def create_bot_budgets_router(
    bot_store: BotStore,
    *,
    conversation_store: ConversationStore,
    auth_provider: AuthProvider | None = None,
) -> APIRouter:
    """Build the bot budget router; mount with ``prefix="/v1"``."""
    router = APIRouter()
    budget_store = open_bot_budget_store(conversation_store)
    if budget_store is None:
        return router
    service = BotBudgetService(bot_store, budget_store)

    @router.get("/bot-budgets", response_model=BotBudgetOverviewResponse)
    async def list_bot_budgets(request: Request) -> BotBudgetOverviewResponse:
        user_id = require_user(request, auth_provider)
        statuses = await asyncio.to_thread(service.dashboard, user_id)
        from omnigent.db.utils import now_epoch

        return BotBudgetOverviewResponse(generated_at=now_epoch(), bots=statuses)

    @router.get("/bots/{bot_id}/budget", response_model=BotBudgetStatus)
    async def get_bot_budget(
        request: Request,
        bot_id: str,
        task_id: str | None = None,
    ) -> BotBudgetStatus:
        user_id = require_user(request, auth_provider)
        return await asyncio.to_thread(service.status, user_id, bot_id, task_id=task_id)

    @router.put("/bots/{bot_id}/budget", response_model=BotBudgetStatus)
    async def put_bot_budget(
        request: Request,
        bot_id: str,
        body: BotBudgetConfig,
    ) -> BotBudgetStatus:
        user_id = require_user(request, auth_provider)
        await asyncio.to_thread(service.update_config, user_id, bot_id, body)
        return await asyncio.to_thread(service.status, user_id, bot_id)

    @router.post("/bots/{bot_id}/budget/check", response_model=BotBudgetDecision)
    async def check_bot_budget(
        request: Request,
        bot_id: str,
        body: BudgetCheckRequest,
    ) -> BotBudgetDecision:
        user_id = require_user(request, auth_provider)
        return await asyncio.to_thread(
            service.check,
            user_id,
            bot_id,
            task_id=body.task_id,
            estimated_cost_usd=body.estimated_cost_usd,
            estimated_tokens=body.estimated_tokens,
            current_model=body.current_model,
            harness=body.harness,
            candidate_models=body.candidate_models,
        )

    @router.post(
        "/bots/{bot_id}/budget/reservations",
        response_model=BotBudgetDecision,
    )
    async def reserve_bot_budget(
        request: Request,
        bot_id: str,
        body: BudgetReserveRequest,
    ) -> BotBudgetDecision:
        user_id = require_user(request, auth_provider)
        return await asyncio.to_thread(
            service.reserve,
            user_id,
            bot_id,
            task_id=body.task_id,
            session_id=body.session_id,
            parent_run_id=body.parent_run_id,
            provider_request_id=body.provider_request_id,
            estimated_cost_usd=body.estimated_cost_usd,
            estimated_tokens=body.estimated_tokens,
            ttl_seconds=body.ttl_seconds,
            current_model=body.current_model,
            harness=body.harness,
            candidate_models=body.candidate_models,
        )

    @router.post(
        "/bots/{bot_id}/budget/reservations/{reservation_id}/reconcile",
        response_model=UsageRecordResponse,
    )
    async def reconcile_bot_reservation(
        request: Request,
        bot_id: str,
        reservation_id: str,
        body: BudgetReconcileRequest,
    ) -> UsageRecordResponse:
        user_id = require_user(request, auth_provider)
        await asyncio.to_thread(service._require_bot, user_id, bot_id)
        result = await asyncio.to_thread(
            service.reconcile,
            user_id,
            reservation_id,
            actual_cost_usd=body.actual_cost_usd,
            actual_tokens=body.actual_tokens,
            value_kind=body.value_kind,
            provider_request_id=body.provider_request_id,
            failed=body.failed,
        )
        return _usage_response(result)

    @router.post(
        "/bots/{bot_id}/budget/reservations/{reservation_id}/release",
        response_model=UsageRecordResponse,
    )
    async def release_bot_reservation(
        request: Request,
        bot_id: str,
        reservation_id: str,
    ) -> UsageRecordResponse:
        user_id = require_user(request, auth_provider)
        await asyncio.to_thread(service._require_bot, user_id, bot_id)
        result = await asyncio.to_thread(service.release, user_id, reservation_id)
        return _usage_response(result)

    @router.post(
        "/bots/{bot_id}/budget/reservations/{reservation_id}/cancel",
        response_model=UsageRecordResponse,
    )
    async def cancel_bot_reservation(
        request: Request,
        bot_id: str,
        reservation_id: str,
        body: BudgetReconcileRequest | None = None,
    ) -> UsageRecordResponse:
        user_id = require_user(request, auth_provider)
        await asyncio.to_thread(service._require_bot, user_id, bot_id)
        payload = body or BudgetReconcileRequest()
        result = await asyncio.to_thread(
            service.cancel,
            user_id,
            reservation_id,
            actual_cost_usd=payload.actual_cost_usd,
            actual_tokens=payload.actual_tokens,
            value_kind=payload.value_kind,
            provider_request_id=payload.provider_request_id,
        )
        return _usage_response(result)

    @router.post("/bots/{bot_id}/budget/usage", response_model=UsageRecordResponse)
    async def record_bot_budget_usage(
        request: Request,
        bot_id: str,
        body: BudgetUsageRequest,
    ) -> UsageRecordResponse:
        user_id = require_user(request, auth_provider)
        bot = await asyncio.to_thread(service._require_bot, user_id, bot_id)
        result = await asyncio.to_thread(
            service.record_usage,
            user_id,
            bot_id=bot.id,
            cost_usd=body.cost_usd,
            tokens=body.tokens,
            value_kind=body.value_kind,
            session_id=body.session_id,
            task_id=body.task_id,
            parent_run_id=body.parent_run_id,
            provider_request_id=body.provider_request_id,
            reservation_id=body.reservation_id,
            occurred_at=body.occurred_at,
        )
        return _usage_response(result)

    @router.get(
        "/bots/{bot_id}/budget/overrides",
        response_model=list[BotBudgetOverrideRecord],
    )
    async def list_bot_budget_overrides(
        request: Request,
        bot_id: str,
        include_expired: bool = True,
    ) -> list[BotBudgetOverrideRecord]:
        user_id = require_user(request, auth_provider)
        return await asyncio.to_thread(
            service.list_overrides,
            user_id,
            bot_id,
            include_expired=include_expired,
        )

    @router.post(
        "/bots/{bot_id}/budget/overrides",
        response_model=BotBudgetOverrideRecord,
        status_code=201,
    )
    async def create_bot_budget_override(
        request: Request,
        bot_id: str,
        body: BudgetOverrideRequest,
    ) -> BotBudgetOverrideRecord:
        user_id = require_user(request, auth_provider)
        return await asyncio.to_thread(
            service.create_override,
            user_id,
            bot_id,
            daily_cost_limit_usd=body.daily_cost_limit_usd,
            daily_token_limit=body.daily_token_limit,
            task_id=body.task_id,
            reason=body.reason,
            expires_at=body.expires_at,
        )

    @router.delete("/bots/{bot_id}/budget/overrides/{override_id}")
    async def delete_bot_budget_override(
        request: Request,
        bot_id: str,
        override_id: str,
    ) -> dict[str, Any]:
        user_id = require_user(request, auth_provider)
        deleted = await asyncio.to_thread(service.delete_override, user_id, bot_id, override_id)
        if not deleted:
            raise OmnigentError(
                f"Budget override {override_id!r} not found",
                code=ErrorCode.NOT_FOUND,
            )
        return {"deleted": True, "id": override_id}

    return router


__all__ = ["create_bot_budgets_router"]
