"""Pure helpers for bot budget periods, overrides, warnings, and fallbacks."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from omnigent.entities.bot_budget import (
    BotBudgetConfig,
    BotBudgetFallbackPolicy,
    BotBudgetOverrideRecord,
)
from omnigent.server.auth import RESERVED_USER_LOCAL

# A reservation that was never reconciled stops counting after this window, so
# a crashed caller cannot hold a bot's budget forever.
DEFAULT_RESERVATION_TTL_SECONDS = 15 * 60


@dataclass(frozen=True)
class BudgetPeriod:
    """A local calendar day in a bot's reset timezone."""

    day_key: str
    starts_at: int
    ends_at: int


@dataclass(frozen=True)
class EffectiveBudgetConfig:
    """The config plus any active override that applies to a task."""

    config: BotBudgetConfig
    override: BotBudgetOverrideRecord | None = None


def normalize_budget_user(user_id: str | None) -> str:
    """Map single-user ``None`` to the reserved local namespace."""
    return RESERVED_USER_LOCAL if user_id is None else user_id


def resolve_period(epoch_seconds: int, reset_timezone: str) -> BudgetPeriod:
    """Return the local day containing *epoch_seconds* and its next reset.

    Computed with :mod:`zoneinfo`, so spring-forward and fall-back days have
    their real 23/25-hour lengths and reset at local midnight.
    """
    zone = ZoneInfo(reset_timezone)
    local = datetime.fromtimestamp(epoch_seconds, tz=zone)
    day = local.date()
    next_day = day + timedelta(days=1)
    start = datetime.combine(day, time.min, tzinfo=zone)
    end = datetime.combine(next_day, time.min, tzinfo=zone)
    return BudgetPeriod(
        day_key=day.isoformat(),
        starts_at=int(start.timestamp()),
        ends_at=int(end.timestamp()),
    )


def local_day_key(epoch_seconds: int, reset_timezone: str) -> str:
    """Return ``YYYY-MM-DD`` for *epoch_seconds* in *reset_timezone*."""
    return datetime.fromtimestamp(epoch_seconds, tz=ZoneInfo(reset_timezone)).date().isoformat()


def utc_day_key_for(epoch_seconds: int) -> str:
    """Return the UTC calendar day for a timestamp."""
    return datetime.fromtimestamp(epoch_seconds, tz=UTC).date().isoformat()


def apply_active_override(
    config: BotBudgetConfig,
    overrides: list[BotBudgetOverrideRecord],
    *,
    task_id: str | None,
    now: int,
) -> EffectiveBudgetConfig:
    """Overlay the newest active override for *task_id*, else the bot.

    Task-scoped overrides win over bot-scoped ones. An expired override is
    ignored. Only configured (non-null) override fields replace the base
    ceilings; the base mode/thresholds/timezone/fallback still apply.
    """
    active = [
        override
        for override in overrides
        if override.expires_at is None or override.expires_at > now
    ]
    if task_id is not None:
        task_matches = [
            override
            for override in active
            if override.task_id == task_id
            and (
                override.daily_cost_limit_usd is not None or override.daily_token_limit is not None
            )
        ]
        if task_matches:
            override = max(task_matches, key=lambda item: (item.created_at, item.id))
            return EffectiveBudgetConfig(
                config=_apply_override_fields(config, override), override=override
            )
    bot_matches = [override for override in active if override.task_id is None]
    if bot_matches:
        override = max(bot_matches, key=lambda item: (item.created_at, item.id))
        return EffectiveBudgetConfig(
            config=_apply_override_fields(config, override), override=override
        )
    return EffectiveBudgetConfig(config=config)


def _apply_override_fields(
    config: BotBudgetConfig, override: BotBudgetOverrideRecord
) -> BotBudgetConfig:
    updates: dict[str, object] = {}
    if override.daily_cost_limit_usd is not None:
        updates["daily_cost_limit_usd"] = override.daily_cost_limit_usd
    if override.daily_token_limit is not None:
        updates["daily_token_limit"] = override.daily_token_limit
    return config.model_copy(update=updates)


def crossed_warning_thresholds(
    *,
    cost_usd: float,
    tokens: int,
    config: BotBudgetConfig,
) -> list[tuple[str, float, float]]:
    """Return ``(metric, absolute_threshold, observed)`` crossings.

    Percentages are evaluated independently against the cost and token
    ceilings that are configured. Metrics without a ceiling never warn.
    """
    crossings: list[tuple[str, float, float]] = []
    if config.daily_cost_limit_usd is not None and config.daily_cost_limit_usd > 0:
        limit = config.daily_cost_limit_usd
        for pct in config.warning_thresholds_pct:
            threshold = limit * pct / 100.0
            if cost_usd >= threshold:
                crossings.append(("cost", round(threshold, 8), cost_usd))
    if config.daily_token_limit is not None and config.daily_token_limit > 0:
        limit = config.daily_token_limit
        for pct in config.warning_thresholds_pct:
            threshold = float(limit) * pct / 100.0
            if tokens >= threshold:
                crossings.append(("tokens", threshold, float(tokens)))
    return crossings


def _model_basename(model: str) -> str:
    """Strip provider/service prefixes so catalog and reported ids compare."""
    name = model.strip().lower()
    for prefix in ("system.ai.", "databricks-", "openai/", "anthropic/"):
        if name.startswith(prefix):
            name = name[len(prefix) :]
    return name


def _curated_ladders() -> tuple[list[str], ...]:
    from omnigent.models.model_fallbacks import (
        SMART_ROUTING_CLAUDE_LADDER,
        SMART_ROUTING_GPT_LADDER,
        SMART_ROUTING_PI_LADDER,
    )

    return (
        list(SMART_ROUTING_CLAUDE_LADDER),
        list(SMART_ROUTING_GPT_LADDER),
        list(SMART_ROUTING_PI_LADDER),
    )


def _ladder_position(model: str, ladder: list[str]) -> int | None:
    target = _model_basename(model)
    for index, entry in enumerate(ladder):
        if _model_basename(entry) == target:
            return index
    return None


def _harness_models(harness: str | None, candidates: list[str]) -> list[str]:
    if not harness:
        return candidates
    try:
        from omnigent.server.smart_routing import models_in_family
    except ImportError:  # pragma: no cover - import cycle guard
        return candidates
    filtered = models_in_family(harness, candidates)
    return filtered if filtered else candidates


def suggest_cheaper_model(
    *,
    current_model: str | None,
    harness: str | None,
    fallback: BotBudgetFallbackPolicy,
    candidate_models: list[str] | None = None,
) -> str | None:
    """Choose an allowed cheaper model on the active harness, or ``None``.

    Only models in ``fallback.allowed_models`` are eligible. When a harness is
    known, candidates must belong to that harness family, so a budget never
    silently switches the active harness. Ordering follows #32's cheapest →
    most-powerful ladders; an explicit ``candidate_models`` list (for example
    from #32's live catalog) further narrows the allowed set.
    """
    if fallback.action != "suggest_cheaper" or not fallback.allowed_models:
        return None
    allowed = fallback.allowed_models
    if candidate_models is not None:
        candidate_set = {_model_basename(model) for model in candidate_models}
        allowed = [model for model in allowed if _model_basename(model) in candidate_set]
    allowed = _harness_models(harness, allowed)
    if not allowed:
        return None

    current = _model_basename(current_model) if current_model else None
    if current is not None:
        allowed = [model for model in allowed if _model_basename(model) != current]
        if not allowed:
            return None

    ladders = _curated_ladders()
    for ladder in ladders:
        current_pos = _ladder_position(current_model, ladder) if current_model else None
        if current_pos is None:
            continue
        if harness and not _harness_models(harness, [ladder[0]]):
            continue
        for model in allowed:
            pos = _ladder_position(model, ladder)
            if pos is not None and pos < current_pos:
                return model
        # Current model is in this ladder but no allowed model is cheaper in it.
        return None

    # No known ladder ordering for the current model: prefer the cheapest
    # allowed candidate as listed by the allow-list, which is caller-curated
    # cheapest-first, but only when the current model is unknown/different.
    return allowed[0]


def period_bounds_for_day(day_key: str, reset_timezone: str) -> BudgetPeriod:
    """Return bounds for a previously recorded local day key."""
    zone = ZoneInfo(reset_timezone)
    day = date.fromisoformat(day_key)
    next_day = day + timedelta(days=1)
    start = datetime.combine(day, time.min, tzinfo=zone)
    end = datetime.combine(next_day, time.min, tzinfo=zone)
    return BudgetPeriod(
        day_key=day_key,
        starts_at=int(start.timestamp()),
        ends_at=int(end.timestamp()),
    )
