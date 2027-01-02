"""Deterministic monitor evaluation: comparisons, transitions, quiet hours, schedules."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from omnigent.entities.monitor import (
    MAX_MONITOR_SUMMARY_CHARS,
    Monitor,
)
from omnigent.server.scheduled.rrule import (
    RRuleSearchError,
    RRuleValidationError,
    get_next_fire_time,
)

_UTC = ZoneInfo("UTC")
NUMERIC_COMPARISONS = frozenset({"below", "above", "at_or_below", "at_or_above", "equals"})
MISSED_SCHEDULE_GRACE_SECONDS = 60


@dataclass(frozen=True)
class PlannedEvent:
    """An event the evaluation wants recorded, before persistence/delivery."""

    event_key: str
    kind: str
    observed_at: int
    previous_value: float | None
    new_value: float | None
    threshold: float | None
    summary: str
    source_url: str | None
    observation_id: str | None
    delivery_status: str
    deliver_after: int | None = None


@dataclass(frozen=True)
class MonitorEvaluation:
    """Updated monitor state derived from one observation."""

    last_check_at: int
    last_status: str
    last_error: str | None
    last_value: float | None
    last_value_text: str | None
    last_successful_at: int | None
    condition_active: bool
    armed: bool
    last_alerted_at: int | None
    events: tuple[PlannedEvent, ...]

    def changes(self) -> dict[str, Any]:
        """Column change map for :meth:`MonitorStore.update_monitor`."""
        return {
            "last_check_at": self.last_check_at,
            "last_status": self.last_status,
            "last_error": self.last_error,
            "last_value": self.last_value,
            "last_value_text": self.last_value_text,
            "last_successful_at": self.last_successful_at,
            "condition_active": self.condition_active,
            "armed": self.armed,
            "last_alerted_at": self.last_alerted_at,
        }


def resolve_monitor_timezone(name: str | None) -> ZoneInfo:
    """Resolve an IANA timezone, defaulting to UTC when missing or unknown."""
    if not name:
        return _UTC
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return _UTC


def _parse_hhmm(value: object) -> int | None:
    if not isinstance(value, str):
        return None
    parts = value.strip().split(":")
    if len(parts) != 2:
        return None
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except ValueError:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute


def quiet_hours_bounds(quiet_hours: dict[str, Any] | None) -> tuple[int, int] | None:
    """Return normalized ``(start_minute, end_minute)`` or ``None``."""
    if not quiet_hours:
        return None
    start = _parse_hhmm(quiet_hours.get("start"))
    end = _parse_hhmm(quiet_hours.get("end"))
    if start is None or end is None or start == end:
        return None
    return start, end


def is_in_quiet_hours(
    quiet_hours: dict[str, Any] | None, timezone: str | None, epoch: int
) -> bool:
    """Whether *epoch* falls inside the monitor's local quiet hours."""
    bounds = quiet_hours_bounds(quiet_hours)
    if bounds is None:
        return False
    tz_name = quiet_hours.get("timezone") if isinstance(quiet_hours, dict) else None
    tz = resolve_monitor_timezone(tz_name if isinstance(tz_name, str) and tz_name else timezone)
    local = datetime.fromtimestamp(epoch, tz)
    minute = local.hour * 60 + local.minute
    start, end = bounds
    if start < end:
        return start <= minute < end
    return minute >= start or minute < end


def quiet_hours_end_epoch(
    quiet_hours: dict[str, Any] | None, timezone: str | None, epoch: int
) -> int | None:
    """Return the epoch when the quiet window containing *epoch* ends."""
    bounds = quiet_hours_bounds(quiet_hours)
    if bounds is None or not is_in_quiet_hours(quiet_hours, timezone, epoch):
        return None
    tz_name = quiet_hours.get("timezone") if isinstance(quiet_hours, dict) else None
    tz = resolve_monitor_timezone(tz_name if isinstance(tz_name, str) and tz_name else timezone)
    local = datetime.fromtimestamp(epoch, tz)
    _start, end = bounds
    end_hour, end_minute = divmod(end, 60)
    candidate = local.replace(hour=end_hour, minute=end_minute, second=0, microsecond=0)
    if candidate <= local:
        candidate = candidate + timedelta(days=1)
    return int(candidate.timestamp())


def _text_equal(left: str | None, right: str | None) -> bool:
    return (left or "").strip() == (right or "").strip()


def condition_matches(
    monitor: Monitor,
    value: float | None,
    value_text: str | None,
    previous_value: float | None,
    previous_text: str | None,
) -> bool:
    """Evaluate the monitor's comparison rule against the normalized value."""
    comparison = monitor.comparison
    threshold = monitor.threshold
    if comparison in NUMERIC_COMPARISONS:
        if value is None or threshold is None:
            return False
        if comparison == "below":
            return value < threshold
        if comparison == "above":
            return value > threshold
        if comparison == "at_or_below":
            return value <= threshold
        if comparison == "at_or_above":
            return value >= threshold
        return abs(value - threshold) <= 1e-9
    if comparison == "changed":
        if previous_value is None and previous_text is None:
            return False
        if value is not None and previous_value is not None:
            return abs(value - previous_value) > 1e-9
        return not _text_equal(value_text, previous_text)
    if comparison == "exists":
        return value is not None or bool((value_text or "").strip())
    return False


def format_monitor_value(monitor: Monitor, value: float | None, value_text: str | None) -> str:
    """Render a value concisely for an alert summary."""
    if value is not None:
        if monitor.source_type == "price":
            symbol = monitor.source_config.get("currency_symbol", "$")
            return f"{symbol}{value:.2f}"
        return f"{value:g}"
    return (value_text or "n/a")[:200]


def _comparison_phrase(monitor: Monitor) -> str:
    threshold = format_monitor_value(monitor, monitor.threshold, None)
    phrases = {
        "below": f"below {threshold}",
        "above": f"above {threshold}",
        "at_or_below": f"at or below {threshold}",
        "at_or_above": f"at or above {threshold}",
        "equals": f"equal to {threshold}",
        "changed": "changed",
        "exists": "present",
    }
    return phrases.get(monitor.comparison, monitor.comparison)


def _summary(
    monitor: Monitor,
    kind: str,
    previous_value: float | None,
    previous_text: str | None,
    new_value: float | None,
    new_text: str | None,
    source_url: str | None,
) -> str:
    previous = format_monitor_value(monitor, previous_value, previous_text)
    current = format_monitor_value(monitor, new_value, new_text)
    if kind == "threshold_breach":
        text = f"{monitor.name}: {previous} -> {current} ({_comparison_phrase(monitor)})"
    elif kind == "recovery":
        text = f"{monitor.name}: recovered ({previous} -> {current})"
    elif kind == "missed_schedule":
        text = f"{monitor.name}: missed scheduled check"
    else:
        text = f"{monitor.name}: {previous} -> {current}"
    if source_url:
        text = f"{text}. Source: {source_url}"
    return text[:MAX_MONITOR_SUMMARY_CHARS]


def evaluate_observation(
    monitor: Monitor,
    *,
    observation_id: str,
    status: str,
    value: float | None,
    value_text: str | None,
    observed_at: int,
    error: str | None,
    source_url: str | None,
) -> MonitorEvaluation:
    """Compute the next monitor state and any transition events for one observation."""
    if status != "ok":
        return MonitorEvaluation(
            last_check_at=observed_at,
            last_status=status,
            last_error=(error or status)[:1024],
            last_value=monitor.last_value,
            last_value_text=monitor.last_value_text,
            last_successful_at=monitor.last_successful_at,
            condition_active=monitor.condition_active,
            armed=monitor.armed,
            last_alerted_at=monitor.last_alerted_at,
            events=(),
        )

    previous_value = monitor.last_value
    previous_text = monitor.last_value_text
    matched = condition_matches(monitor, value, value_text, previous_value, previous_text)
    condition_active = monitor.condition_active
    armed = monitor.armed
    last_alerted_at = monitor.last_alerted_at
    events: list[PlannedEvent] = []
    seed = f"{observation_id}"

    if matched and not condition_active:
        condition_active = True
        can_alert = armed and (
            monitor.cooldown_seconds <= 0
            or last_alerted_at is None
            or observed_at - last_alerted_at >= monitor.cooldown_seconds
        )
        if can_alert:
            summary = _summary(
                monitor,
                "threshold_breach",
                previous_value,
                previous_text,
                value,
                value_text,
                source_url,
            )
            quiet_end = quiet_hours_end_epoch(monitor.quiet_hours, monitor.timezone, observed_at)
            events.append(
                PlannedEvent(
                    event_key=f"threshold_breach:{seed}",
                    kind="threshold_breach",
                    observed_at=observed_at,
                    previous_value=previous_value,
                    new_value=value,
                    threshold=monitor.threshold,
                    summary=summary,
                    source_url=source_url,
                    observation_id=observation_id,
                    delivery_status="pending",
                    deliver_after=quiet_end if quiet_end is not None else observed_at,
                )
            )
            armed = False
            last_alerted_at = observed_at
        elif not armed:
            # Already alerted in this condition cycle; repeated readings stay quiet.
            armed = False
        else:
            # Cooldown suppressed this crossing; keep the monitor disarmed until recovery.
            summary = _summary(
                monitor,
                "threshold_breach",
                previous_value,
                previous_text,
                value,
                value_text,
                source_url,
            )
            events.append(
                PlannedEvent(
                    event_key=f"threshold_breach:{seed}",
                    kind="threshold_breach",
                    observed_at=observed_at,
                    previous_value=previous_value,
                    new_value=value,
                    threshold=monitor.threshold,
                    summary=summary,
                    source_url=source_url,
                    observation_id=observation_id,
                    delivery_status="suppressed_cooldown",
                )
            )
            armed = False
    elif not matched and condition_active:
        condition_active = False
        armed = True
        events.append(
            PlannedEvent(
                event_key=f"recovery:{seed}",
                kind="recovery",
                observed_at=observed_at,
                previous_value=previous_value,
                new_value=value,
                threshold=monitor.threshold,
                summary=_summary(
                    monitor,
                    "recovery",
                    previous_value,
                    previous_text,
                    value,
                    value_text,
                    source_url,
                ),
                source_url=source_url,
                observation_id=observation_id,
                delivery_status="none",
            )
        )
    elif not matched:
        # A fresh observation outside the condition keeps the monitor rearmed.
        armed = True

    return MonitorEvaluation(
        last_check_at=observed_at,
        last_status="ok",
        last_error=None,
        last_value=value,
        last_value_text=value_text,
        last_successful_at=observed_at,
        condition_active=condition_active,
        armed=armed,
        last_alerted_at=last_alerted_at,
        events=tuple(events),
    )


def missed_schedule_event(
    monitor: Monitor, *, scheduled_at: int, observed_at: int
) -> PlannedEvent:
    """A non-delivered history event recording a skipped missed schedule."""
    return PlannedEvent(
        event_key=f"missed_schedule:{scheduled_at}",
        kind="missed_schedule",
        observed_at=observed_at,
        previous_value=monitor.last_value,
        new_value=None,
        threshold=monitor.threshold,
        summary=_summary(
            monitor,
            "missed_schedule",
            monitor.last_value,
            monitor.last_value_text,
            None,
            None,
            None,
        ),
        source_url=None,
        observation_id=None,
        delivery_status="none",
    )


def next_check_time(monitor: Monitor, after: int) -> int | None:
    """Return the next scheduled check epoch after *after* in the monitor timezone."""
    if monitor.state != "active" or not monitor.schedule_rrule:
        return None
    timezone = resolve_monitor_timezone(monitor.timezone)
    try:
        occurrence = get_next_fire_time(
            monitor.schedule_rrule,
            datetime.fromtimestamp(after, _UTC),
            timezone,
            anchor=datetime.fromtimestamp(monitor.created_at, _UTC),
        )
    except (RRuleSearchError, RRuleValidationError):
        return None
    return int(occurrence.timestamp()) if occurrence is not None else None


def is_missed_schedule(
    monitor: Monitor,
    *,
    now: int,
    grace_seconds: int = MISSED_SCHEDULE_GRACE_SECONDS,
) -> bool:
    """Whether the monitor's stored next check is already past the grace window."""
    return monitor.next_check_at is not None and monitor.next_check_at < now - grace_seconds
