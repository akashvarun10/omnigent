"""Proactive monitor entities: monitored sources, observations, and alert events.

A monitor watches one source (for example a price page) on a schedule or through
a validated webhook, extracts a normalized value, and delivers an alert when
its comparison rule changes meaningfully. Observations retain source evidence,
and the monitor row keeps the last successful value separate from the latest
check status so a failed or blocked fetch never overwrites good data.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, get_args

MonitorSourceType = Literal["price", "website", "github", "email", "generic"]
MONITOR_SOURCE_TYPES: tuple[str, ...] = get_args(MonitorSourceType)

MonitorComparison = Literal[
    "below", "above", "at_or_below", "at_or_above", "equals", "changed", "exists"
]
MONITOR_COMPARISONS: tuple[str, ...] = get_args(MonitorComparison)

MonitorState = Literal["active", "paused"]
MONITOR_STATES: tuple[str, ...] = get_args(MonitorState)

ObservationStatus = Literal["ok", "unavailable", "error", "blocked"]
OBSERVATION_STATUSES: tuple[str, ...] = get_args(ObservationStatus)

MonitorEventKind = Literal["threshold_breach", "recovery", "check_failed", "missed_schedule"]
DeliveryStatus = Literal[
    "pending", "delivered", "dry_run", "suppressed_cooldown", "suppressed_quiet", "failed", "none"
]
DELIVERY_DESTINATIONS: tuple[str, ...] = ("inbox", "dry_run")

MAX_MONITOR_NAME_CHARS = 256
MAX_MONITOR_URL_CHARS = 2048
MAX_MONITOR_ERROR_CHARS = 1024
MAX_MONITOR_SUMMARY_CHARS = 1024


@dataclass
class Monitor:
    """A saved monitor definition and its latest evaluation state."""

    id: str
    user_id: str
    name: str
    source_type: str
    source_config: dict[str, Any]
    extraction: dict[str, Any]
    comparison: str
    threshold: float | None
    quiet_hours: dict[str, str] | None
    timezone: str
    cooldown_seconds: int
    delivery: dict[str, Any]
    schedule_rrule: str | None
    created_at: int
    workspace_id: int = 0
    webhook_secret: str | None = None
    next_check_at: int | None = None
    state: str = "active"
    updated_at: int | None = None
    last_check_at: int | None = None
    last_status: str | None = None
    last_error: str | None = None
    last_value: float | None = None
    last_value_text: str | None = None
    last_successful_at: int | None = None
    condition_active: bool = False
    armed: bool = True
    last_alerted_at: int | None = None


@dataclass
class MonitorObservation:
    """One normalized check result with timestamp and source evidence."""

    id: str
    monitor_id: str
    observed_at: int
    status: str
    value: float | None = None
    value_text: str | None = None
    source_url: str | None = None
    evidence: dict[str, Any] | None = None
    error: str | None = None
    dedupe_key: str | None = None
    created_at: int = 0
    workspace_id: int = 0


@dataclass
class MonitorEvent:
    """One state transition or alert for a monitor, deduplicated by event key."""

    id: str
    monitor_id: str
    event_key: str
    kind: str
    observed_at: int
    created_at: int
    previous_value: float | None = None
    new_value: float | None = None
    threshold: float | None = None
    summary: str | None = None
    source_url: str | None = None
    observation_id: str | None = None
    delivery_status: str = "pending"
    delivered_at: int | None = None
    deliver_after: int | None = None
    inbox_item_id: str | None = None
    delivery_error: str | None = None
    workspace_id: int = 0
