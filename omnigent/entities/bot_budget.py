"""Per-bot spending ceilings, usage receipts, reservations, and budget decisions.

The default configuration enforces nothing: no ceilings and ``report_only``
mode. A bot owner opts into a daily USD or token ceiling, a reset timezone,
warning thresholds, and an allowed fallback policy. Budget decisions never
change the active harness on their own; they pause or suggest a cheaper model
from the configured allow-list so the caller can apply it explicitly.
"""

from __future__ import annotations

from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator, model_validator

BudgetMode = Literal["report_only", "enforce"]
BudgetValueKind = Literal["billed", "estimated", "unknown"]
BudgetFallbackAction = Literal["pause", "suggest_cheaper"]
BudgetDecisionStatus = Literal["allowed", "warning", "paused", "suggest_cheaper"]
BudgetReservationStatus = Literal["reserved", "committed", "released", "expired"]

DEFAULT_WARNING_THRESHOLDS_PCT: tuple[float, ...] = (80.0,)


class BotBudgetFallbackPolicy(BaseModel):
    """What to do at a ceiling: pause, or suggest a model from the allow-list."""

    action: BudgetFallbackAction = "pause"
    allowed_models: list[str] = Field(default_factory=list)

    @field_validator("allowed_models")
    @classmethod
    def _validate_allowed_models(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for value in values:
            if not isinstance(value, str):
                raise ValueError("allowed_models entries must be strings")
            model = value.strip()
            if not model:
                raise ValueError("allowed_models entries cannot be empty")
            if len(model) > 128:
                raise ValueError("allowed_models entries must be at most 128 characters")
            if model not in seen:
                seen.add(model)
                cleaned.append(model)
        return cleaned


class BotBudgetConfig(BaseModel):
    """One bot's daily spend/token budget. Defaults to no enforced cap."""

    daily_cost_limit_usd: float | None = Field(default=None, gt=0)
    daily_token_limit: int | None = Field(default=None, gt=0)
    reset_timezone: str = "UTC"
    warning_thresholds_pct: list[float] = Field(
        default_factory=lambda: list(DEFAULT_WARNING_THRESHOLDS_PCT)
    )
    mode: BudgetMode = "report_only"
    fallback: BotBudgetFallbackPolicy = Field(default_factory=BotBudgetFallbackPolicy)

    @field_validator("reset_timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("reset_timezone must be a non-empty IANA timezone")
        cleaned = value.strip()
        try:
            ZoneInfo(cleaned)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"Unknown reset_timezone {cleaned!r}") from exc
        return cleaned

    @field_validator("warning_thresholds_pct")
    @classmethod
    def _validate_thresholds(cls, values: list[float]) -> list[float]:
        cleaned: list[float] = []
        for value in values:
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise ValueError("warning_thresholds_pct entries must be numbers")
            pct = float(value)
            if not (0 < pct < 100):
                raise ValueError("warning_thresholds_pct entries must be between 0 and 100")
            if pct not in cleaned:
                cleaned.append(pct)
        return sorted(cleaned)

    @model_validator(mode="after")
    def _validate_limits(self) -> BotBudgetConfig:
        if (
            self.daily_cost_limit_usd is None
            and self.daily_token_limit is None
            and self.mode == "enforce"
        ):
            raise ValueError("enforce mode requires a daily cost or token ceiling")
        return self

    def has_ceiling(self) -> bool:
        """Whether at least one enforced ceiling is configured."""
        return self.daily_cost_limit_usd is not None or self.daily_token_limit is not None


class BotBudgetOverrideRecord(BaseModel):
    """A temporary bot- or task-scoped limit override."""

    id: str
    bot_id: str
    task_id: str | None = None
    daily_cost_limit_usd: float | None = None
    daily_token_limit: int | None = None
    reason: str = ""
    created_at: int
    expires_at: int | None = None


class BotBudgetWarningRecord(BaseModel):
    """One warning-history row for a threshold crossed in a budget period."""

    id: str
    bot_id: str
    task_id: str | None = None
    day_key: str
    metric: Literal["cost", "tokens"]
    threshold_value: float
    observed_value: float
    resets_at: int
    created_at: int


class BotUsageLedgerEntry(BaseModel):
    """One deduplicated usage receipt in the bot usage ledger."""

    id: str
    user_id: str
    bot_id: str | None = None
    session_id: str | None = None
    task_id: str | None = None
    parent_run_id: str | None = None
    provider_request_id: str | None = None
    reservation_id: str | None = None
    cost_usd: float | None = None
    tokens: int | None = None
    value_kind: BudgetValueKind
    day_key: str
    timezone: str
    created_at: int


class BotBudgetReservationRecord(BaseModel):
    """An atomic pre-dispatch budget hold."""

    id: str
    user_id: str
    bot_id: str
    session_id: str | None = None
    task_id: str | None = None
    parent_run_id: str | None = None
    provider_request_id: str | None = None
    estimated_cost_usd: float
    estimated_tokens: int
    status: BudgetReservationStatus
    actual_cost_usd: float | None = None
    actual_tokens: int | None = None
    value_kind: BudgetValueKind | None = None
    day_key: str
    timezone: str
    created_at: int
    expires_at: int
    updated_at: int


class BudgetValueTotals(BaseModel):
    """Committed daily loop totals split by value provenance."""

    billed_cost_usd: float = 0.0
    estimated_cost_usd: float = 0.0
    unknown_cost_count: int = 0
    billed_tokens: int = 0
    estimated_tokens: int = 0
    unknown_tokens: int = 0
    unknown_token_count: int = 0
    entry_count: int = 0

    @property
    def cost_usd(self) -> float:
        return self.billed_cost_usd + self.estimated_cost_usd

    @property
    def tokens(self) -> int:
        return self.billed_tokens + self.estimated_tokens + self.unknown_tokens


class BudgetTaskBreakdown(BaseModel):
    """Daily usage attributed to one scheduled task (or manual chats)."""

    task_id: str | None = None
    cost_usd: float = 0.0
    tokens: int = 0
    billed_cost_usd: float = 0.0
    estimated_cost_usd: float = 0.0
    unknown_cost_count: int = 0
    entry_count: int = 0


class BotBudgetDecision(BaseModel):
    """Result of a budget check or reservation attempt."""

    status: BudgetDecisionStatus
    allowed: bool
    mode: BudgetMode
    report_only: bool = False
    would_block: bool = False
    reason: str = ""
    limit_reasons: list[str] = Field(default_factory=list)
    bot_id: str | None = None
    task_id: str | None = None
    period_day: str = ""
    reset_timezone: str = "UTC"
    resets_at: int = 0
    daily_cost_limit_usd: float | None = None
    daily_token_limit: int | None = None
    daily_cost_usd: float = 0.0
    daily_tokens: int = 0
    reserved_cost_usd: float = 0.0
    reserved_tokens: int = 0
    projected_cost_usd: float = 0.0
    projected_tokens: int = 0
    remaining_cost_usd: float | None = None
    remaining_tokens: int | None = None
    value_totals: BudgetValueTotals = Field(default_factory=BudgetValueTotals)
    warnings: list[BotBudgetWarningRecord] = Field(default_factory=list)
    suggested_model: str | None = None
    fallback_action: BudgetFallbackAction = "pause"
    reservation_id: str | None = None
    reservation_expires_at: int | None = None
    reservation_status: BudgetReservationStatus | None = None
    deduplicated: bool = False


class BotBudgetStatus(BaseModel):
    """One bot's daily ceiling state for the usage dashboard."""

    bot_id: str
    name: str
    slug: str = ""
    config: BotBudgetConfig = Field(default_factory=BotBudgetConfig)
    effective_mode: BudgetMode = "report_only"
    effective_daily_cost_limit_usd: float | None = None
    effective_daily_token_limit: int | None = None
    active_override_id: str | None = None
    period_day: str = ""
    reset_timezone: str = "UTC"
    resets_at: int = 0
    daily_cost_usd: float = 0.0
    daily_tokens: int = 0
    reserved_cost_usd: float = 0.0
    reserved_tokens: int = 0
    value_totals: BudgetValueTotals = Field(default_factory=BudgetValueTotals)
    cost_utilization_pct: float | None = None
    token_utilization_pct: float | None = None
    would_block: bool = False
    task_breakdown: list[BudgetTaskBreakdown] = Field(default_factory=list)
    warning_history: list[BotBudgetWarningRecord] = Field(default_factory=list)
    overrides: list[BotBudgetOverrideRecord] = Field(default_factory=list)


class BotBudgetOverviewResponse(BaseModel):
    """Response payload for ``GET /v1/bot-budgets``."""

    generated_at: int
    bots: list[BotBudgetStatus]
