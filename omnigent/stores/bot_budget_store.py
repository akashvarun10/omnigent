"""SQL store for bot budgets: ledger, reservations, warnings, overrides."""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from omnigent.bot_budgets import (
    DEFAULT_RESERVATION_TTL_SECONDS,
    apply_active_override,
    crossed_warning_thresholds,
    local_day_key,
    normalize_budget_user,
    resolve_period,
    suggest_cheaper_model,
)
from omnigent.db.account_authority import require_active_account
from omnigent.db.db_models import (
    SqlBotBudgetOverride,
    SqlBotBudgetReservation,
    SqlBotBudgetWarning,
    SqlBotUsageLedger,
    SqlPreference,
    current_workspace_id,
)
from omnigent.db.preference_rows import insert_preference_row_if_missing
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)
from omnigent.entities.bot_budget import (
    BotBudgetConfig,
    BotBudgetDecision,
    BotBudgetOverrideRecord,
    BotBudgetReservationRecord,
    BotBudgetStatus,
    BotBudgetWarningRecord,
    BotUsageLedgerEntry,
    BudgetTaskBreakdown,
    BudgetValueKind,
    BudgetValueTotals,
)
from omnigent.errors import ErrorCode, OmnigentError

_BUDGET_LOCK_KEY = "bot_budgets.v1.lock"


@dataclass(frozen=True)
class UsageRecordResult:
    """Result of recording usage or reconciling a reservation."""

    entry: BotUsageLedgerEntry | None
    deduplicated: bool
    warnings: list[BotBudgetWarningRecord]
    reservation: BotBudgetReservationRecord | None = None
    released: bool = False


def _pref_uid(user_id: str | None) -> str:
    return normalize_budget_user(user_id)


def _lock_user(session: Session, raw_user_id: str | None, pref_uid: str) -> None:
    """Serialize all budget mutations for one user across workers/dialects."""
    require_active_account(session, raw_user_id)
    insert_preference_row_if_missing(session, user_id=pref_uid, key=_BUDGET_LOCK_KEY, value="{}")
    session.get(
        SqlPreference,
        (current_workspace_id(), pref_uid, _BUDGET_LOCK_KEY),
        with_for_update=True,
    )


def _validate_nonnegative(value: float | None, label: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise OmnigentError(f"{label} must be a number", code=ErrorCode.INVALID_INPUT)
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise OmnigentError(f"{label} must be finite and >= 0", code=ErrorCode.INVALID_INPUT)
    return result


def _validate_nonnegative_int(value: int | None, label: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise OmnigentError(f"{label} must be an integer >= 0", code=ErrorCode.INVALID_INPUT)
    return value


def _validate_value_kind(value: str | None) -> BudgetValueKind:
    if value is None:
        return "estimated"
    if value not in ("billed", "estimated", "unknown"):
        raise OmnigentError(
            f"value_kind must be billed, estimated, or unknown, got {value!r}",
            code=ErrorCode.INVALID_INPUT,
        )
    return value  # type: ignore[return-value]


def _ledger_entity(row: SqlBotUsageLedger) -> BotUsageLedgerEntry:
    return BotUsageLedgerEntry(
        id=row.id,
        user_id=row.user_id,
        bot_id=row.bot_id,
        session_id=row.session_id,
        task_id=row.task_id,
        parent_run_id=row.parent_run_id,
        provider_request_id=row.provider_request_id,
        reservation_id=row.reservation_id,
        cost_usd=row.cost_usd,
        tokens=row.tokens,
        value_kind=row.value_kind,  # type: ignore[arg-type]
        day_key=row.day_key,
        timezone=row.timezone,
        created_at=row.created_at,
    )


def _reservation_entity(row: SqlBotBudgetReservation) -> BotBudgetReservationRecord:
    return BotBudgetReservationRecord(
        id=row.id,
        user_id=row.user_id,
        bot_id=row.bot_id,
        session_id=row.session_id,
        task_id=row.task_id,
        parent_run_id=row.parent_run_id,
        provider_request_id=row.provider_request_id,
        estimated_cost_usd=row.estimated_cost_usd,
        estimated_tokens=row.estimated_tokens,
        status=row.status,  # type: ignore[arg-type]
        actual_cost_usd=row.actual_cost_usd,
        actual_tokens=row.actual_tokens,
        value_kind=row.value_kind,  # type: ignore[arg-type]
        day_key=row.day_key,
        timezone=row.timezone,
        created_at=row.created_at,
        expires_at=row.expires_at,
        updated_at=row.updated_at,
    )


def _warning_entity(row: SqlBotBudgetWarning) -> BotBudgetWarningRecord:
    return BotBudgetWarningRecord(
        id=row.id,
        bot_id=row.bot_id,
        task_id=row.task_id,
        day_key=row.day_key,
        metric=row.metric,  # type: ignore[arg-type]
        threshold_value=row.threshold_value,
        observed_value=row.observed_value,
        resets_at=row.resets_at,
        created_at=row.created_at,
    )


def _override_entity(row: SqlBotBudgetOverride) -> BotBudgetOverrideRecord:
    return BotBudgetOverrideRecord(
        id=row.id,
        bot_id=row.bot_id,
        task_id=row.task_id,
        daily_cost_limit_usd=row.daily_cost_limit_usd,
        daily_token_limit=row.daily_token_limit,
        reason=row.reason,
        created_at=row.created_at,
        expires_at=row.expires_at,
    )


def _totals_from_rows(rows: list[SqlBotUsageLedger]) -> BudgetValueTotals:
    totals = BudgetValueTotals(entry_count=len(rows))
    for row in rows:
        if row.cost_usd is not None and row.value_kind == "billed":
            totals.billed_cost_usd += row.cost_usd
        elif row.cost_usd is not None and row.value_kind == "estimated":
            totals.estimated_cost_usd += row.cost_usd
        else:
            totals.unknown_cost_count += 1
        if row.tokens is None:
            totals.unknown_token_count += 1
        elif row.value_kind == "billed":
            totals.billed_tokens += row.tokens
        elif row.value_kind == "estimated":
            totals.estimated_tokens += row.tokens
        else:
            totals.unknown_tokens += row.tokens
            totals.unknown_token_count += 1
    return totals


def _task_breakdown(rows: list[SqlBotUsageLedger]) -> list[BudgetTaskBreakdown]:
    buckets: dict[str | None, BudgetTaskBreakdown] = {}
    for row in rows:
        bucket = buckets.get(row.task_id)
        if bucket is None:
            bucket = BudgetTaskBreakdown(task_id=row.task_id)
            buckets[row.task_id] = bucket
        bucket.entry_count += 1
        if row.cost_usd is not None and row.value_kind == "billed":
            bucket.billed_cost_usd += row.cost_usd
            bucket.cost_usd += row.cost_usd
        elif row.cost_usd is not None and row.value_kind == "estimated":
            bucket.estimated_cost_usd += row.cost_usd
            bucket.cost_usd += row.cost_usd
        else:
            bucket.unknown_cost_count += 1
        if row.tokens is not None:
            bucket.tokens += row.tokens
    return sorted(
        buckets.values(),
        key=lambda item: (-item.cost_usd, -item.tokens, item.task_id or ""),
    )


def _period_ledger_rows(
    session: Session,
    pref_uid: str,
    bot_id: str,
    starts_at: int,
    ends_at: int,
) -> list[SqlBotUsageLedger]:
    return list(
        session.scalars(
            select(SqlBotUsageLedger).where(
                SqlBotUsageLedger.workspace_id == current_workspace_id(),
                SqlBotUsageLedger.user_id == pref_uid,
                SqlBotUsageLedger.bot_id == bot_id,
                SqlBotUsageLedger.created_at >= starts_at,
                SqlBotUsageLedger.created_at < ends_at,
            )
        ).all()
    )


def _active_reservations(
    session: Session,
    pref_uid: str,
    bot_id: str,
    now: int,
    *,
    expire_old: bool,
) -> list[SqlBotBudgetReservation]:
    if expire_old:
        session.execute(
            update(SqlBotBudgetReservation)
            .where(
                SqlBotBudgetReservation.workspace_id == current_workspace_id(),
                SqlBotBudgetReservation.user_id == pref_uid,
                SqlBotBudgetReservation.status == "reserved",
                SqlBotBudgetReservation.expires_at <= now,
            )
            .values(status="expired", updated_at=now)
        )
    return list(
        session.scalars(
            select(SqlBotBudgetReservation).where(
                SqlBotBudgetReservation.workspace_id == current_workspace_id(),
                SqlBotBudgetReservation.user_id == pref_uid,
                SqlBotBudgetReservation.bot_id == bot_id,
                SqlBotBudgetReservation.status == "reserved",
                SqlBotBudgetReservation.expires_at > now,
            )
        ).all()
    )


def _overrides(session: Session, pref_uid: str, bot_id: str) -> list[BotBudgetOverrideRecord]:
    rows = session.scalars(
        select(SqlBotBudgetOverride).where(
            SqlBotBudgetOverride.workspace_id == current_workspace_id(),
            SqlBotBudgetOverride.user_id == pref_uid,
            SqlBotBudgetOverride.bot_id == bot_id,
        )
    ).all()
    return [_override_entity(row) for row in rows]


def _persist_warnings(
    session: Session,
    *,
    pref_uid: str,
    bot_id: str,
    task_id: str | None,
    config: BotBudgetConfig,
    totals: BudgetValueTotals,
    day_key: str,
    resets_at: int,
    now: int,
) -> list[BotBudgetWarningRecord]:
    records: list[BotBudgetWarningRecord] = []
    for metric, threshold, observed in crossed_warning_thresholds(
        cost_usd=totals.cost_usd, tokens=totals.tokens, config=config
    ):
        dedupe_key = f"{bot_id}:{day_key}:{metric}:{threshold:.8f}"
        existing = session.scalar(
            select(SqlBotBudgetWarning).where(
                SqlBotBudgetWarning.workspace_id == current_workspace_id(),
                SqlBotBudgetWarning.user_id == pref_uid,
                SqlBotBudgetWarning.dedupe_key == dedupe_key,
            )
        )
        if existing is not None:
            records.append(_warning_entity(existing))
            continue
        row = SqlBotBudgetWarning(
            workspace_id=current_workspace_id(),
            id=uuid.uuid4().hex,
            user_id=pref_uid,
            bot_id=bot_id,
            task_id=task_id,
            day_key=day_key,
            metric=metric,
            threshold_value=threshold,
            observed_value=observed,
            resets_at=resets_at,
            dedupe_key=dedupe_key,
            created_at=now,
        )
        session.add(row)
        records.append(_warning_entity(row))
    return records


def _day_warnings(
    session: Session, pref_uid: str, bot_id: str, day_key: str
) -> list[BotBudgetWarningRecord]:
    rows = session.scalars(
        select(SqlBotBudgetWarning)
        .where(
            SqlBotBudgetWarning.workspace_id == current_workspace_id(),
            SqlBotBudgetWarning.user_id == pref_uid,
            SqlBotBudgetWarning.bot_id == bot_id,
            SqlBotBudgetWarning.day_key == day_key,
        )
        .order_by(SqlBotBudgetWarning.created_at, SqlBotBudgetWarning.id)
    ).all()
    return [_warning_entity(row) for row in rows]


def _decision(
    *,
    config: BotBudgetConfig,
    bot_id: str | None,
    task_id: str | None,
    day_key: str,
    resets_at: int,
    totals: BudgetValueTotals,
    reserved_cost_usd: float,
    reserved_tokens: int,
    estimate_cost_usd: float = 0.0,
    estimate_tokens: int = 0,
    warnings: list[BotBudgetWarningRecord] | None = None,
    current_model: str | None = None,
    harness: str | None = None,
    candidate_models: list[str] | None = None,
) -> BotBudgetDecision:
    projected_cost = totals.cost_usd + reserved_cost_usd + estimate_cost_usd
    projected_tokens = totals.tokens + reserved_tokens + estimate_tokens
    limit_reasons: list[str] = []
    if config.daily_cost_limit_usd is not None and projected_cost >= config.daily_cost_limit_usd:
        limit_reasons.append("daily_cost_limit")
    if config.daily_token_limit is not None and projected_tokens >= config.daily_token_limit:
        limit_reasons.append("daily_token_limit")
    if config.daily_cost_limit_usd is not None and totals.unknown_cost_count > 0:
        limit_reasons.append("unknown_pricing")
    over_limit = bool(limit_reasons)

    threshold_crossed = bool(
        crossed_warning_thresholds(cost_usd=projected_cost, tokens=projected_tokens, config=config)
    )
    suggested_model: str | None = None
    allowed = True
    would_block = over_limit
    status = "warning" if threshold_crossed else "allowed"
    reason = ""
    if over_limit:
        mode = config.mode
        if mode == "enforce":
            allowed = False
            if "unknown_pricing" in limit_reasons:
                status = "paused"
                reason = (
                    "Budget cannot be enforced because some usage today has unknown "
                    "pricing. Resolve pricing or record an override before dispatching."
                )
            else:
                suggested_model = suggest_cheaper_model(
                    current_model=current_model,
                    harness=harness,
                    fallback=config.fallback,
                    candidate_models=candidate_models,
                )
                if suggested_model is not None:
                    status = "suggest_cheaper"
                    reason = (
                        "Daily bot budget reached. Apply the allowed cheaper model "
                        f"{suggested_model!r} on the active harness, or wait for reset."
                    )
                else:
                    status = "paused"
                    reason = (
                        "Daily bot budget reached. Dispatch is paused until reset or override."
                    )
        else:
            status = "warning"
            reason = "Daily bot budget exceeded (report-only; no dispatch was blocked)."
    elif threshold_crossed:
        status = "warning"
        reason = "Daily bot spend crossed a warning threshold."

    remaining_cost = (
        max(0.0, config.daily_cost_limit_usd - projected_cost)
        if config.daily_cost_limit_usd is not None
        else None
    )
    remaining_tokens = (
        max(0, config.daily_token_limit - projected_tokens)
        if config.daily_token_limit is not None
        else None
    )
    return BotBudgetDecision(
        status=status,  # type: ignore[arg-type]
        allowed=allowed,
        mode=config.mode,
        report_only=config.mode == "report_only",
        would_block=would_block,
        reason=reason,
        limit_reasons=limit_reasons,
        bot_id=bot_id,
        task_id=task_id,
        period_day=day_key,
        reset_timezone=config.reset_timezone,
        resets_at=resets_at,
        daily_cost_limit_usd=config.daily_cost_limit_usd,
        daily_token_limit=config.daily_token_limit,
        daily_cost_usd=totals.cost_usd,
        daily_tokens=totals.tokens,
        reserved_cost_usd=reserved_cost_usd,
        reserved_tokens=reserved_tokens,
        projected_cost_usd=projected_cost,
        projected_tokens=projected_tokens,
        remaining_cost_usd=remaining_cost,
        remaining_tokens=remaining_tokens,
        value_totals=totals,
        warnings=warnings or [],
        suggested_model=suggested_model,
        fallback_action=config.fallback.action,
    )


class BotBudgetStore:
    """Persist bot usage receipts, reservations, warnings, and overrides."""

    def __init__(self, storage_location: str) -> None:
        self.storage_location = storage_location
        self._engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.bot_budget_store"
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.bot_budget_store", immediate=True
        )

    def check_budget(
        self,
        user_id: str | None,
        *,
        bot_id: str,
        config: BotBudgetConfig,
        task_id: str | None = None,
        estimated_cost_usd: float = 0.0,
        estimated_tokens: int = 0,
        now: int | None = None,
        current_model: str | None = None,
        harness: str | None = None,
        candidate_models: list[str] | None = None,
    ) -> BotBudgetDecision:
        """Read-only budget check; creates no reservation and writes nothing."""
        pref_uid = _pref_uid(user_id)
        now = now_epoch() if now is None else now
        est_cost = _validate_nonnegative(estimated_cost_usd, "estimated_cost_usd") or 0.0
        est_tokens = _validate_nonnegative_int(estimated_tokens, "estimated_tokens") or 0
        period = resolve_period(now, config.reset_timezone)
        with self._session("check_budget") as session:
            overrides = _overrides(session, pref_uid, bot_id)
            effective = apply_active_override(config, overrides, task_id=task_id, now=now)
            rows = _period_ledger_rows(session, pref_uid, bot_id, period.starts_at, period.ends_at)
            totals = _totals_from_rows(rows)
            active = _active_reservations(session, pref_uid, bot_id, now, expire_old=False)
            reserved_cost = sum(row.estimated_cost_usd for row in active)
            reserved_tokens = sum(row.estimated_tokens for row in active)
            warnings = _day_warnings(session, pref_uid, bot_id, period.day_key)
        return _decision(
            config=effective.config,
            bot_id=bot_id,
            task_id=task_id,
            day_key=period.day_key,
            resets_at=period.ends_at,
            totals=totals,
            reserved_cost_usd=reserved_cost,
            reserved_tokens=reserved_tokens,
            estimate_cost_usd=est_cost,
            estimate_tokens=est_tokens,
            warnings=warnings,
            current_model=current_model,
            harness=harness,
            candidate_models=candidate_models,
        )

    def reserve_budget(
        self,
        user_id: str | None,
        *,
        bot_id: str,
        config: BotBudgetConfig,
        task_id: str | None = None,
        session_id: str | None = None,
        parent_run_id: str | None = None,
        provider_request_id: str | None = None,
        estimated_cost_usd: float = 0.0,
        estimated_tokens: int = 0,
        now: int | None = None,
        ttl_seconds: int = DEFAULT_RESERVATION_TTL_SECONDS,
        current_model: str | None = None,
        harness: str | None = None,
        candidate_models: list[str] | None = None,
    ) -> BotBudgetDecision:
        """Atomically check and hold estimated budget before dispatch.

        Serialized across concurrent child jobs by the user's budget lock (or
        SQLite's ``BEGIN IMMEDIATE``). A blocked decision creates no hold.
        """
        pref_uid = _pref_uid(user_id)
        now = now_epoch() if now is None else now
        est_cost = _validate_nonnegative(estimated_cost_usd, "estimated_cost_usd") or 0.0
        est_tokens = _validate_nonnegative_int(estimated_tokens, "estimated_tokens") or 0
        if ttl_seconds <= 0:
            raise OmnigentError("ttl_seconds must be > 0", code=ErrorCode.INVALID_INPUT)

        def write(session: Session) -> BotBudgetDecision:
            _lock_user(session, user_id, pref_uid)
            overrides = _overrides(session, pref_uid, bot_id)
            effective = apply_active_override(config, overrides, task_id=task_id, now=now)
            period = resolve_period(now, effective.config.reset_timezone)

            if provider_request_id:
                existing_entry = session.scalar(
                    select(SqlBotUsageLedger).where(
                        SqlBotUsageLedger.workspace_id == current_workspace_id(),
                        SqlBotUsageLedger.user_id == pref_uid,
                        SqlBotUsageLedger.provider_request_id == provider_request_id,
                    )
                )
                if existing_entry is not None:
                    decision = self._decision_locked(
                        session,
                        pref_uid=pref_uid,
                        bot_id=bot_id,
                        task_id=task_id,
                        config=effective.config,
                        period=period,
                        now=now,
                        estimate_cost=0.0,
                        estimate_tokens=0,
                        current_model=current_model,
                        harness=harness,
                        candidate_models=candidate_models,
                    )
                    decision.deduplicated = True
                    decision.reason = "Duplicate provider request receipt; no new hold created."
                    return decision
                existing_hold = session.scalar(
                    select(SqlBotBudgetReservation).where(
                        SqlBotBudgetReservation.workspace_id == current_workspace_id(),
                        SqlBotBudgetReservation.user_id == pref_uid,
                        SqlBotBudgetReservation.provider_request_id == provider_request_id,
                        SqlBotBudgetReservation.status == "reserved",
                        SqlBotBudgetReservation.expires_at > now,
                    )
                )
                if existing_hold is not None:
                    decision = self._decision_locked(
                        session,
                        pref_uid=pref_uid,
                        bot_id=bot_id,
                        task_id=task_id,
                        config=effective.config,
                        period=period,
                        now=now,
                        estimate_cost=0.0,
                        estimate_tokens=0,
                        current_model=current_model,
                        harness=harness,
                        candidate_models=candidate_models,
                    )
                    decision.deduplicated = True
                    decision.reservation_id = existing_hold.id
                    decision.reservation_expires_at = existing_hold.expires_at
                    decision.reservation_status = existing_hold.status  # type: ignore[assignment]
                    decision.reason = "Duplicate provider request; existing reservation reused."
                    return decision

            decision = self._decision_locked(
                session,
                pref_uid=pref_uid,
                bot_id=bot_id,
                task_id=task_id,
                config=effective.config,
                period=period,
                now=now,
                estimate_cost=est_cost,
                estimate_tokens=est_tokens,
                current_model=current_model,
                harness=harness,
                candidate_models=candidate_models,
            )
            if decision.allowed:
                reservation_id = uuid.uuid4().hex
                expires_at = now + ttl_seconds
                session.add(
                    SqlBotBudgetReservation(
                        workspace_id=current_workspace_id(),
                        id=reservation_id,
                        user_id=pref_uid,
                        bot_id=bot_id,
                        session_id=session_id,
                        task_id=task_id,
                        parent_run_id=parent_run_id,
                        provider_request_id=provider_request_id,
                        estimated_cost_usd=est_cost,
                        estimated_tokens=est_tokens,
                        status="reserved",
                        day_key=period.day_key,
                        timezone=effective.config.reset_timezone,
                        created_at=now,
                        expires_at=expires_at,
                        updated_at=now,
                    )
                )
                decision.reservation_id = reservation_id
                decision.reservation_expires_at = expires_at
                decision.reservation_status = "reserved"
            return decision

        return run_write_transaction(self._session_immediate, "reserve_budget", write)

    def _decision_locked(
        self,
        session: Session,
        *,
        pref_uid: str,
        bot_id: str,
        task_id: str | None,
        config: BotBudgetConfig,
        period: Any,
        now: int,
        estimate_cost: float,
        estimate_tokens: int,
        current_model: str | None,
        harness: str | None,
        candidate_models: list[str] | None,
    ) -> BotBudgetDecision:
        rows = _period_ledger_rows(session, pref_uid, bot_id, period.starts_at, period.ends_at)
        totals = _totals_from_rows(rows)
        active = _active_reservations(session, pref_uid, bot_id, now, expire_old=True)
        reserved_cost = sum(row.estimated_cost_usd for row in active)
        reserved_tokens = sum(row.estimated_tokens for row in active)
        warnings = _day_warnings(session, pref_uid, bot_id, period.day_key)
        return _decision(
            config=config,
            bot_id=bot_id,
            task_id=task_id,
            day_key=period.day_key,
            resets_at=period.ends_at,
            totals=totals,
            reserved_cost_usd=reserved_cost,
            reserved_tokens=reserved_tokens,
            estimate_cost_usd=estimate_cost,
            estimate_tokens=estimate_tokens,
            warnings=warnings,
            current_model=current_model,
            harness=harness,
            candidate_models=candidate_models,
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
        budget: BotBudgetConfig | None = None,
        timezone: str | None = None,
        now: int | None = None,
    ) -> UsageRecordResult:
        """Record one receipt idempotently, deduping by provider request id."""
        pref_uid = _pref_uid(user_id)
        now = now_epoch() if now is None else now
        occurred_at = now if occurred_at is None else occurred_at
        cost = _validate_nonnegative(cost_usd, "cost_usd")
        token_count = _validate_nonnegative_int(tokens, "tokens")
        kind = _validate_value_kind(value_kind)
        if kind == "unknown":
            cost = None

        def write(session: Session) -> UsageRecordResult:
            _lock_user(session, user_id, pref_uid)
            linked_reservation_id = reservation_id
            if provider_request_id:
                existing = session.scalar(
                    select(SqlBotUsageLedger).where(
                        SqlBotUsageLedger.workspace_id == current_workspace_id(),
                        SqlBotUsageLedger.user_id == pref_uid,
                        SqlBotUsageLedger.provider_request_id == provider_request_id,
                    )
                )
                if existing is not None:
                    settled: SqlBotBudgetReservation | None = None
                    if reservation_id:
                        settled = self._find_reservation(session, pref_uid, reservation_id)
                        if settled is not None and settled.status == "reserved":
                            settled.status = "released"
                            settled.updated_at = now
                    return UsageRecordResult(
                        entry=_ledger_entity(existing),
                        deduplicated=True,
                        warnings=[],
                        reservation=(
                            _reservation_entity(settled) if settled is not None else None
                        ),
                        released=settled is not None,
                    )
            settled_auto: SqlBotBudgetReservation | None = None
            if reservation_id:
                reservation = self._find_reservation(session, pref_uid, reservation_id)
                if reservation is None:
                    raise OmnigentError(
                        f"Budget reservation {reservation_id!r} not found",
                        code=ErrorCode.NOT_FOUND,
                    )
                if reservation.status == "reserved":
                    reservation.status = "committed"
                    reservation.actual_cost_usd = cost
                    reservation.actual_tokens = token_count
                    reservation.value_kind = kind
                    reservation.provider_request_id = (
                        provider_request_id or reservation.provider_request_id
                    )
                    reservation.updated_at = now
                elif reservation.status in ("released", "expired"):
                    reservation.status = "committed"
                    reservation.updated_at = now
                settled_auto = reservation
            elif session_id and bot_id:
                active_for_session = session.scalar(
                    select(SqlBotBudgetReservation)
                    .where(
                        SqlBotBudgetReservation.workspace_id == current_workspace_id(),
                        SqlBotBudgetReservation.user_id == pref_uid,
                        SqlBotBudgetReservation.bot_id == bot_id,
                        SqlBotBudgetReservation.session_id == session_id,
                        SqlBotBudgetReservation.status == "reserved",
                        SqlBotBudgetReservation.expires_at > occurred_at,
                    )
                    .order_by(SqlBotBudgetReservation.created_at)
                )
                if active_for_session is not None:
                    active_for_session.status = "committed"
                    active_for_session.actual_cost_usd = cost
                    active_for_session.actual_tokens = token_count
                    active_for_session.value_kind = kind
                    active_for_session.provider_request_id = (
                        provider_request_id or active_for_session.provider_request_id
                    )
                    active_for_session.updated_at = now
                    linked_reservation_id = active_for_session.id
                    settled_auto = active_for_session
            effective_config = budget or BotBudgetConfig(reset_timezone=timezone or "UTC")
            if bot_id is not None:
                overrides = _overrides(session, pref_uid, bot_id)
                effective_config = apply_active_override(
                    effective_config, overrides, task_id=task_id, now=occurred_at
                ).config
            day_key = local_day_key(occurred_at, effective_config.reset_timezone)
            period = resolve_period(occurred_at, effective_config.reset_timezone)
            entry = SqlBotUsageLedger(
                workspace_id=current_workspace_id(),
                id=uuid.uuid4().hex,
                user_id=pref_uid,
                bot_id=bot_id,
                session_id=session_id,
                task_id=task_id,
                parent_run_id=parent_run_id,
                provider_request_id=provider_request_id,
                reservation_id=linked_reservation_id,
                cost_usd=cost,
                tokens=token_count,
                value_kind=kind,
                day_key=day_key,
                timezone=effective_config.reset_timezone,
                created_at=occurred_at,
            )
            session.add(entry)
            session.flush()
            warnings: list[BotBudgetWarningRecord] = []
            if bot_id is not None:
                rows = _period_ledger_rows(
                    session, pref_uid, bot_id, period.starts_at, period.ends_at
                )
                totals = _totals_from_rows(rows)
                warnings = _persist_warnings(
                    session,
                    pref_uid=pref_uid,
                    bot_id=bot_id,
                    task_id=task_id,
                    config=effective_config,
                    totals=totals,
                    day_key=period.day_key,
                    resets_at=period.ends_at,
                    now=now,
                )
            return UsageRecordResult(
                entry=_ledger_entity(entry),
                deduplicated=False,
                warnings=warnings,
                reservation=(
                    _reservation_entity(settled_auto) if settled_auto is not None else None
                ),
            )

        return run_write_transaction(self._session_immediate, "record_usage", write)

    def reconcile_reservation(
        self,
        user_id: str | None,
        reservation_id: str,
        *,
        actual_cost_usd: float | None = None,
        actual_tokens: int | None = None,
        value_kind: str | None = None,
        provider_request_id: str | None = None,
        failed: bool = False,
        occurred_at: int | None = None,
        budget: BotBudgetConfig | None = None,
        now: int | None = None,
    ) -> UsageRecordResult:
        """Settle a reservation, or release it unused on failure/cancellation."""
        pref_uid = _pref_uid(user_id)
        now = now_epoch() if now is None else now
        occurred_at = now if occurred_at is None else occurred_at
        cost = _validate_nonnegative(actual_cost_usd, "actual_cost_usd")
        token_count = _validate_nonnegative_int(actual_tokens, "actual_tokens")
        kind = _validate_value_kind(value_kind if value_kind is not None else "estimated")
        if kind == "unknown":
            cost = None

        def write(session: Session) -> UsageRecordResult:
            _lock_user(session, user_id, pref_uid)
            reservation = self._find_reservation(session, pref_uid, reservation_id)
            if reservation is None:
                raise OmnigentError(
                    f"Budget reservation {reservation_id!r} not found",
                    code=ErrorCode.NOT_FOUND,
                )
            if reservation.status in ("committed", "released") and not failed:
                # Reconcile retry: return existing linked receipt, never add again.
                existing = session.scalar(
                    select(SqlBotUsageLedger).where(
                        SqlBotUsageLedger.workspace_id == current_workspace_id(),
                        SqlBotUsageLedger.user_id == pref_uid,
                        SqlBotUsageLedger.reservation_id == reservation_id,
                    )
                )
                if existing is not None:
                    return UsageRecordResult(
                        entry=_ledger_entity(existing),
                        deduplicated=True,
                        warnings=[],
                        reservation=_reservation_entity(reservation),
                    )
                if reservation.status == "committed":
                    return UsageRecordResult(
                        entry=None,
                        deduplicated=True,
                        warnings=[],
                        reservation=_reservation_entity(reservation),
                    )

            has_actual = bool(cost) or bool(token_count) or kind == "unknown"
            if not has_actual:
                reservation.status = "released"
                reservation.actual_cost_usd = cost
                reservation.actual_tokens = token_count
                reservation.value_kind = kind
                reservation.updated_at = now
                return UsageRecordResult(
                    entry=None,
                    deduplicated=False,
                    warnings=[],
                    reservation=_reservation_entity(reservation),
                    released=True,
                )

            if provider_request_id:
                existing = session.scalar(
                    select(SqlBotUsageLedger).where(
                        SqlBotUsageLedger.workspace_id == current_workspace_id(),
                        SqlBotUsageLedger.user_id == pref_uid,
                        SqlBotUsageLedger.provider_request_id == provider_request_id,
                    )
                )
                if existing is not None:
                    reservation.status = "released"
                    reservation.actual_cost_usd = cost
                    reservation.actual_tokens = token_count
                    reservation.value_kind = kind
                    reservation.updated_at = now
                    return UsageRecordResult(
                        entry=_ledger_entity(existing),
                        deduplicated=True,
                        warnings=[],
                        reservation=_reservation_entity(reservation),
                        released=True,
                    )

            config = budget or BotBudgetConfig()
            if budget is None:
                # Reconstruct timezone from the reservation's own day.
                config = BotBudgetConfig(reset_timezone=reservation.timezone)
            overrides = _overrides(session, pref_uid, reservation.bot_id)
            config = apply_active_override(
                config, overrides, task_id=reservation.task_id, now=occurred_at
            ).config
            period = resolve_period(occurred_at, config.reset_timezone)
            day_key = local_day_key(occurred_at, config.reset_timezone)
            reservation.status = "released" if failed else "committed"
            reservation.actual_cost_usd = cost
            reservation.actual_tokens = token_count
            reservation.value_kind = kind
            reservation.provider_request_id = (
                provider_request_id or reservation.provider_request_id
            )
            reservation.updated_at = now
            entry = SqlBotUsageLedger(
                workspace_id=current_workspace_id(),
                id=uuid.uuid4().hex,
                user_id=pref_uid,
                bot_id=reservation.bot_id,
                session_id=reservation.session_id,
                task_id=reservation.task_id,
                parent_run_id=reservation.parent_run_id,
                provider_request_id=provider_request_id or reservation.provider_request_id,
                reservation_id=reservation.id,
                cost_usd=cost,
                tokens=token_count,
                value_kind=kind,
                day_key=day_key,
                timezone=config.reset_timezone,
                created_at=occurred_at,
            )
            session.add(entry)
            session.flush()
            rows = _period_ledger_rows(
                session,
                pref_uid,
                reservation.bot_id,
                period.starts_at,
                period.ends_at,
            )
            totals = _totals_from_rows(rows)
            warnings = _persist_warnings(
                session,
                pref_uid=pref_uid,
                bot_id=reservation.bot_id,
                task_id=reservation.task_id,
                config=config,
                totals=totals,
                day_key=period.day_key,
                resets_at=period.ends_at,
                now=now,
            )
            return UsageRecordResult(
                entry=_ledger_entity(entry),
                deduplicated=False,
                warnings=warnings,
                reservation=_reservation_entity(reservation),
            )

        return run_write_transaction(self._session_immediate, "reconcile_reservation", write)

    def release_reservation(
        self,
        user_id: str | None,
        reservation_id: str,
        *,
        now: int | None = None,
    ) -> UsageRecordResult:
        """Release an unused reservation (alias of failed reconcile)."""
        return self.reconcile_reservation(user_id, reservation_id, failed=True, now=now)

    def cancel_reservation(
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
        """Settle a cancelled job: record any actual spend, release the hold."""
        return self.reconcile_reservation(
            user_id,
            reservation_id,
            actual_cost_usd=actual_cost_usd,
            actual_tokens=actual_tokens,
            value_kind=value_kind,
            provider_request_id=provider_request_id,
            failed=False,
            now=now,
        )

    def create_override(
        self,
        user_id: str | None,
        *,
        bot_id: str,
        daily_cost_limit_usd: float | None = None,
        daily_token_limit: int | None = None,
        task_id: str | None = None,
        reason: str = "",
        expires_at: int | None = None,
        now: int | None = None,
    ) -> BotBudgetOverrideRecord:
        """Create a temporary bot- or task-scoped ceiling override."""
        pref_uid = _pref_uid(user_id)
        now = now_epoch() if now is None else now
        cost = _validate_nonnegative(daily_cost_limit_usd, "daily_cost_limit_usd")
        tokens = _validate_nonnegative_int(daily_token_limit, "daily_token_limit")
        if cost is not None and cost <= 0:
            raise OmnigentError("daily_cost_limit_usd must be > 0", code=ErrorCode.INVALID_INPUT)
        if tokens is not None and tokens <= 0:
            raise OmnigentError("daily_token_limit must be > 0", code=ErrorCode.INVALID_INPUT)
        if cost is None and tokens is None:
            raise OmnigentError(
                "An override needs daily_cost_limit_usd and/or daily_token_limit",
                code=ErrorCode.INVALID_INPUT,
            )
        if expires_at is not None and expires_at <= now:
            raise OmnigentError("expires_at must be in the future", code=ErrorCode.INVALID_INPUT)
        if len(reason) > 512:
            raise OmnigentError(
                "reason must be at most 512 characters", code=ErrorCode.INVALID_INPUT
            )

        def write(session: Session) -> BotBudgetOverrideRecord:
            _lock_user(session, user_id, pref_uid)
            row = SqlBotBudgetOverride(
                workspace_id=current_workspace_id(),
                id=uuid.uuid4().hex,
                user_id=pref_uid,
                bot_id=bot_id,
                task_id=task_id,
                daily_cost_limit_usd=cost,
                daily_token_limit=tokens,
                reason=reason,
                created_at=now,
                expires_at=expires_at,
            )
            session.add(row)
            return _override_entity(row)

        return run_write_transaction(self._session_immediate, "create_override", write)

    def delete_override(self, user_id: str | None, bot_id: str, override_id: str) -> bool:
        """Delete a budget override owned by this user and bot."""
        pref_uid = _pref_uid(user_id)

        def write(session: Session) -> bool:
            _lock_user(session, user_id, pref_uid)
            row = session.scalar(
                select(SqlBotBudgetOverride).where(
                    SqlBotBudgetOverride.workspace_id == current_workspace_id(),
                    SqlBotBudgetOverride.user_id == pref_uid,
                    SqlBotBudgetOverride.bot_id == bot_id,
                    SqlBotBudgetOverride.id == override_id,
                )
            )
            if row is None:
                return False
            session.delete(row)
            return True

        return run_write_transaction(self._session_immediate, "delete_override", write)

    def list_overrides(
        self, user_id: str | None, bot_id: str, *, include_expired: bool = True
    ) -> list[BotBudgetOverrideRecord]:
        pref_uid = _pref_uid(user_id)
        now = now_epoch()
        with self._session("list_overrides") as session:
            overrides = _overrides(session, pref_uid, bot_id)
        if include_expired:
            return sorted(overrides, key=lambda item: (-item.created_at, item.id))
        return [item for item in overrides if item.expires_at is None or item.expires_at > now]

    def get_bot_status(
        self,
        user_id: str | None,
        *,
        bot_id: str,
        name: str,
        slug: str,
        config: BotBudgetConfig,
        task_id: str | None = None,
        now: int | None = None,
    ) -> BotBudgetStatus:
        """Build one bot's daily status, task breakdown, warnings, and overrides."""
        pref_uid = _pref_uid(user_id)
        now = now_epoch() if now is None else now
        with self._session("get_bot_status") as session:
            overrides = _overrides(session, pref_uid, bot_id)
            effective = apply_active_override(config, overrides, task_id=task_id, now=now)
            period = resolve_period(now, effective.config.reset_timezone)
            rows = _period_ledger_rows(session, pref_uid, bot_id, period.starts_at, period.ends_at)
            totals = _totals_from_rows(rows)
            active = _active_reservations(session, pref_uid, bot_id, now, expire_old=False)
            reserved_cost = sum(row.estimated_cost_usd for row in active)
            reserved_tokens = sum(row.estimated_tokens for row in active)
            warnings = _day_warnings(session, pref_uid, bot_id, period.day_key)
        effective_config = effective.config
        cost_pct = (
            round(
                (totals.cost_usd + reserved_cost) / effective_config.daily_cost_limit_usd * 100.0,
                1,
            )
            if effective_config.daily_cost_limit_usd
            else None
        )
        token_pct = (
            round(
                (totals.tokens + reserved_tokens) / effective_config.daily_token_limit * 100.0,
                1,
            )
            if effective_config.daily_token_limit
            else None
        )
        would_block = bool(
            (
                effective_config.daily_cost_limit_usd is not None
                and totals.cost_usd + reserved_cost >= effective_config.daily_cost_limit_usd
            )
            or (
                effective_config.daily_token_limit is not None
                and totals.tokens + reserved_tokens >= effective_config.daily_token_limit
            )
            or (
                effective_config.daily_cost_limit_usd is not None and totals.unknown_cost_count > 0
            )
        )
        return BotBudgetStatus(
            bot_id=bot_id,
            name=name,
            slug=slug,
            config=config,
            effective_mode=effective_config.mode,
            effective_daily_cost_limit_usd=effective_config.daily_cost_limit_usd,
            effective_daily_token_limit=effective_config.daily_token_limit,
            active_override_id=effective.override.id if effective.override else None,
            period_day=period.day_key,
            reset_timezone=effective_config.reset_timezone,
            resets_at=period.ends_at,
            daily_cost_usd=totals.cost_usd,
            daily_tokens=totals.tokens,
            reserved_cost_usd=reserved_cost,
            reserved_tokens=reserved_tokens,
            value_totals=totals,
            cost_utilization_pct=cost_pct,
            token_utilization_pct=token_pct,
            would_block=would_block,
            task_breakdown=_task_breakdown(rows),
            warning_history=warnings,
            overrides=sorted(overrides, key=lambda item: (-item.created_at, item.id)),
        )

    def get_reservation(
        self, user_id: str | None, reservation_id: str
    ) -> BotBudgetReservationRecord | None:
        """Load one reservation owned by this user, or ``None``."""
        pref_uid = _pref_uid(user_id)
        with self._session("get_reservation") as session:
            row = self._find_reservation(session, pref_uid, reservation_id)
            return _reservation_entity(row) if row is not None else None

    def _find_reservation(
        self, session: Session, pref_uid: str, reservation_id: str
    ) -> SqlBotBudgetReservation | None:
        return session.scalar(
            select(SqlBotBudgetReservation).where(
                SqlBotBudgetReservation.workspace_id == current_workspace_id(),
                SqlBotBudgetReservation.user_id == pref_uid,
                SqlBotBudgetReservation.id == reservation_id,
            )
        )
