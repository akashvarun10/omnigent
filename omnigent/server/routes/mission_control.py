"""Read-only Agent Mission Control activity query (``/v1/mission-control``).

One batched, paginated view of what every caller-owned bot is doing right now.
The summary is intentionally read-only and derives its state from existing
runner status, pending elicitations and host/runner liveness — there is no new
persistence. Approvals and per-task spend are linked to existing surfaces and
left as unknown until their dedicated services land.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
from collections.abc import Callable, Iterable
from typing import Any, Literal

from fastapi import APIRouter, Query, Request

from omnigent._wrapper_labels import WRAPPER_LABEL_KEY
from omnigent.db.utils import now_epoch
from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harness_aliases import canonicalize_harness
from omnigent.planes.session_harness import resolve_continuation_harness
from omnigent.runtime import pending_elicitations
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.auth import AuthProvider
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._sessions.common import _session_status_cache
from omnigent.server.routes._sessions.helpers import (
    RUN_INTERRUPTION_ERROR_CODES,
    _blocked_on_for,
    _last_task_error_from_labels,
)
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.bot_store import BotRecord, BotStore
from omnigent.stores.conversation_store import (
    BOT_ID_LABEL_KEY,
    RUN_INTERRUPTED_AT_LABEL_KEY,
    STUCK_LABEL_KEY,
)
from omnigent.stores.permission_store import PermissionStore

ActivityState = Literal["needs_attention", "working", "offline", "idle"]

_STATE_ORDER: dict[str, int] = {
    "needs_attention": 0,
    "working": 1,
    "offline": 2,
    "idle": 3,
}
_ACTIVE_STATUSES = frozenset({"running", "thinking", "waiting"})
_MAX_VISIBLE_SESSIONS = 5000
_DEFAULT_PAGE_LIMIT = 50
_MAX_PAGE_LIMIT = 100


def _encode_cursor(offset: int) -> str:
    payload = json.dumps({"offset": offset}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(payload).decode().rstrip("=")


def _decode_cursor(cursor: str | None) -> int:
    if cursor is None or cursor == "":
        return 0
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded.encode())
        payload = json.loads(raw)
        offset = payload.get("offset")
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise ValueError
        return offset
    except (ValueError, TypeError, binascii.Error, json.JSONDecodeError, UnicodeDecodeError):
        raise OmnigentError("Invalid activity cursor", code=ErrorCode.INVALID_INPUT) from None


def _resolve_harness(
    conv: Conversation | None,
    bot: BotRecord,
    *,
    agent_store: AgentStore | None,
    agent_cache: AgentCache | None,
) -> str | None:
    if conv is not None:
        if conv.harness_override:
            return canonicalize_harness(conv.harness_override) or conv.harness_override
        wrapper = (conv.labels or {}).get(WRAPPER_LABEL_KEY)
        if wrapper:
            return canonicalize_harness(wrapper) or wrapper
        if agent_store is not None and agent_cache is not None:
            try:
                resolved = resolve_continuation_harness(
                    conv, agent_store=agent_store, agent_cache=agent_cache
                )
                if resolved:
                    return resolved
            except Exception:  # noqa: BLE001 - best-effort display metadata
                pass
    return bot.default_harness


def _resolve_model(conv: Conversation | None, bot: BotRecord) -> str | None:
    if conv is not None:
        # The harness-reported model is the active model; overrides/defaults are
        # only a fallback before the first report arrives.
        if conv.reported_model:
            return conv.reported_model
        if conv.model_override:
            return conv.model_override
    return bot.default_model


def _role_for(bot: BotRecord) -> str:
    title = (bot.title or "").strip()
    if title:
        return title
    return "Chief of Staff" if bot.is_primary else "Bot"


def _host_online_from_store(
    host_ids: Iterable[str], host_store: Any | None, host_registry: Any | None, now: int
) -> dict[str, bool]:
    ids = {host_id for host_id in host_ids if host_id}
    if not ids:
        return {}
    online: dict[str, bool] = {}
    if host_registry is not None:
        for host_id in ids:
            try:
                if host_registry.get(host_id) is not None:
                    online[host_id] = True
            except Exception:  # noqa: BLE001
                pass
    remaining = ids - set(online)
    if remaining and host_store is not None:
        try:
            from omnigent.stores.host_store import host_is_live

            hosts = host_store.get_hosts(remaining)
            for host_id in remaining:
                host = hosts.get(host_id)
                online[host_id] = bool(host is not None and host_is_live(host, now=now))
        except Exception:  # noqa: BLE001
            for host_id in remaining:
                online[host_id] = False
    else:
        for host_id in remaining:
            online[host_id] = False
    return online


def _as_liveness_value(liveness: Any, attr: str) -> bool | None:
    if liveness is None:
        return None
    if isinstance(liveness, dict):
        value = liveness.get(attr)
    else:
        value = getattr(liveness, attr, None)
    return value if isinstance(value, bool) else None


def _usage_summary(conv: Conversation) -> tuple[float | None, int | None, int | None]:
    """Return (cost_usd, tokens, usage_updated_at), preserving unknown as None."""
    usage = conv.session_usage if isinstance(conv.session_usage, dict) else {}
    if not usage:
        return None, None, None

    cost: float | None = None
    if "total_cost_usd" in usage:
        raw = usage.get("total_cost_usd")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw >= 0:
            cost = float(raw)
        elif isinstance(raw, str):
            try:
                parsed = float(raw)
                if parsed >= 0:
                    cost = parsed
            except ValueError:
                pass

    tokens: int | None = None
    raw_total = usage.get("total_tokens")
    if isinstance(raw_total, (int, float)) and not isinstance(raw_total, bool) and raw_total >= 0:
        tokens = int(raw_total)
    else:
        counted = 0
        saw_any = False
        for key in (
            "input_tokens",
            "output_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        ):
            value = usage.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                counted += int(value)
                saw_any = True
        if saw_any:
            tokens = counted

    return cost, tokens, conv.updated_at


def _progress_for(conv: Conversation) -> dict[str, Any] | None:
    todos = conv.session_todos if isinstance(conv.session_todos, list) else []
    if not todos:
        return None
    completed = 0
    in_progress = 0
    pending = 0
    for todo in todos:
        if not isinstance(todo, dict):
            continue
        status = todo.get("status")
        if status == "completed":
            completed += 1
        elif status == "in_progress":
            in_progress += 1
        elif status == "pending":
            pending += 1
    total = completed + in_progress + pending
    if total <= 0:
        return None
    return {
        "completed": completed,
        "total": total,
        "in_progress": in_progress,
        "pending": pending,
    }


def _approval_details(
    conv: Conversation, pending_count: int
) -> tuple[str | None, str | None, str | None]:
    """Return (elicitation_id, prompt, link) for the first pending approval."""
    events = pending_elicitations.snapshot_for(conv.id)
    elicitation_id: str | None = None
    prompt: str | None = None
    if events:
        first = events[0]
        raw_id = first.get("elicitation_id")
        if isinstance(raw_id, str) and raw_id:
            elicitation_id = raw_id
        params = first.get("params")
        if isinstance(params, dict):
            raw_message = params.get("message")
            if isinstance(raw_message, str) and raw_message.strip():
                prompt = raw_message.strip()
    if pending_count <= 0 and elicitation_id is None:
        return None, None, None
    if elicitation_id:
        target = conv.id
        if events:
            params = events[0].get("params")
            if isinstance(params, dict):
                raw_target = params.get("target_session_id")
                if isinstance(raw_target, str) and raw_target:
                    target = raw_target
        link = f"/approve/{target}/{elicitation_id}"
    else:
        # No client addressable prompt payload is available (for example, a
        # cross-replica persisted count). Link to the existing approvals inbox.
        link = "/inbox"
    return elicitation_id, prompt, link


def _status_for(
    conv: Conversation,
    *,
    pending_count: int,
    blocked_on: str | None,
    runner_online: bool | None,
    host_online: bool | None,
    last_error: dict[str, str] | None,
    disconnected: bool,
) -> tuple[str, bool, bool, bool]:
    """Return (raw_status, needs_attention, working, offline)."""
    cached = _session_status_cache.get(conv.id, conv.live_status)
    live_status = cached if isinstance(cached, str) else conv.live_status
    labels = conv.labels or {}
    is_stuck = bool(labels.get(STUCK_LABEL_KEY))

    host_down = host_online is False
    runner_down = runner_online is False
    offline = host_down or (runner_down and live_status in _ACTIVE_STATUSES)

    interruption_code = last_error.get("code") if last_error else None
    disconnect_error = interruption_code in RUN_INTERRUPTION_ERROR_CODES
    has_attention_block = (
        pending_count > 0
        or bool(blocked_on)
        or is_stuck
        or (last_error is not None and not (disconnect_error and offline))
    )
    if host_down and (live_status in _ACTIVE_STATUSES or disconnect_error):
        offline = True
    if has_attention_block:
        raw_status = "blocked" if (blocked_on or is_stuck or last_error) else "waiting"
        return raw_status, True, False, False
    if offline:
        return "offline", False, False, True
    if conv.background_work_running is True and not runner_down:
        return "working", False, True, False
    if live_status == "running" or live_status == "thinking":
        if disconnected:
            return "offline", False, False, True
        return "working", False, True, False
    if live_status == "waiting":
        return "waiting", True, False, False
    if live_status == "failed":
        return "failed", True, False, False
    if live_status in ("completed", "done", "succeeded"):
        return "done", False, False, False
    return "idle", False, False, False


def _last_event_for(
    conv: Conversation,
    *,
    live_status: str,
    pending_count: int,
    blocked_on: str | None,
    approval_prompt: str | None,
    last_error: dict[str, str] | None,
) -> dict[str, Any]:
    labels = conv.labels or {}
    event_at = conv.updated_at
    interrupted_raw = labels.get(RUN_INTERRUPTED_AT_LABEL_KEY)
    if interrupted_raw:
        with contextlib.suppress(ValueError):
            event_at = int(interrupted_raw)
        return {
            "type": "runner.disconnected",
            "at": event_at,
            "summary": (last_error or {}).get("message") or "Host or runner disconnected",
        }
    if last_error is not None:
        error_at = labels.get("omnigent.last_task_error_at")
        try:
            if error_at:
                event_at = int(error_at)
        except ValueError:
            pass
        return {
            "type": "session.failed",
            "at": event_at,
            "summary": last_error.get("title") or last_error.get("message"),
        }
    if pending_count > 0:
        return {
            "type": "response.elicitation_request",
            "at": event_at,
            "summary": approval_prompt or "Approval required",
        }
    if blocked_on:
        return {"type": "session.blocked", "at": event_at, "summary": blocked_on}
    if labels.get(STUCK_LABEL_KEY):
        return {
            "type": "session.stuck",
            "at": event_at,
            "summary": str(labels.get(STUCK_LABEL_KEY)),
        }
    if live_status != "idle":
        return {"type": "session.status", "at": event_at, "summary": live_status}
    return {"type": "session.updated", "at": event_at, "summary": None}


def _collect_visible_conversations(
    conversation_store: ConversationStore,
    user_id: str | None,
    *,
    permissions_enabled: bool,
) -> list[Conversation]:
    """Page every conversation the caller may read, newest first."""
    accessible_by = user_id if permissions_enabled else None
    collected: list[Conversation] = []
    after: str | None = None
    while len(collected) < _MAX_VISIBLE_SESSIONS:
        page = conversation_store.list_conversations(
            limit=200,
            after=after,
            accessible_by=accessible_by,
            kind=None,
            include_archived=False,
            order="desc",
            sort_by="updated_at",
        )
        collected.extend(page.data)
        if not page.has_more or page.last_id is None:
            break
        after = page.last_id
    return collected[:_MAX_VISIBLE_SESSIONS]


def _belongs_to_bot(
    conv: Conversation,
    bot: BotRecord,
    visible_by_id: dict[str, Conversation],
) -> bool:
    if conv.id == bot.home_session_id or conv.id in bot.thread_session_ids:
        return True
    if (conv.labels or {}).get(BOT_ID_LABEL_KEY) == bot.id:
        return True
    # A nested task (sub-agent) belongs to whichever bot owns its root/parent.
    seen: set[str] = set()
    current: Conversation | None = conv
    while current is not None and current.id not in seen:
        seen.add(current.id)
        if current.id == bot.home_session_id or current.id in bot.thread_session_ids:
            return True
        if (current.labels or {}).get(BOT_ID_LABEL_KEY) == bot.id:
            return True
        parent_id = current.parent_conversation_id
        if parent_id is None or parent_id == current.id:
            break
        current = visible_by_id.get(parent_id)
    root_id = conv.root_conversation_id
    if root_id and root_id != conv.id:
        root = visible_by_id.get(root_id)
        if root is not None and _belongs_to_bot(root, bot, visible_by_id):
            return True
    return False


def _session_summary(
    conv: Conversation,
    bot: BotRecord,
    *,
    pending_count: int,
    blocked_on: str | None,
    runner_online: bool | None,
    host_online: bool | None,
    host_name: str | None,
    runtime_harness: str | None,
    active_model: str | None,
    last_error: dict[str, str] | None,
) -> dict[str, Any]:
    live_status = _session_status_cache.get(conv.id, conv.live_status)
    if not isinstance(live_status, str):
        live_status = conv.live_status or "idle"
    raw_status, needs_attention, working, offline = _status_for(
        conv,
        pending_count=pending_count,
        blocked_on=blocked_on,
        runner_online=runner_online,
        host_online=host_online,
        last_error=last_error,
        disconnected=runner_online is False,
    )
    approval_id, approval_prompt, approval_link = _approval_details(conv, pending_count)
    last_event = _last_event_for(
        conv,
        live_status=live_status,
        pending_count=pending_count,
        blocked_on=blocked_on,
        approval_prompt=approval_prompt,
        last_error=last_error,
    )
    progress = _progress_for(conv)
    cost_usd, tokens, usage_updated_at = _usage_summary(conv)
    failed = raw_status == "failed" or (raw_status == "blocked" and last_error is not None)
    thread_link = f"/c/{conv.id}"
    return {
        "id": conv.id,
        "session_id": conv.id,
        "title": conv.title,
        "task": conv.task_summary or conv.title,
        "task_summary": conv.task_summary,
        "parent_session_id": conv.parent_conversation_id,
        "parent_thread_id": conv.parent_conversation_id,
        "root_session_id": conv.root_conversation_id,
        "root_thread_id": conv.root_conversation_id,
        "is_nested": bool(
            conv.parent_conversation_id or conv.kind == "sub_agent" or conv.sub_agent_name
        ),
        "sub_agent_name": conv.sub_agent_name,
        "kind": conv.kind,
        "live_status": live_status,
        "status": raw_status,
        "state": (
            "needs_attention"
            if needs_attention
            else "offline"
            if offline
            else "working"
            if working
            else "idle"
        ),
        "needs_attention": needs_attention,
        "working": working,
        "offline": offline,
        "pending_approval_count": pending_count,
        "approval_id": approval_id,
        "approval_prompt": approval_prompt,
        "approval_link": approval_link,
        "blocked_reason": blocked_on
        or (last_error.get("title") or last_error.get("message") if last_error else None)
        or ("Approval required" if pending_count > 0 else None),
        "last_event": last_event,
        "last_event_at": last_event["at"],
        "last_event_type": last_event["type"],
        "progress": progress,
        "progress_completed": progress["completed"] if progress else None,
        "progress_total": progress["total"] if progress else None,
        "cost_usd": cost_usd,
        "cost_known": cost_usd is not None,
        "tokens": tokens,
        "usage_updated_at": usage_updated_at,
        "usage_timestamp": usage_updated_at,
        "last_task_error": last_error,
        "failed_run": failed,
        "failed_run_link": thread_link if failed else None,
        "thread_link": thread_link,
        "links": {
            "thread": thread_link,
            "approval": approval_link,
            "failed_run": thread_link if failed else None,
        },
        "runtime": {
            "harness": runtime_harness,
            "model": active_model,
            "role": _role_for(bot),
            "host_id": conv.host_id,
            "host_name": host_name,
            "runner_id": conv.runner_id,
            "execution_mode": bot.execution_mode,
        },
        "role": _role_for(bot),
        "active_model": active_model,
        "harness": runtime_harness,
        "host_id": conv.host_id,
        "host_name": host_name,
        "host_online": host_online,
        "runner_online": runner_online,
        "workspace": conv.workspace,
        "project_id": conv.project_id,
        "updated_at": conv.updated_at,
        "created_at": conv.created_at,
    }


def _sort_key(summary: dict[str, Any]) -> tuple[Any, ...]:
    return (
        _STATE_ORDER.get(summary["state"], 99),
        -int(summary.get("last_event_at") or 0),
        -int(summary.get("updated_at") or 0),
        summary["bot_id"],
    )


def _build_activity_summaries(
    *,
    bot_store: BotStore,
    conversation_store: ConversationStore,
    user_id: str | None,
    permissions_enabled: bool,
    agent_store: AgentStore | None,
    agent_cache: AgentCache | None,
    host_store: Any | None,
    host_registry: Any | None,
    liveness_lookup: Callable[[list[str]], dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    bots = bot_store.list_bots(user_id)
    if not bots:
        return []
    try:
        visible = _collect_visible_conversations(
            conversation_store, user_id, permissions_enabled=permissions_enabled
        )
    except OmnigentError:
        raise
    visible_by_id = {conv.id: conv for conv in visible}

    sessions_by_bot: dict[str, list[Conversation]] = {bot.id: [] for bot in bots}
    for bot in bots:
        sessions_by_bot[bot.id] = [
            conv for conv in visible if _belongs_to_bot(conv, bot, visible_by_id)
        ]

    all_session_ids = sorted(
        {conv.id for sessions in sessions_by_bot.values() for conv in sessions}
    )
    pending_counts = pending_elicitations.counts_for(all_session_ids)
    liveness: dict[str, Any] = {}
    if liveness_lookup is not None and all_session_ids:
        try:
            liveness = liveness_lookup(all_session_ids) or {}
        except Exception:  # noqa: BLE001 - degrade to unknown liveness
            liveness = {}

    now = now_epoch()
    host_ids = {
        host_id
        for host_id in (
            *(conv.host_id for sessions in sessions_by_bot.values() for conv in sessions),
            *(bot.default_host_id for bot in bots),
        )
        if host_id
    }
    host_online_by_id = _host_online_from_store(host_ids, host_store, host_registry, now)
    host_names: dict[str, str] = {}
    if host_store is not None and host_ids:
        try:
            hosts = host_store.get_hosts(host_ids)
            host_names = {hid: host.name for hid, host in hosts.items() if host is not None}
        except Exception:  # noqa: BLE001
            host_names = {}

    summaries: list[dict[str, Any]] = []
    for bot in bots:
        bot_sessions = sessions_by_bot.get(bot.id, [])
        runtime_harness = _resolve_harness(
            None, bot, agent_store=agent_store, agent_cache=agent_cache
        )
        active_model = _resolve_model(None, bot)
        session_summaries: list[dict[str, Any]] = []
        for conv in bot_sessions:
            liveness_entry = liveness.get(conv.id)
            runner_online = _as_liveness_value(liveness_entry, "runner_online")
            host_online = _as_liveness_value(liveness_entry, "host_online")
            if host_online is None and conv.host_id:
                host_online = host_online_by_id.get(conv.host_id)
            pending_count = pending_counts.get(conv.id, 0)
            if conv.runner_id is not None:
                pending_count = max(pending_count, conv.pending_elicitation_count or 0)
            blocked_on = _blocked_on_for(conv.id, conv.blocked_on)
            if runner_online is False:
                # A dead runner's server-side prompt/block state is stale.
                pending_count = 0
                blocked_on = None
            last_error = _last_task_error_from_labels(conv.labels or {})
            conv_harness = _resolve_harness(
                conv, bot, agent_store=agent_store, agent_cache=agent_cache
            )
            conv_model = _resolve_model(conv, bot)
            session_summary = _session_summary(
                conv,
                bot,
                pending_count=pending_count,
                blocked_on=blocked_on,
                runner_online=runner_online,
                host_online=host_online,
                host_name=host_names.get(conv.host_id) if conv.host_id else None,
                runtime_harness=conv_harness,
                active_model=conv_model,
                last_error=last_error,
            )
            session_summary["bot_id"] = bot.id
            session_summaries.append(session_summary)

        session_summaries.sort(
            key=lambda row: (
                _STATE_ORDER.get(row["state"], 99),
                -int(row.get("last_event_at") or 0),
                -int(row.get("updated_at") or 0),
                row["id"],
            )
        )
        active = session_summaries[0] if session_summaries else None
        if active is not None:
            runtime_harness = active["harness"]
            active_model = active["active_model"]
            if active.get("host_id"):
                host_online = active.get("host_online")
            else:
                host_online = None
            host_id = active.get("host_id")
            host_name = active.get("host_name")
        else:
            host_online = (
                host_online_by_id.get(bot.default_host_id) if bot.default_host_id else None
            )
            host_id = bot.default_host_id
            host_name = host_names.get(bot.default_host_id) if bot.default_host_id else None

        if any(row["state"] == "needs_attention" for row in session_summaries):
            state: ActivityState = "needs_attention"
        elif any(row["state"] == "working" for row in session_summaries):
            state = "working"
        elif any(row["state"] == "offline" for row in session_summaries) or (
            not session_summaries and host_online is False
        ):
            state = "offline"
        else:
            state = "idle"

        pending_total = sum(
            int(row.get("pending_approval_count") or 0) for row in session_summaries
        )
        approval_row = next(
            (row for row in session_summaries if int(row.get("pending_approval_count") or 0) > 0),
            None,
        )
        attention_row = next(
            (
                row
                for row in session_summaries
                if row.get("approval_id") or row.get("blocked_reason") or row.get("failed_run")
            ),
            active,
        )
        failed_row = next((row for row in session_summaries if row.get("failed_run")), None)
        nested_rows = [row for row in session_summaries if row.get("is_nested")]
        nested_row = next(
            (row for row in nested_rows if row["state"] in ("needs_attention", "working")),
            nested_rows[0] if nested_rows else None,
        )

        # Bot-level usage is summed only when every contributing session is
        # priced; otherwise the total stays unknown rather than treating an
        # unpriced session as $0.
        priced_costs = [row["cost_usd"] for row in session_summaries]
        if priced_costs and all(cost is not None for cost in priced_costs):
            total_cost: float | None = round(sum(float(cost) for cost in priced_costs), 6)
        else:
            total_cost = None
        token_values = [row["tokens"] for row in session_summaries]
        total_tokens: int | None = (
            sum(int(value) for value in token_values if value is not None)
            if token_values and all(value is not None for value in token_values)
            else None
        )
        usage_timestamps = [
            row["usage_updated_at"] for row in session_summaries if row["usage_updated_at"]
        ]
        usage_updated_at = active["usage_updated_at"] if active is not None else None
        if usage_updated_at is None and usage_timestamps:
            usage_updated_at = max(usage_timestamps)

        approval_link = (
            attention_row.get("approval_link") if attention_row is not None else None
        ) or (approval_row.get("approval_link") if approval_row is not None else None)
        if state == "needs_attention" and approval_link is None and approval_row is not None:
            approval_link = "/inbox"
        thread_link = active.get("thread_link") if active is not None else None
        failed_link = failed_row.get("failed_run_link") if failed_row is not None else None
        if failed_link is None and attention_row is not None:
            failed_link = attention_row.get("failed_run_link")
        bot_link = f"/bots/{bot.slug or bot.id}"

        summary = {
            "bot_id": bot.id,
            "id": bot.id,
            "slug": bot.slug,
            "name": bot.name,
            "title": bot.title,
            "role": _role_for(bot),
            "avatar_seed": bot.avatar_seed,
            "is_primary": bot.is_primary,
            "state": state,
            "status": active["status"] if active is not None else "idle",
            "active_thread": active,
            "active_thread_id": active["id"] if active is not None else None,
            "active_thread_title": active["title"] if active is not None else None,
            "thread_id": active["id"] if active is not None else None,
            "task": active["task"] if active is not None else None,
            "task_summary": active["task_summary"] if active is not None else None,
            "nested_task": nested_row,
            "nested_tasks": nested_rows,
            "nested_task_count": len(nested_rows),
            "runtime": {
                "role": _role_for(bot),
                "harness": runtime_harness,
                "model": active_model,
                "active_model": active_model,
                "host_id": host_id,
                "host_name": host_name,
                "execution_mode": bot.execution_mode,
                "runner_id": active.get("runner_id") if active is not None else None,
            },
            "harness": runtime_harness,
            "resolved_harness": runtime_harness,
            "active_model": active_model,
            "model": active_model,
            "resolved_model": active_model,
            "host_id": host_id,
            "host_name": host_name,
            "host_online": host_online,
            "last_event": active["last_event"] if active is not None else None,
            "last_event_at": active["last_event_at"] if active is not None else None,
            "last_event_type": active["last_event_type"] if active is not None else None,
            "blocked_reason": (
                attention_row.get("blocked_reason") if attention_row is not None else None
            )
            or (active.get("blocked_reason") if active is not None else None),
            "pending_approval_count": pending_total,
            "pending_approvals": pending_total,
            "approval": (
                {
                    "pending_count": pending_total,
                    "elicitation_id": (
                        approval_row.get("approval_id") if approval_row is not None else None
                    ),
                    "session_id": (
                        approval_row.get("session_id") if approval_row is not None else None
                    ),
                    "prompt": (
                        approval_row.get("approval_prompt") if approval_row is not None else None
                    ),
                    "link": approval_link,
                }
                if approval_row is not None or pending_total > 0
                else None
            ),
            "approval_link": approval_link,
            "failed_run": failed_row is not None,
            "failed_run_link": failed_link,
            "thread_link": thread_link,
            "bot_link": bot_link,
            "links": {
                "thread": thread_link,
                "approval": approval_link,
                "failed_run": failed_link,
                "bot": bot_link,
            },
            "progress": active["progress"] if active is not None else None,
            "progress_completed": (active["progress_completed"] if active is not None else None),
            "progress_total": active["progress_total"] if active is not None else None,
            "cost_usd": active["cost_usd"] if active is not None else None,
            "cost_known": active["cost_usd"] is not None if active is not None else False,
            "total_cost_usd": total_cost,
            "bot_cost_usd": total_cost,
            "tokens": active["tokens"] if active is not None else None,
            "total_tokens": total_tokens,
            "usage_updated_at": usage_updated_at,
            "usage_timestamp": usage_updated_at,
            "usage": {
                "cost_usd": active["cost_usd"] if active is not None else None,
                "total_cost_usd": total_cost,
                "tokens": active["tokens"] if active is not None else None,
                "total_tokens": total_tokens,
                "updated_at": usage_updated_at,
                "cost_known": active["cost_usd"] is not None if active is not None else False,
            },
            "sessions": session_summaries,
            "session_count": len(session_summaries),
            "active_thread_count": len(session_summaries),
            "updated_at": max(
                (int(row.get("updated_at") or 0) for row in session_summaries),
                default=bot.updated_at,
            ),
            "last_activity_at": max(
                (int(row.get("updated_at") or 0) for row in session_summaries),
                default=bot.updated_at,
            ),
        }
        summaries.append(summary)

    summaries.sort(key=_sort_key)
    return summaries


def create_mission_control_router(
    bot_store: BotStore,
    *,
    conversation_store: ConversationStore,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    agent_store: AgentStore | None = None,
    agent_cache: AgentCache | None = None,
    host_store: Any | None = None,
    host_registry: Any | None = None,
    liveness_lookup: Callable[[list[str]], dict[str, Any]] | None = None,
) -> APIRouter:
    """Build the read-only Mission Control activity router."""
    router = APIRouter()

    async def _activity(
        request: Request,
        *,
        limit: int,
        after: str | None,
        cursor: str | None,
        state: str | None,
    ) -> dict[str, Any]:
        user_id = await asyncio.to_thread(require_user, request, auth_provider)
        token = after if after is not None else cursor
        offset = _decode_cursor(token)
        summaries = await asyncio.to_thread(
            _build_activity_summaries,
            bot_store=bot_store,
            conversation_store=conversation_store,
            user_id=user_id,
            permissions_enabled=permission_store is not None,
            agent_store=agent_store,
            agent_cache=agent_cache,
            host_store=host_store,
            host_registry=host_registry,
            liveness_lookup=liveness_lookup,
        )
        counts = {
            "needs_attention": sum(1 for row in summaries if row["state"] == "needs_attention"),
            "working": sum(1 for row in summaries if row["state"] == "working"),
            "offline": sum(1 for row in summaries if row["state"] == "offline"),
            "idle": sum(1 for row in summaries if row["state"] == "idle"),
        }
        if state:
            wanted = {part.strip() for part in state.split(",") if part.strip()}
            invalid = wanted - set(_STATE_ORDER)
            if invalid:
                raise OmnigentError(
                    f"Unknown activity state {', '.join(sorted(invalid))}",
                    code=ErrorCode.INVALID_INPUT,
                )
            summaries = [row for row in summaries if row["state"] in wanted]
        total = len(summaries)
        page = summaries[offset : offset + limit]
        next_offset = offset + len(page)
        has_more = next_offset < total
        now = now_epoch()
        return {
            "items": page,
            "data": page,
            "bots": page,
            "activity": page,
            "next_cursor": _encode_cursor(next_offset) if has_more else None,
            "has_more": has_more,
            "total": total,
            "counts": counts,
            "as_of": now,
            "generated_at": now,
            "approvals_available": False,
            "task_spend_available": False,
            "dependencies": {
                "approvals": "#39",
                "per_task_spend": "#43",
            },
        }

    @router.get("/mission-control/activity")
    async def get_mission_control_activity(
        request: Request,
        limit: int = Query(default=_DEFAULT_PAGE_LIMIT, ge=1, le=_MAX_PAGE_LIMIT),
        after: str | None = Query(default=None, max_length=256),
        cursor: str | None = Query(default=None, max_length=256),
        state: str | None = Query(default=None, max_length=128),
        filter: str | None = Query(default=None, max_length=128),
    ) -> dict[str, Any]:
        """Return one paginated batch of bot activity summaries."""
        return await _activity(
            request,
            limit=limit,
            after=after,
            cursor=cursor,
            state=state or filter,
        )

    @router.get("/mission-control")
    async def get_mission_control(
        request: Request,
        limit: int = Query(default=_DEFAULT_PAGE_LIMIT, ge=1, le=_MAX_PAGE_LIMIT),
        after: str | None = Query(default=None, max_length=256),
        cursor: str | None = Query(default=None, max_length=256),
        state: str | None = Query(default=None, max_length=128),
        filter: str | None = Query(default=None, max_length=128),
    ) -> dict[str, Any]:
        """Alias for ``GET /v1/mission-control/activity``."""
        return await _activity(
            request,
            limit=limit,
            after=after,
            cursor=cursor,
            state=state or filter,
        )

    @router.get("/bots/activity")
    async def get_bots_activity(
        request: Request,
        limit: int = Query(default=_DEFAULT_PAGE_LIMIT, ge=1, le=_MAX_PAGE_LIMIT),
        after: str | None = Query(default=None, max_length=256),
        cursor: str | None = Query(default=None, max_length=256),
        state: str | None = Query(default=None, max_length=128),
        filter: str | None = Query(default=None, max_length=128),
    ) -> dict[str, Any]:
        """Alias for ``GET /v1/mission-control/activity`` under the bots tree."""
        return await _activity(
            request,
            limit=limit,
            after=after,
            cursor=cursor,
            state=state or filter,
        )

    return router
