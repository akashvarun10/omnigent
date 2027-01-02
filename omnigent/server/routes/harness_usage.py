"""API route for the 4-harness session usage, quota window, and rate-limit dashboard."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from omnigent._wrapper_labels import WRAPPER_LABEL_KEY
from omnigent.db.utils import now_epoch
from omnigent.entities import Conversation
from omnigent.entities.bot_budget import BotBudgetStatus
from omnigent.errors import restart_on_stale_cursor
from omnigent.server.auth import AuthProvider
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._sessions.helpers import _resolve_harness_impl
from omnigent.stores import ConversationStore

HarnessId = Literal["codex", "claude", "antigravity", "pi"]
RateLimitStatus = Literal["ok", "approaching", "rate_limited"]

_FIVE_HOURS_S = 5 * 3600
_SEVEN_DAYS_S = 7 * 86400
_ACTIVE_LIVE_STATUSES = frozenset({"running", "waiting"})
_RATE_LIMIT_KEYWORDS = (
    "rate_limit",
    "rate limit",
    "ratelimit",
    "429",
    "quota",
    "too many requests",
)

# Canonical harness order for the dashboard.
HARNESS_ORDER: tuple[HarnessId, ...] = ("codex", "claude", "antigravity", "pi")

_HARNESS_SPELLING_MAP: dict[str, HarnessId] = {
    "codex": "codex",
    "codex-native": "codex",
    "native-codex": "codex",
    "codex-native-ui": "codex",
    "codex-native-ui-subagent": "codex",
    "claude": "claude",
    "claude-sdk": "claude",
    "claude_sdk": "claude",
    "claude-native": "claude",
    "native-claude": "claude",
    "claude-code-native": "claude",
    "claude-code-native-ui": "claude",
    "claude-code-native-ui-subagent": "claude",
    "antigravity": "antigravity",
    "antigravity-native": "antigravity",
    "native-antigravity": "antigravity",
    "antigravity-native-ui": "antigravity",
    "antigravity-native-ui-subagent": "antigravity",
    "agy": "antigravity",
    "agy-native": "antigravity",
    "native-agy": "antigravity",
    "pi": "pi",
    "pi-native": "pi",
    "native-pi": "pi",
    "pi-native-ui": "pi",
}


@dataclass(frozen=True)
class _HarnessQuotaMetadata:
    display_name: str
    native_harness: str
    concurrency_limit: int
    session_limit_5h: int
    session_limit_7d: int
    window_5h_label: str
    window_7d_label: str
    window_5h_reset_note: str
    window_7d_reset_note: str
    rate_limit_mechanism: str
    plan_tiers_summary: str
    source_notes: tuple[str, ...]


# 2026 quota & rate-limit metadata per harness, grounded in vendor documentation
# and protocol behavior.
_HARNESS_METADATA: dict[HarnessId, _HarnessQuotaMetadata] = {
    "codex": _HarnessQuotaMetadata(
        display_name="Codex",
        native_harness="codex-native",
        concurrency_limit=4,
        session_limit_5h=25,
        session_limit_7d=120,
        window_5h_label="5-hour rolling window",
        window_7d_label="7-day weekly window",
        window_5h_reset_note=(
            "Plus & Business Standard enforce a 5-hour rolling primary window (300 min); "
            "Pro 100/200/500 & Business Premium remove the 5-hour cap."
        ),
        window_7d_reset_note=(
            "Shared weekly allowance across ChatGPT & Codex (10,080 min secondary window)."
        ),
        rate_limit_mechanism=(
            "HTTP headers x-codex-primary-used-percent / x-codex-secondary-used-percent, "
            "JSON-RPC account/rateLimits/read, and ~/.codex session logs"
        ),
        plan_tiers_summary=(
            "Plus ($20): 5h + weekly · Pro 100/200/500 & Business Premium: weekly only · "
            "Enterprise/Edu: credit rate card"
        ),
        source_notes=(
            "Plus and Business Standard require remaining quota in both 5-hour and 7-day buckets.",
            (
                "Pro 100 ($100), Pro 200 ($200), Pro 500 ($500), and Business Premium use a "
                "weekly allowance with no 5-hour limit."
            ),
            (
                "Codex app-server exposes rateLimits.primary (5h) and rateLimits.secondary (7d) "
                "with usedPercent and resetsAt."
            ),
        ),
    ),
    "claude": _HarnessQuotaMetadata(
        display_name="Claude Code",
        native_harness="claude-native",
        concurrency_limit=4,
        session_limit_5h=25,
        session_limit_7d=120,
        window_5h_label="5-hour rolling window",
        window_7d_label="7-day weekly window",
        window_5h_reset_note=(
            "Pro, Max (5x), Team & seat-based Enterprise enforce a 5-hour rolling session cap "
            "(doubled May 2026); Ultra (10x) removes the 5-hour cap."
        ),
        window_7d_reset_note=(
            "7-day weekly cap shared across Claude chat & Claude Code (plus per-model 7d_sonnet)."
        ),
        rate_limit_mechanism=(
            "Headers anthropic-ratelimit-unified-5h-utilization, -7d-utilization & -status; "
            "CLI /usage (OAuth usage endpoint)"
        ),
        plan_tiers_summary=(
            "Pro: 5h + weekly · Max (5x): 5h + weekly · Ultra (10x): 10x weekly, no 5h cap · "
            "API BYOK: org RPM / TPM"
        ),
        source_notes=(
            (
                "On May 6, 2026 Anthropic doubled Claude Code's 5-hour limits for Pro, Max, "
                "Team, and seat-based Enterprise."
            ),
            (
                "Unified response headers report exact 0.0-1.0 utilization floats for 5h, 7d, "
                "and 7d_sonnet plus Unix reset timestamps."
            ),
            (
                "Claude Code surfaces early warnings once utilization reaches 70% or exceeds "
                "pace thresholds."
            ),
        ),
    ),
    "antigravity": _HarnessQuotaMetadata(
        display_name="Antigravity",
        native_harness="antigravity-native",
        concurrency_limit=4,
        session_limit_5h=25,
        session_limit_7d=120,
        window_5h_label="5-hour rolling window",
        window_7d_label="7-day weekly window",
        window_5h_reset_note=(
            "Paid Google AI Pro, AI Ultra (5x/20x), and Team Standard/Premium refresh every "
            "5 hours; Free & AI Plus refresh weekly only."
        ),
        window_7d_reset_note=(
            "Weekly ceiling across shared Gemini pool (Neon, Carbon, Helium, Hydrogen); "
            "AI credit overages optional on paid Pro/Ultra & Team."
        ),
        rate_limit_mechanism=(
            "Antigravity App (Settings > Models & Usage) & CLI /usage metering shared Gemini "
            "work pool; PAYG consumption on Cloud/Workspace"
        ),
        plan_tiers_summary=(
            "Free & AI Plus: weekly only · AI Pro ($19.99) & Ultra ($99.99/$199.99): 5h + "
            "weekly · Team Std/Prem: per-user 5h + weekly · PAYG: per-token"
        ),
        source_notes=(
            (
                "Free and Google AI Plus (Antigravity Starter Quota) refresh weekly on Gemini "
                "Helium & Hydrogen."
            ),
            (
                "Paid Google AI Pro and AI Ultra refresh every 5 hours up to a weekly ceiling "
                "and support AI credit overages."
            ),
            (
                "Workspace Team Standard & Team Premium (5x) provide per-user 5h/weekly quotas; "
                "Workspace & GCP PAYG bill per token with no quota buckets."
            ),
        ),
    ),
    "pi": _HarnessQuotaMetadata(
        display_name="Pi",
        native_harness="pi-native",
        concurrency_limit=6,
        session_limit_5h=30,
        session_limit_7d=150,
        window_5h_label="5-hour pacing window",
        window_7d_label="7-day pacing window",
        window_5h_reset_note=(
            "Provider-agnostic BYOK/OAuth: RPM, TPM & RPD depend on upstream API key or OAuth "
            "provider; local models have no meter."
        ),
        window_7d_reset_note=(
            "Tracks per-session tokens & USD cost locally; upstream OpenRouter/API budgets reset "
            "on provider schedule (midnight UTC / Monday)."
        ),
        rate_limit_mechanism=(
            "Upstream provider RPM/TPM/RPD headers & OpenRouter key-budget limits; "
            "built-in per-session token & USD cost tracking"
        ),
        plan_tiers_summary=(
            "MIT open-source (@earendil-works/pi-coding-agent) · No Pi meter · "
            "Upstream BYOK API keys, OAuth providers, OpenRouter, or local inference"
        ),
        source_notes=(
            (
                "Pi imposes no vendor subscription quota of its own; limits mirror the configured "
                "provider (Anthropic, OpenAI, Gemini, OpenRouter, etc.)."
            ),
            (
                "Local models (Ollama/llama.cpp/vLLM) run unmetered subject only to local "
                "hardware concurrency."
            ),
            (
                "Extensions such as pi-usage monitor upstream Codex/Claude OAuth windows and "
                "OpenRouter daily spend/key budgets via /usage."
            ),
        ),
    ),
}


class RollingWindowUsage(BaseModel):
    """Usage and quota metadata for one rolling time window."""

    window_hours: int
    label: str
    sessions_used: int
    session_limit: int | None = None
    utilization_pct: float | None = None
    tokens_used: int = 0
    cost_usd: float = 0.0
    resets_at: int | None = None
    reset_note: str


class HarnessUsageEntry(BaseModel):
    """Live Omnigent session telemetry + 2026 quota/rate-limit metadata for one harness."""

    harness: HarnessId
    display_name: str
    native_harness: str
    active_sessions: int
    concurrency_limit: int | None = None
    total_sessions: int
    sessions_5h: int
    sessions_7d: int
    failed_sessions_5h: int
    rate_limited_sessions_5h: int
    tokens_5h: int
    tokens_7d: int
    total_tokens: int
    cost_5h_usd: float
    cost_7d_usd: float
    total_cost_usd: float
    window_5h: RollingWindowUsage
    window_7d: RollingWindowUsage
    rate_limit_status: RateLimitStatus
    rate_limit_mechanism: str
    plan_tiers_summary: str
    source_notes: list[str] = Field(default_factory=list)


class HarnessUsageResponse(BaseModel):
    """Response payload for ``GET /v1/harness-usage``."""

    generated_at: int
    harnesses: list[HarnessUsageEntry]
    bot_budgets: list[BotBudgetStatus] = Field(default_factory=list)


@dataclass
class _HarnessAccumulator:
    active_sessions: int = 0
    total_sessions: int = 0
    sessions_5h: int = 0
    sessions_7d: int = 0
    failed_sessions_5h: int = 0
    rate_limited_sessions_5h: int = 0
    tokens_5h: int = 0
    tokens_7d: int = 0
    total_tokens: int = 0
    cost_5h_usd: float = 0.0
    cost_7d_usd: float = 0.0
    total_cost_usd: float = 0.0
    earliest_5h_ts: int | None = None
    earliest_7d_ts: int | None = None


def classify_harness(conv: Conversation) -> HarnessId | None:
    """Resolve a conversation to one of the 4 tracked harnesses, or ``None``."""
    candidates: list[str] = []
    if conv.harness_override:
        candidates.append(conv.harness_override)
    wrapper = conv.labels.get(WRAPPER_LABEL_KEY)
    if wrapper:
        candidates.append(wrapper)
    resolved = _resolve_harness_impl(conv)
    if resolved:
        candidates.append(resolved)

    for raw in candidates:
        normalized = raw.strip().lower()
        if normalized in _HARNESS_SPELLING_MAP:
            return _HARNESS_SPELLING_MAP[normalized]
        stripped = normalized.removesuffix("-subagent").removesuffix("-ui")
        if stripped in _HARNESS_SPELLING_MAP:
            return _HARNESS_SPELLING_MAP[stripped]
    return None


def _extract_tokens(usage: dict[str, Any]) -> int:
    """Return total token count from ``session_usage`` safely."""
    raw_total = usage.get("total_tokens")
    if isinstance(raw_total, (int, float)) and not isinstance(raw_total, bool) and raw_total >= 0:
        return int(raw_total)
    total = 0
    for key in (
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
    ):
        val = usage.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
            total += int(val)
    return total


def _extract_cost(usage: dict[str, Any]) -> float:
    """Return USD cost from ``session_usage`` safely."""
    raw = usage.get("total_cost_usd")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw >= 0:
        return float(raw)
    if isinstance(raw, str):
        try:
            parsed = float(raw)
            return parsed if parsed >= 0 else 0.0
        except ValueError:
            return 0.0
    return 0.0


def _is_rate_limited_conversation(conv: Conversation) -> bool:
    """Return whether a conversation shows rate-limit/quota exhaustion evidence."""
    blocked_on = (conv.blocked_on or "").lower()
    if any(keyword in blocked_on for keyword in _RATE_LIMIT_KEYWORDS):
        return True
    if conv.labels.get("omnigent.rate_limited") == "true":
        return True
    if isinstance(conv.session_state, dict) and conv.session_state.get("rate_limited") is True:
        return True
    return False


def _compute_utilization_pct(used: int, limit: int | None) -> float | None:
    if limit is None or limit <= 0:
        return None
    return round(min(100.0, (used / limit) * 100.0), 1)


def _derive_rate_limit_status(
    *,
    acc: _HarnessAccumulator,
    meta: _HarnessQuotaMetadata,
    util_5h: float | None,
    util_7d: float | None,
) -> RateLimitStatus:
    if (
        acc.rate_limited_sessions_5h > 0
        or (util_5h is not None and util_5h >= 100.0)
        or (util_7d is not None and util_7d >= 100.0)
        or acc.active_sessions > meta.concurrency_limit
    ):
        return "rate_limited"
    if (
        (util_5h is not None and util_5h >= 70.0)
        or (util_7d is not None and util_7d >= 70.0)
        or acc.active_sessions >= meta.concurrency_limit
        or acc.failed_sessions_5h > 0
    ):
        return "approaching"
    return "ok"


@restart_on_stale_cursor
def _build_harness_usage_report(
    conversation_store: ConversationStore,
    user_id: str | None,
    *,
    bot_store: Any | None = None,
    include_bot_budgets: bool = False,
) -> HarnessUsageResponse:
    """Aggregate live session counts, rolling windows, and quota metadata per harness."""
    now = now_epoch()
    cutoff_5h = now - _FIVE_HOURS_S
    cutoff_7d = now - _SEVEN_DAYS_S

    accumulators: dict[HarnessId, _HarnessAccumulator] = {
        harness: _HarnessAccumulator() for harness in HARNESS_ORDER
    }

    after: str | None = None
    while True:
        page = conversation_store.list_conversations(
            limit=200,
            after=after,
            accessible_by=user_id,
            kind=None,
            has_agent_id=None,
            include_archived=True,
            order="desc",
            sort_by="updated_at",
        )
        for conv in page.data:
            harness = classify_harness(conv)
            if harness is None:
                continue
            acc = accumulators[harness]
            acc.total_sessions += 1

            usage = conv.session_usage if isinstance(conv.session_usage, dict) else {}
            tokens = _extract_tokens(usage)
            cost = _extract_cost(usage)
            acc.total_tokens += tokens
            acc.total_cost_usd += cost

            if not conv.archived and conv.live_status in _ACTIVE_LIVE_STATUSES:
                acc.active_sessions += 1

            activity_ts = conv.updated_at if conv.updated_at > 0 else conv.created_at
            in_5h = activity_ts >= cutoff_5h
            in_7d = activity_ts >= cutoff_7d

            if in_5h:
                acc.sessions_5h += 1
                acc.tokens_5h += tokens
                acc.cost_5h_usd += cost
                if acc.earliest_5h_ts is None or activity_ts < acc.earliest_5h_ts:
                    acc.earliest_5h_ts = activity_ts
                if conv.live_status == "failed":
                    acc.failed_sessions_5h += 1
                if _is_rate_limited_conversation(conv):
                    acc.rate_limited_sessions_5h += 1
            elif not conv.archived and conv.live_status in _ACTIVE_LIVE_STATUSES:
                if _is_rate_limited_conversation(conv):
                    acc.rate_limited_sessions_5h += 1

            if in_7d:
                acc.sessions_7d += 1
                acc.tokens_7d += tokens
                acc.cost_7d_usd += cost
                if acc.earliest_7d_ts is None or activity_ts < acc.earliest_7d_ts:
                    acc.earliest_7d_ts = activity_ts

        if not page.has_more:
            break
        after = page.last_id

    entries: list[HarnessUsageEntry] = []
    for harness in HARNESS_ORDER:
        acc = accumulators[harness]
        meta = _HARNESS_METADATA[harness]
        util_5h = _compute_utilization_pct(acc.sessions_5h, meta.session_limit_5h)
        util_7d = _compute_utilization_pct(acc.sessions_7d, meta.session_limit_7d)
        status = _derive_rate_limit_status(
            acc=acc,
            meta=meta,
            util_5h=util_5h,
            util_7d=util_7d,
        )
        entries.append(
            HarnessUsageEntry(
                harness=harness,
                display_name=meta.display_name,
                native_harness=meta.native_harness,
                active_sessions=acc.active_sessions,
                concurrency_limit=meta.concurrency_limit,
                total_sessions=acc.total_sessions,
                sessions_5h=acc.sessions_5h,
                sessions_7d=acc.sessions_7d,
                failed_sessions_5h=acc.failed_sessions_5h,
                rate_limited_sessions_5h=acc.rate_limited_sessions_5h,
                tokens_5h=acc.tokens_5h,
                tokens_7d=acc.tokens_7d,
                total_tokens=acc.total_tokens,
                cost_5h_usd=round(acc.cost_5h_usd, 6),
                cost_7d_usd=round(acc.cost_7d_usd, 6),
                total_cost_usd=round(acc.total_cost_usd, 6),
                window_5h=RollingWindowUsage(
                    window_hours=5,
                    label=meta.window_5h_label,
                    sessions_used=acc.sessions_5h,
                    session_limit=meta.session_limit_5h,
                    utilization_pct=util_5h,
                    tokens_used=acc.tokens_5h,
                    cost_usd=round(acc.cost_5h_usd, 6),
                    resets_at=(
                        acc.earliest_5h_ts + _FIVE_HOURS_S
                        if acc.earliest_5h_ts is not None
                        else None
                    ),
                    reset_note=meta.window_5h_reset_note,
                ),
                window_7d=RollingWindowUsage(
                    window_hours=168,
                    label=meta.window_7d_label,
                    sessions_used=acc.sessions_7d,
                    session_limit=meta.session_limit_7d,
                    utilization_pct=util_7d,
                    tokens_used=acc.tokens_7d,
                    cost_usd=round(acc.cost_7d_usd, 6),
                    resets_at=(
                        acc.earliest_7d_ts + _SEVEN_DAYS_S
                        if acc.earliest_7d_ts is not None
                        else None
                    ),
                    reset_note=meta.window_7d_reset_note,
                ),
                rate_limit_status=status,
                rate_limit_mechanism=meta.rate_limit_mechanism,
                plan_tiers_summary=meta.plan_tiers_summary,
                source_notes=list(meta.source_notes),
            )
        )

    bot_budgets: list[BotBudgetStatus] = []
    if include_bot_budgets and bot_store is not None:
        try:
            from omnigent.server.bot_budgets import (
                BotBudgetService,
                open_bot_budget_store,
            )

            budget_store = open_bot_budget_store(conversation_store)
            if budget_store is not None:
                bot_budgets = BotBudgetService(bot_store, budget_store).dashboard(user_id, now=now)
        except Exception:
            import logging

            logging.getLogger(__name__).warning(
                "Failed to build bot budget dashboard", exc_info=True
            )

    return HarnessUsageResponse(generated_at=now, harnesses=entries, bot_budgets=bot_budgets)


def create_harness_usage_router(
    conversation_store: ConversationStore,
    *,
    auth_provider: AuthProvider | None = None,
    bot_store: Any | None = None,
) -> APIRouter:
    """Create the router for ``GET /v1/harness-usage``."""
    router = APIRouter()

    @router.get("/harness-usage", response_model=HarnessUsageResponse)
    async def get_harness_usage(request: Request) -> HarnessUsageResponse:
        """Return live session counts, rolling windows, and rate-limit status per harness."""
        user_id = require_user(request, auth_provider)
        return await asyncio.to_thread(
            _build_harness_usage_report,
            conversation_store,
            user_id,
            bot_store=bot_store,
            include_bot_budgets=bot_store is not None,
        )

    return router
