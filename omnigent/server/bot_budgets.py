"""Service layer for per-bot spending budgets and dispatch checks."""

from __future__ import annotations

import logging
from typing import Any

from omnigent.entities.bot_budget import (
    BotBudgetConfig,
    BotBudgetDecision,
    BotBudgetOverrideRecord,
    BotBudgetStatus,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.feature_flags import Feature, resolve_feature_flags
from omnigent.stores.bot_budget_store import (
    BotBudgetStore,
    UsageRecordResult,
)
from omnigent.stores.bot_store import (
    BotRecord,
    BotStore,
    open_bot_store,
)
from omnigent.stores.conversation_store import (
    BOT_ID_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
)

_logger = logging.getLogger(__name__)

# Server-side bound reserved when a dispatch supplies no estimate. It keeps
# concurrent unestimated jobs from all passing a ceiling simultaneously.
DEFAULT_DISPATCH_ESTIMATE_COST_USD = 0.05
DEFAULT_DISPATCH_ESTIMATE_TOKENS = 1_000


def bot_budgets_enabled() -> bool:
    """Read the live release flag at the point of use."""
    return resolve_feature_flags().enabled(Feature.BOT_BUDGETS)


def open_bot_budget_store(conversation_store: object) -> BotBudgetStore | None:
    """Return a budget store beside the conversation metadata, or ``None``."""
    location = getattr(conversation_store, "storage_location", None)
    if not isinstance(location, str) or not location:
        return None
    try:
        return BotBudgetStore(location)
    except Exception:
        _logger.warning("Bot budget storage is unavailable", exc_info=True)
        return None


class BotBudgetService:
    """Coordinates bot config (preferences) with the budget ledger store."""

    def __init__(self, bot_store: BotStore, budget_store: BotBudgetStore) -> None:
        self.bot_store = bot_store
        self.budget_store = budget_store

    def _require_bot(self, user_id: str | None, bot_id: str) -> BotRecord:
        bot = self.bot_store.get_bot(user_id, bot_id)
        if bot is None:
            raise OmnigentError(f"Bot {bot_id!r} not found", code=ErrorCode.NOT_FOUND)
        return bot

    def get_config(self, user_id: str | None, bot_id: str) -> tuple[BotRecord, BotBudgetConfig]:
        bot = self._require_bot(user_id, bot_id)
        return bot, bot.budget

    def update_config(
        self, user_id: str | None, bot_id: str, config: BotBudgetConfig
    ) -> BotBudgetConfig:
        bot = self._require_bot(user_id, bot_id)
        updated = self.bot_store.update_bot(user_id, bot.id, budget=config)
        return updated.budget

    def check(
        self,
        user_id: str | None,
        bot_id: str,
        *,
        task_id: str | None = None,
        estimated_cost_usd: float | None = None,
        estimated_tokens: int | None = None,
        current_model: str | None = None,
        harness: str | None = None,
        candidate_models: list[str] | None = None,
        now: int | None = None,
    ) -> BotBudgetDecision:
        _bot, config = self.get_config(user_id, bot_id)
        cost, tokens = resolve_dispatch_estimates(config, estimated_cost_usd, estimated_tokens)
        return self.budget_store.check_budget(
            user_id,
            bot_id=bot_id,
            config=config,
            task_id=task_id,
            estimated_cost_usd=cost,
            estimated_tokens=tokens,
            now=now,
            current_model=current_model,
            harness=harness,
            candidate_models=candidate_models,
        )

    def reserve(
        self,
        user_id: str | None,
        bot_id: str,
        *,
        task_id: str | None = None,
        session_id: str | None = None,
        parent_run_id: str | None = None,
        provider_request_id: str | None = None,
        estimated_cost_usd: float | None = None,
        estimated_tokens: int | None = None,
        ttl_seconds: int | None = None,
        current_model: str | None = None,
        harness: str | None = None,
        candidate_models: list[str] | None = None,
        now: int | None = None,
    ) -> BotBudgetDecision:
        _bot, config = self.get_config(user_id, bot_id)
        cost, tokens = resolve_dispatch_estimates(config, estimated_cost_usd, estimated_tokens)
        kwargs: dict[str, Any] = {}
        if ttl_seconds is not None:
            kwargs["ttl_seconds"] = ttl_seconds
        return self.budget_store.reserve_budget(
            user_id,
            bot_id=bot_id,
            config=config,
            task_id=task_id,
            session_id=session_id,
            parent_run_id=parent_run_id,
            provider_request_id=provider_request_id,
            estimated_cost_usd=cost,
            estimated_tokens=tokens,
            current_model=current_model,
            harness=harness,
            candidate_models=candidate_models,
            now=now,
            **kwargs,
        )

    def record_usage(
        self,
        user_id: str | None,
        *,
        bot_id: str | None,
        cost_usd: float | None,
        tokens: int | None,
        value_kind: str | None = None,
        session_id: str | None = None,
        task_id: str | None = None,
        parent_run_id: str | None = None,
        provider_request_id: str | None = None,
        reservation_id: str | None = None,
        occurred_at: int | None = None,
        now: int | None = None,
    ) -> UsageRecordResult:
        config: BotBudgetConfig | None = None
        if bot_id is not None:
            bot = self.bot_store.get_bot_readonly(user_id, bot_id)
            if bot is not None:
                config = bot.budget
        return self.budget_store.record_usage(
            user_id,
            bot_id=bot_id,
            cost_usd=cost_usd,
            tokens=tokens,
            value_kind=value_kind,
            session_id=session_id,
            task_id=task_id,
            parent_run_id=parent_run_id,
            provider_request_id=provider_request_id,
            reservation_id=reservation_id,
            occurred_at=occurred_at,
            budget=config,
            now=now,
        )

    def reconcile(
        self,
        user_id: str | None,
        reservation_id: str,
        *,
        actual_cost_usd: float | None = None,
        actual_tokens: int | None = None,
        value_kind: str | None = None,
        provider_request_id: str | None = None,
        failed: bool = False,
        now: int | None = None,
    ) -> UsageRecordResult:
        reservation = self.budget_store.get_reservation(user_id, reservation_id)
        if reservation is None:
            raise OmnigentError(
                f"Budget reservation {reservation_id!r} not found",
                code=ErrorCode.NOT_FOUND,
            )
        bot = self.bot_store.get_bot_readonly(user_id, reservation.bot_id)
        config = bot.budget if bot is not None else BotBudgetConfig()
        return self.budget_store.reconcile_reservation(
            user_id,
            reservation_id,
            actual_cost_usd=actual_cost_usd,
            actual_tokens=actual_tokens,
            value_kind=value_kind,
            provider_request_id=provider_request_id,
            failed=failed,
            budget=config,
            now=now,
        )

    def release(
        self, user_id: str | None, reservation_id: str, *, now: int | None = None
    ) -> UsageRecordResult:
        return self.reconcile(user_id, reservation_id, failed=True, now=now)

    def cancel(
        self,
        user_id: str | None,
        reservation_id: str,
        *,
        actual_cost_usd: float | None = None,
        actual_tokens: int | None = None,
        value_kind: str | None = None,
        provider_request_id: str | None = None,
        now: int | None = None,
    ) -> UsageRecordResult:
        failed = not actual_cost_usd and not actual_tokens
        return self.reconcile(
            user_id,
            reservation_id,
            actual_cost_usd=actual_cost_usd,
            actual_tokens=actual_tokens,
            value_kind=value_kind,
            provider_request_id=provider_request_id,
            failed=failed,
            now=now,
        )

    def create_override(
        self,
        user_id: str | None,
        bot_id: str,
        *,
        daily_cost_limit_usd: float | None = None,
        daily_token_limit: int | None = None,
        task_id: str | None = None,
        reason: str = "",
        expires_at: int | None = None,
        now: int | None = None,
    ) -> BotBudgetOverrideRecord:
        bot = self._require_bot(user_id, bot_id)
        return self.budget_store.create_override(
            user_id,
            bot_id=bot.id,
            daily_cost_limit_usd=daily_cost_limit_usd,
            daily_token_limit=daily_token_limit,
            task_id=task_id,
            reason=reason,
            expires_at=expires_at,
            now=now,
        )

    def delete_override(self, user_id: str | None, bot_id: str, override_id: str) -> bool:
        bot = self._require_bot(user_id, bot_id)
        return self.budget_store.delete_override(user_id, bot.id, override_id)

    def list_overrides(
        self, user_id: str | None, bot_id: str, *, include_expired: bool = True
    ) -> list[BotBudgetOverrideRecord]:
        bot = self._require_bot(user_id, bot_id)
        return self.budget_store.list_overrides(user_id, bot.id, include_expired=include_expired)

    def status(
        self,
        user_id: str | None,
        bot_id: str,
        *,
        task_id: str | None = None,
        now: int | None = None,
    ) -> BotBudgetStatus:
        bot = self._require_bot(user_id, bot_id)
        return self.budget_store.get_bot_status(
            user_id,
            bot_id=bot.id,
            name=bot.name,
            slug=bot.slug,
            config=bot.budget,
            task_id=task_id,
            now=now,
        )

    def dashboard(self, user_id: str | None, *, now: int | None = None) -> list[BotBudgetStatus]:
        bots = self.bot_store.list_bots(user_id)
        return [
            self.budget_store.get_bot_status(
                user_id,
                bot_id=bot.id,
                name=bot.name,
                slug=bot.slug,
                config=bot.budget,
                now=now,
            )
            for bot in bots
        ]


def resolve_dispatch_estimates(
    config: BotBudgetConfig,
    estimated_cost_usd: float | None,
    estimated_tokens: int | None,
) -> tuple[float, int]:
    """Use caller estimates, or a safe server-side bound under enforcement."""
    if config.mode == "enforce" and config.daily_cost_limit_usd is not None:
        cost = (
            float(estimated_cost_usd)
            if estimated_cost_usd is not None and estimated_cost_usd > 0
            else DEFAULT_DISPATCH_ESTIMATE_COST_USD
        )
    else:
        cost = float(estimated_cost_usd or 0.0)
    if config.mode == "enforce" and config.daily_token_limit is not None:
        tokens = (
            int(estimated_tokens)
            if estimated_tokens is not None and estimated_tokens > 0
            else DEFAULT_DISPATCH_ESTIMATE_TOKENS
        )
    else:
        tokens = int(estimated_tokens or 0)
    return cost, tokens


def _unavailable_decision(*, bot_id: str, task_id: str | None, reason: str) -> BotBudgetDecision:
    return BotBudgetDecision(
        status="paused",
        allowed=False,
        mode="enforce",
        report_only=False,
        would_block=True,
        reason=reason,
        limit_reasons=["budget_unavailable"],
        bot_id=bot_id,
        task_id=task_id,
    )


def _resolve_owner_user_id(
    conversation_store: Any, conv: Any, root: Any | None = None
) -> str | None:
    owner = conversation_store.get_session_owner_authority(conv.id)
    if owner is None:
        root_id = getattr(conv, "root_conversation_id", None)
        if root_id and root_id != conv.id:
            owner = conversation_store.get_session_owner_authority(root_id)
    if owner is None and root is not None:
        root_owner = conversation_store.get_session_owner_authority(root.id)
        if root_owner is not None:
            owner = root_owner
    return owner.user_id if owner is not None else None


def resolve_session_budget_scope(
    conversation_store: Any, conv: Any
) -> tuple[str | None, str | None, str | None, str | None] | None:
    """Resolve ``(owner_user_id, bot_id, task_id, parent_run_id)`` for a session.

    Sub-agent sessions inherit bot/task labels from their root. Sessions with
    neither a bot nor a task label are ordinary chats and return ``None`` --
    they are never silently charged to the primary bot.
    """
    labels = getattr(conv, "labels", None) or {}
    bot_id = labels.get(BOT_ID_LABEL_KEY)
    task_id = labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY)
    root = None
    if not bot_id:
        root_id = getattr(conv, "root_conversation_id", None)
        if not root_id or root_id == conv.id:
            if not task_id:
                return None
        else:
            try:
                root = conversation_store.get_conversation(root_id)
            except Exception as exc:
                _logger.warning(
                    "Could not resolve root budget labels for session %s",
                    getattr(conv, "id", None),
                    exc_info=True,
                )
                raise OmnigentError(
                    "Bot budget attribution is unavailable; dispatch blocked.",
                    code=ErrorCode.BUDGET_EXCEEDED,
                ) from exc
            if root is not None:
                root_labels = getattr(root, "labels", None) or {}
                bot_id = root_labels.get(BOT_ID_LABEL_KEY)
                task_id = task_id or root_labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY)
            if not bot_id and not task_id:
                return None
    user_id = _resolve_owner_user_id(conversation_store, conv, root)
    parent_run_id = getattr(conv, "parent_conversation_id", None) or getattr(
        conv, "root_conversation_id", None
    )
    return user_id, bot_id, task_id, parent_run_id


def record_conversation_usage(
    conversation_store: Any,
    conv: Any,
    *,
    cost_usd: float | None,
    tokens: int | None,
    value_kind: str | None = None,
    provider_request_id: str | None = None,
    occurred_at: int | None = None,
) -> UsageRecordResult | None:
    """Record bot/task-attributed usage from a session usage write path.

    Ordinary sessions with neither a bot label nor a scheduled-task origin are
    left untouched. Scheduled-task sessions keep ``bot_id=None`` so unrelated
    automations are never charged to Jarvis. Failures are logged and swallowed
    so metering can never break usage persistence.
    """
    if conv is None or not bot_budgets_enabled():
        return None
    if cost_usd is None and tokens is None:
        return None
    try:
        scope = resolve_session_budget_scope(conversation_store, conv)
        if scope is None:
            return None
        user_id, bot_id, task_id, parent_run_id = scope
        budget_store = open_bot_budget_store(conversation_store)
        if budget_store is None:
            return None
        config: BotBudgetConfig | None = None
        if bot_id is not None:
            bot_store = open_bot_store(conversation_store)
            if bot_store is not None:
                bot = bot_store.get_bot_readonly(user_id, bot_id)
                if bot is not None:
                    config = bot.budget
        return budget_store.record_usage(
            user_id,
            bot_id=bot_id,
            cost_usd=cost_usd,
            tokens=tokens,
            value_kind=value_kind,
            session_id=conv.id,
            task_id=task_id,
            parent_run_id=parent_run_id,
            provider_request_id=provider_request_id,
            occurred_at=occurred_at,
            budget=config,
        )
    except Exception:
        _logger.warning(
            "Failed to record bot budget usage for session %s",
            getattr(conv, "id", None),
            exc_info=True,
        )
        return None


def guard_session_dispatch_budget(
    conversation_store: Any,
    conv: Any,
    *,
    estimated_cost_usd: float | None = None,
    estimated_tokens: int | None = None,
    provider_request_id: str | None = None,
    current_model: str | None = None,
    harness: str | None = None,
    candidate_models: list[str] | None = None,
) -> str | None:
    """Check/reserve the session's bot budget before dispatching a turn.

    Returns the reservation id when a hold was created, ``None`` when the
    session has no bot budget, and raises ``BUDGET_EXCEEDED`` when dispatch
    must pause or suggest an allowed cheaper model. Enforced bots fail closed
    on storage/check failures; report-only bots keep dispatching.
    """
    if not bot_budgets_enabled():
        return None
    scope = resolve_session_budget_scope(conversation_store, conv)
    if scope is None:
        return None
    user_id, bot_id, task_id, parent_run_id = scope
    if not bot_id:
        return None
    decision = dispatch_budget_check(
        conversation_store,
        user_id=user_id,
        bot_id=bot_id,
        session_id=getattr(conv, "id", None),
        task_id=task_id,
        parent_run_id=parent_run_id,
        estimated_cost_usd=estimated_cost_usd,
        estimated_tokens=estimated_tokens,
        provider_request_id=provider_request_id,
        current_model=current_model,
        harness=harness,
        candidate_models=candidate_models,
    )
    if decision is None:
        return None
    if not decision.allowed:
        raise OmnigentError(format_budget_block_message(decision), code=ErrorCode.BUDGET_EXCEEDED)
    return decision.reservation_id


def release_dispatch_reservation(
    conversation_store: Any, user_id: str | None, reservation_id: str | None
) -> None:
    """Release a dispatch hold when forwarding never accepted the input."""
    if not reservation_id:
        return
    try:
        store = open_bot_budget_store(conversation_store)
        if store is not None:
            store.release_reservation(user_id, reservation_id)
    except Exception:
        _logger.warning(
            "Failed to release bot budget reservation %s", reservation_id, exc_info=True
        )


def complete_budget_reservations_for_session(
    conversation_store: Any,
    session_id: str,
    *,
    conv: Any | None = None,
    failed: bool = False,
    now: int | None = None,
) -> int:
    """Release the remaining dispatch hold once a turn completes."""
    if not bot_budgets_enabled():
        return 0
    try:
        budget_store = open_bot_budget_store(conversation_store)
        if budget_store is None:
            return 0
        if conv is None:
            conv = conversation_store.get_conversation(session_id)
        if conv is None:
            return 0
        scope = resolve_session_budget_scope(conversation_store, conv)
        if scope is None:
            return 0
        user_id, bot_id, _task_id, _parent = scope
        if not bot_id:
            return 0
        return budget_store.complete_session_reservations(
            user_id, session_id, failed=failed, now=now
        )
    except Exception:
        _logger.warning(
            "Failed to complete bot budget reservations for session %s",
            session_id,
            exc_info=True,
        )
        return 0


def check_bot_budget(
    conversation_store: Any,
    *,
    user_id: str | None,
    bot_id: str,
    task_id: str | None = None,
    estimated_cost_usd: float | None = None,
    estimated_tokens: int | None = None,
    current_model: str | None = None,
    harness: str | None = None,
    candidate_models: list[str] | None = None,
) -> BotBudgetDecision:
    """Read-only per-user bot/task budget check for routing and swarm callers.

    Raises ``NOT_FOUND`` when *bot_id* does not exist for this user; a missing
    budget store fails closed with ``INTERNAL_ERROR`` rather than silently
    allowing unlimited spend.
    """
    bot_store = open_bot_store(conversation_store)
    budget_store = open_bot_budget_store(conversation_store)
    if bot_store is None or budget_store is None:
        raise OmnigentError(
            "Bot budget storage is unavailable", code=ErrorCode.STORAGE_UNAVAILABLE
        )
    return BotBudgetService(bot_store, budget_store).check(
        user_id,
        bot_id,
        task_id=task_id,
        estimated_cost_usd=estimated_cost_usd,
        estimated_tokens=estimated_tokens,
        current_model=current_model,
        harness=harness,
        candidate_models=candidate_models,
    )


def dispatch_budget_check(
    conversation_store: Any,
    *,
    user_id: str | None,
    bot_id: str,
    session_id: str | None,
    task_id: str | None = None,
    parent_run_id: str | None = None,
    estimated_cost_usd: float | None = None,
    estimated_tokens: int | None = None,
    provider_request_id: str | None = None,
    current_model: str | None = None,
    harness: str | None = None,
    candidate_models: list[str] | None = None,
) -> BotBudgetDecision | None:
    """Check (and reserve when a ceiling exists) before dispatching work.

    Returns ``None`` when the feature is off or the bot has no budget config.
    Enforced bots fail closed on a storage/check failure; report-only bots keep
    their non-blocking behavior and return ``None`` on failure.
    """
    if not bot_budgets_enabled() or not bot_id:
        return None
    try:
        bot_store = open_bot_store(conversation_store)
        if bot_store is None:
            raise RuntimeError("bot store unavailable")
        bot = bot_store.get_bot_readonly(user_id, bot_id)
    except Exception:
        _logger.warning(
            "Bot budget config lookup failed for bot %s; dispatch blocked",
            bot_id,
            exc_info=True,
        )
        return _unavailable_decision(
            bot_id=bot_id,
            task_id=task_id,
            reason="Bot budget storage is unavailable; dispatch blocked.",
        )
    if bot is None:
        return None
    config = bot.budget
    effective_model = current_model or bot.default_model
    effective_harness = harness or bot.default_harness
    try:
        budget_store = open_bot_budget_store(conversation_store)
        if budget_store is None:
            raise RuntimeError("budget store unavailable")
        cost, tokens = resolve_dispatch_estimates(config, estimated_cost_usd, estimated_tokens)
        if not config.has_ceiling():
            return budget_store.check_budget(
                user_id,
                bot_id=bot_id,
                config=config,
                task_id=task_id,
                estimated_cost_usd=cost,
                estimated_tokens=tokens,
                current_model=effective_model,
                harness=effective_harness,
                candidate_models=candidate_models,
            )
        return budget_store.reserve_budget(
            user_id,
            bot_id=bot_id,
            config=config,
            task_id=task_id,
            session_id=session_id,
            parent_run_id=parent_run_id,
            provider_request_id=provider_request_id,
            estimated_cost_usd=cost,
            estimated_tokens=tokens,
            current_model=effective_model,
            harness=effective_harness,
            candidate_models=candidate_models,
        )
    except Exception:
        if config.mode == "enforce":
            _logger.warning(
                "Bot budget check failed for enforced bot %s; dispatch blocked",
                bot_id,
                exc_info=True,
            )
            return _unavailable_decision(
                bot_id=bot_id,
                task_id=task_id,
                reason=(
                    "Bot budget check failed; dispatch blocked while enforcement is configured."
                ),
            )
        _logger.warning(
            "Bot budget check failed for report-only bot %s; allowing dispatch",
            bot_id,
            exc_info=True,
        )
        return None


def format_budget_block_message(decision: BotBudgetDecision) -> str:
    """Build the user-facing pause/suggest message for dispatch callers."""
    base = decision.reason or "Bot budget limit reached."
    if decision.suggested_model:
        return f"{base} Suggested model: {decision.suggested_model}."
    return base


__all__ = [
    "DEFAULT_DISPATCH_ESTIMATE_COST_USD",
    "DEFAULT_DISPATCH_ESTIMATE_TOKENS",
    "BotBudgetService",
    "bot_budgets_enabled",
    "check_bot_budget",
    "complete_budget_reservations_for_session",
    "dispatch_budget_check",
    "format_budget_block_message",
    "guard_session_dispatch_budget",
    "open_bot_budget_store",
    "record_conversation_usage",
    "release_dispatch_reservation",
    "resolve_dispatch_estimates",
    "resolve_session_budget_scope",
]
