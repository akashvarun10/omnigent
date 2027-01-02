"""Monitor service: validation, observation processing, alerts, and controls."""

from __future__ import annotations

import math
import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from omnigent.entities.monitor import (
    DELIVERY_DESTINATIONS,
    MONITOR_COMPARISONS,
    MONITOR_SOURCE_TYPES,
    Monitor,
    MonitorEvent,
    MonitorObservation,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.inbox_dedupe import InvalidLinkError, canonical_link, normalize_topic
from omnigent.server.monitors.engine import (
    NUMERIC_COMPARISONS,
    evaluate_observation,
    is_in_quiet_hours,
    next_check_time,
    quiet_hours_bounds,
)
from omnigent.server.monitors.sources import (
    MAX_PAYLOAD_BYTES,
    HttpFetcher,
    SourceObservation,
    fetch_source_observation,
    parse_source_payload,
    payload_or_data,
    validate_webhook_payload,
    verify_webhook_signature,
)
from omnigent.server.scheduled.rrule import RRuleValidationError, validate_rrule
from omnigent.stores.inbox_item_store import (
    DuplicateInboxItemError,
    InboxItemStore,
    NewInboxItem,
)
from omnigent.stores.monitor_store import MonitorStore

# Stable non-user agent id carried by monitor Inbox notifications.
MONITOR_AGENT_ID = uuid.uuid5(
    uuid.UUID("0f6a1c2e-7d4b-4b8d-9f3a-3c5d7e9a1b2c"), "proactive-monitor"
).hex
MAX_WEBHOOK_SECRET_CHARS = 256
MAX_COOLDOWN_SECONDS = 30 * 24 * 60 * 60


@dataclass(frozen=True)
class MonitorProcessResult:
    """Outcome of processing one observation."""

    observation: MonitorObservation
    duplicate: bool
    monitor: Monitor
    events: list[MonitorEvent] = field(default_factory=list)
    delivered_events: list[MonitorEvent] = field(default_factory=list)
    alerts: list[MonitorEvent] = field(default_factory=list)


def _invalid(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.INVALID_INPUT)


def _validate_timezone(name: str) -> str:
    if not isinstance(name, str) or not name or len(name) > 64:
        raise _invalid("timezone must be an IANA timezone name")
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise _invalid("timezone must be an IANA timezone name") from exc
    return name


def _validate_quiet_hours(
    quiet_hours: dict[str, Any] | None, timezone: str
) -> dict[str, Any] | None:
    if quiet_hours is None:
        return None
    if not isinstance(quiet_hours, dict):
        raise _invalid("quiet_hours must be an object with start and end")
    bounds = quiet_hours_bounds(quiet_hours)
    if bounds is None:
        raise _invalid("quiet_hours require HH:MM start and end that differ")
    normalized = {"start": quiet_hours["start"], "end": quiet_hours["end"]}
    if quiet_hours.get("timezone") is not None:
        normalized["timezone"] = _validate_timezone(str(quiet_hours["timezone"]))
    else:
        normalized["timezone"] = timezone
    return normalized


def _validate_delivery(delivery: dict[str, Any] | None) -> dict[str, Any]:
    if delivery is None:
        return {"destination": "inbox"}
    if not isinstance(delivery, dict):
        raise _invalid("delivery must be an object")
    destination = delivery.get("destination", "inbox")
    if destination not in DELIVERY_DESTINATIONS:
        raise _invalid(f"delivery destination must be one of {DELIVERY_DESTINATIONS}")
    return {**delivery, "destination": destination}


def _validate_threshold(comparison: str, threshold: Any) -> float | None:
    if comparison in NUMERIC_COMPARISONS:
        if isinstance(threshold, bool) or threshold is None:
            raise _invalid("this comparison requires a numeric threshold")
        try:
            value = float(threshold)
        except (TypeError, ValueError) as exc:
            raise _invalid("threshold must be a number") from exc
        if not math.isfinite(value):
            raise _invalid("threshold must be finite")
        return value
    if threshold is None:
        return None
    try:
        value = float(threshold)
    except (TypeError, ValueError) as exc:
        raise _invalid("threshold must be a number") from exc
    return value if math.isfinite(value) else None


class MonitorService:
    """Coordinates monitor persistence, source adapters, transitions, and delivery."""

    def __init__(
        self,
        store: MonitorStore,
        *,
        inbox_store: InboxItemStore | None = None,
        fetcher: HttpFetcher | None = None,
        clock: Any = time.time,
    ) -> None:
        self.store = store
        self.inbox_store = inbox_store
        self.fetcher = fetcher
        self.clock = clock

    def _now(self) -> int:
        return int(self.clock())

    def create_monitor(
        self,
        user_id: str,
        *,
        name: str,
        source_type: str,
        source_config: dict[str, Any] | None = None,
        extraction: dict[str, Any] | None = None,
        comparison: str,
        threshold: float | None = None,
        quiet_hours: dict[str, Any] | None = None,
        timezone: str = "UTC",
        cooldown_seconds: int = 0,
        delivery: dict[str, Any] | None = None,
        schedule_rrule: str | None = None,
        webhook_secret: str | None = None,
        now: int | None = None,
    ) -> Monitor:
        if not isinstance(name, str) or not name.strip() or len(name) > 256:
            raise _invalid("monitor name is required and must be at most 256 characters")
        name = name.strip()
        if source_type not in MONITOR_SOURCE_TYPES:
            raise _invalid(f"source_type must be one of {MONITOR_SOURCE_TYPES}")
        if not isinstance(source_config, dict):
            raise _invalid("source_config must be an object")
        if extraction is None:
            extraction = {}
        if not isinstance(extraction, dict):
            raise _invalid("extraction must be an object")
        if comparison not in MONITOR_COMPARISONS:
            raise _invalid(f"comparison must be one of {MONITOR_COMPARISONS}")
        threshold_value = _validate_threshold(comparison, threshold)
        timezone_value = _validate_timezone(timezone)
        quiet = _validate_quiet_hours(quiet_hours, timezone_value)
        if isinstance(cooldown_seconds, bool) or not isinstance(cooldown_seconds, int):
            raise _invalid("cooldown_seconds must be a non-negative integer")
        if cooldown_seconds < 0 or cooldown_seconds > MAX_COOLDOWN_SECONDS:
            raise _invalid("cooldown_seconds is out of range")
        delivery_value = _validate_delivery(delivery)
        if schedule_rrule is not None:
            try:
                validate_rrule(schedule_rrule)
            except RRuleValidationError as exc:
                raise _invalid(str(exc)) from exc
        if webhook_secret is not None:
            if not isinstance(webhook_secret, str) or len(webhook_secret) < 8:
                raise _invalid("webhook_secret must be at least 8 characters")
            if len(webhook_secret) > MAX_WEBHOOK_SECRET_CHARS:
                raise _invalid("webhook_secret is too long")
        if not schedule_rrule and not webhook_secret:
            raise _invalid("a monitor needs a schedule or a webhook secret")
        created_at = self._now() if now is None else int(now)
        monitor = Monitor(
            id=uuid.uuid4().hex,
            user_id=user_id,
            name=name,
            source_type=source_type,
            source_config=source_config,
            extraction=extraction,
            comparison=comparison,
            threshold=threshold_value,
            quiet_hours=quiet,
            timezone=timezone_value,
            cooldown_seconds=cooldown_seconds,
            delivery=delivery_value,
            schedule_rrule=schedule_rrule,
            webhook_secret=webhook_secret,
            next_check_at=None,
            created_at=created_at,
            updated_at=created_at,
            state="active",
            armed=True,
            condition_active=False,
        )
        if schedule_rrule:
            monitor.next_check_at = next_check_time(monitor, created_at)
        return self.store.create_monitor(monitor)

    def update_monitor(
        self,
        monitor: Monitor,
        changes: dict[str, Any],
        *,
        now: int | None = None,
    ) -> Monitor:
        allowed = {
            "name",
            "source_config",
            "extraction",
            "comparison",
            "threshold",
            "quiet_hours",
            "timezone",
            "cooldown_seconds",
            "delivery",
            "schedule_rrule",
            "state",
        }
        unknown = set(changes) - allowed
        if unknown:
            raise _invalid(f"cannot update monitor fields: {sorted(unknown)}")
        merged = Monitor(**{**monitor.__dict__, **changes})
        merged.name = merged.name.strip() if isinstance(merged.name, str) else merged.name
        if not merged.name or len(merged.name) > 256:
            raise _invalid("monitor name is required and must be at most 256 characters")
        if merged.comparison not in MONITOR_COMPARISONS:
            raise _invalid(f"comparison must be one of {MONITOR_COMPARISONS}")
        merged.threshold = _validate_threshold(merged.comparison, merged.threshold)
        merged.timezone = _validate_timezone(merged.timezone)
        merged.quiet_hours = _validate_quiet_hours(merged.quiet_hours, merged.timezone)
        if merged.state not in {"active", "paused"}:
            raise _invalid("state must be active or paused")
        if isinstance(merged.cooldown_seconds, bool) or not isinstance(
            merged.cooldown_seconds, int
        ):
            raise _invalid("cooldown_seconds must be a non-negative integer")
        if merged.cooldown_seconds < 0 or merged.cooldown_seconds > MAX_COOLDOWN_SECONDS:
            raise _invalid("cooldown_seconds is out of range")
        merged.delivery = _validate_delivery(merged.delivery)
        if merged.schedule_rrule is not None:
            try:
                validate_rrule(merged.schedule_rrule)
            except RRuleValidationError as exc:
                raise _invalid(str(exc)) from exc
        changed_at = self._now() if now is None else int(now)
        updates = dict(changes)
        updates["updated_at"] = changed_at
        if changes.get("state") == "paused":
            updates["next_check_at"] = None
        elif changes.get("state") == "active" or (
            "schedule_rrule" in changes and merged.state == "active"
        ):
            if merged.schedule_rrule:
                updates["next_check_at"] = next_check_time(merged, changed_at)
        return self.store.update_monitor(monitor.id, monitor.user_id, updates) or monitor

    def pause(self, monitor: Monitor, *, now: int | None = None) -> Monitor:
        return self.update_monitor(monitor, {"state": "paused"}, now=now)

    def resume(self, monitor: Monitor, *, now: int | None = None) -> Monitor:
        return self.update_monitor(monitor, {"state": "active"}, now=now)

    def delete_monitor(self, monitor: Monitor) -> bool:
        return self.store.delete_monitor(monitor.id, monitor.user_id)

    def process_observation(
        self,
        monitor: Monitor,
        source: SourceObservation,
        *,
        now: int | None = None,
        observation_key: str | None = None,
    ) -> MonitorProcessResult:
        """Persist one observation, evaluate transitions, and deliver due alerts."""
        current_time = self._now() if now is None else int(now)
        observed_at = current_time if source.observed_at is None else int(source.observed_at)
        dedupe_key = observation_key or (f"event:{source.event_id}" if source.event_id else None)
        observation = MonitorObservation(
            id=uuid.uuid4().hex,
            monitor_id=monitor.id,
            observed_at=observed_at,
            status=source.status,
            value=source.value,
            value_text=source.value_text,
            source_url=source.source_url,
            evidence=source.evidence or None,
            error=source.error,
            dedupe_key=dedupe_key,
            created_at=observed_at,
        )
        saved_observation, created = self.store.record_observation(observation)
        latest = self.store.get_monitor(monitor.id) or monitor
        if not created:
            return MonitorProcessResult(
                observation=saved_observation,
                duplicate=True,
                monitor=latest,
            )
        evaluation = evaluate_observation(
            latest,
            observation_id=saved_observation.id,
            status=source.status,
            value=source.value,
            value_text=source.value_text,
            observed_at=observed_at,
            error=source.error,
            source_url=source.source_url,
        )
        updated = (
            self.store.update_monitor(latest.id, latest.user_id, evaluation.changes()) or latest
        )
        if any(planned.kind == "recovery" for planned in evaluation.events):
            self.store.cancel_pending_events(latest.id)
        created_events: list[MonitorEvent] = []
        for planned in evaluation.events:
            event = MonitorEvent(
                id=uuid.uuid4().hex,
                monitor_id=latest.id,
                event_key=planned.event_key,
                kind=planned.kind,
                observed_at=planned.observed_at,
                created_at=current_time,
                previous_value=planned.previous_value,
                new_value=planned.new_value,
                threshold=planned.threshold,
                summary=planned.summary,
                source_url=planned.source_url,
                observation_id=planned.observation_id,
                delivery_status=planned.delivery_status,
                deliver_after=planned.deliver_after,
            )
            saved_event, event_created = self.store.create_event(event)
            if event_created:
                created_events.append(saved_event)
        delivered = self.deliver_due_events(updated, now=current_time)
        delivered_by_id = {event.id: event for event in delivered}
        refreshed_events = [delivered_by_id.get(event.id, event) for event in created_events]
        alerts = [event for event in refreshed_events if event.kind == "threshold_breach"]
        return MonitorProcessResult(
            observation=saved_observation,
            duplicate=False,
            monitor=self.store.get_monitor(latest.id) or updated,
            events=refreshed_events,
            delivered_events=delivered,
            alerts=alerts,
        )

    def deliver_due_events(
        self, monitor: Monitor, *, now: int | None = None
    ) -> list[MonitorEvent]:
        """Deliver pending alert events whose quiet-hours hold has ended."""
        current_time = self._now() if now is None else int(now)
        if is_in_quiet_hours(monitor.quiet_hours, monitor.timezone, current_time):
            return []
        pending = self.store.list_pending_events(monitor.id, now=current_time)
        delivered: list[MonitorEvent] = []
        for event in pending:
            if event.kind != "threshold_breach":
                self.store.update_event(event.id, {"delivery_status": "none"})
                continue
            updated = self._deliver_event(monitor, event, now=current_time)
            if updated is not None and updated.delivery_status in {"delivered", "dry_run"}:
                delivered.append(updated)
        return delivered

    def _deliver_event(
        self, monitor: Monitor, event: MonitorEvent, *, now: int
    ) -> MonitorEvent | None:
        destination = monitor.delivery.get("destination", "inbox")
        if destination == "dry_run":
            return self.store.update_event(
                event.id, {"delivery_status": "dry_run", "delivered_at": now}
            )
        if destination != "inbox" or self.inbox_store is None:
            return self.store.update_event(
                event.id,
                {
                    "delivery_status": "failed",
                    "delivery_error": "Inbox delivery is not configured",
                },
            )
        links: list[dict[str, Any]] = []
        primary_link: str | None = None
        if event.source_url:
            links.append({"type": "url", "ref": event.source_url, "label": "Source"})
            try:
                primary_link = canonical_link(links[0])
            except InvalidLinkError:
                links = []
                primary_link = None
        topic = normalize_topic(f"monitor-{monitor.id}")[:128]
        summary = event.summary or f"{monitor.name} changed"
        title = f"{monitor.name}: change detected"[:200]
        body_md = summary[:8000]
        if links:
            body_md = f"{body_md}\n\n[Open source]({links[0]['ref']})"
        item = NewInboxItem(
            user_id=monitor.user_id,
            source_session_id=monitor.id,
            agent_id=MONITOR_AGENT_ID,
            kind="info",
            title=title,
            body_md=body_md,
            links=links,
            actions=[],
            media=[],
            primary_link=primary_link,
            topic=topic,
            dedupe_key=f"server:monitor:{monitor.id}:{event.id}"[:126],
        )
        try:
            created = self.inbox_store.create(item)
        except DuplicateInboxItemError:
            existing = self.inbox_store.get_by_dedupe_key(monitor.user_id, item.dedupe_key)
            if existing is None:
                return self.store.update_event(
                    event.id,
                    {"delivery_status": "failed", "delivery_error": "duplicate alert item"},
                )
            return self.store.update_event(
                event.id,
                {
                    "delivery_status": "delivered",
                    "delivered_at": now,
                    "inbox_item_id": existing.id,
                },
            )
        except Exception as exc:  # noqa: BLE001 - delivery failure is recorded on the event
            return self.store.update_event(
                event.id,
                {"delivery_status": "failed", "delivery_error": str(exc)[:1024]},
            )
        return self.store.update_event(
            event.id,
            {
                "delivery_status": "delivered",
                "delivered_at": now,
                "inbox_item_id": created.id,
            },
        )

    def run_check(self, monitor: Monitor, *, now: int | None = None) -> MonitorProcessResult:
        """Fetch the monitor's source now, process it, and schedule the next check."""
        current_time = self._now() if now is None else int(now)
        source = fetch_source_observation(monitor, fetcher=self.fetcher, now=current_time)
        result = self.process_observation(monitor, source, now=current_time)
        if monitor.schedule_rrule:
            next_at = next_check_time(result.monitor, current_time)
            self.store.update_monitor(
                monitor.id,
                monitor.user_id,
                {"next_check_at": next_at, "updated_at": current_time},
            )
            result = MonitorProcessResult(
                observation=result.observation,
                duplicate=result.duplicate,
                monitor=self.store.get_monitor(monitor.id) or result.monitor,
                events=result.events,
                delivered_events=result.delivered_events,
                alerts=result.alerts,
            )
        return result

    def test_monitor(
        self,
        monitor: Monitor,
        *,
        payload: Any | None = None,
        status: str = "ok",
        value: float | None = None,
        value_text: str | None = None,
        source_url: str | None = None,
        error: str | None = None,
        observed_at: int | None = None,
        now: int | None = None,
    ) -> dict[str, Any]:
        """Evaluate synthetic input without changing state or sending notifications."""
        current_time = self._now() if now is None else int(now)
        observed = current_time if observed_at is None else int(observed_at)
        if payload is not None:
            source = parse_source_payload(monitor, payload, now=observed, source_url=source_url)
        else:
            source = SourceObservation(
                status=status,
                value=value,
                value_text=value_text,
                source_url=source_url,
                error=error,
                observed_at=observed,
            )
        evaluation = evaluate_observation(
            monitor,
            observation_id="test",
            status=source.status,
            value=source.value,
            value_text=source.value_text,
            observed_at=observed,
            error=source.error,
            source_url=source.source_url,
        )
        alerts = [
            event
            for event in evaluation.events
            if event.kind == "threshold_breach"
            and event.delivery_status not in {"suppressed_cooldown"}
        ]
        return {
            "status": source.status,
            "value": source.value,
            "value_text": source.value_text,
            "would_alert": bool(alerts),
            "summary": alerts[0].summary if alerts else None,
            "events": [
                {
                    "kind": event.kind,
                    "delivery_status": event.delivery_status,
                    "summary": event.summary,
                }
                for event in evaluation.events
            ],
            "quiet_hours": is_in_quiet_hours(monitor.quiet_hours, monitor.timezone, observed),
        }

    def record_missed_schedule(
        self, monitor: Monitor, *, scheduled_at: int, now: int | None = None
    ) -> MonitorEvent:
        """Record a skipped missed schedule and advance the next check."""
        current_time = self._now() if now is None else int(now)
        from omnigent.server.monitors.engine import missed_schedule_event

        planned = missed_schedule_event(
            monitor, scheduled_at=scheduled_at, observed_at=current_time
        )
        event = MonitorEvent(
            id=uuid.uuid4().hex,
            monitor_id=monitor.id,
            event_key=planned.event_key,
            kind=planned.kind,
            observed_at=planned.observed_at,
            created_at=current_time,
            previous_value=planned.previous_value,
            new_value=planned.new_value,
            threshold=planned.threshold,
            summary=planned.summary,
            source_url=planned.source_url,
            observation_id=None,
            delivery_status=planned.delivery_status,
        )
        saved, _ = self.store.create_event(event)
        next_at = next_check_time(monitor, current_time)
        self.store.update_monitor(
            monitor.id,
            monitor.user_id,
            {"next_check_at": next_at, "updated_at": current_time},
        )
        return saved

    def ingest_webhook(
        self,
        monitor: Monitor,
        raw_body: bytes,
        *,
        signature: str | None,
        now: int | None = None,
        header_event_id: str | None = None,
    ) -> MonitorProcessResult:
        """Validate and ingest one webhook delivery for a webhook monitor."""
        if monitor.source_type not in {"price", "website", "github", "email", "generic"}:
            raise _invalid("unsupported monitor source")
        if not monitor.webhook_secret:
            raise OmnigentError("webhook is not configured", code=ErrorCode.NOT_FOUND)
        if len(raw_body) > MAX_PAYLOAD_BYTES:
            raise _invalid("webhook body is too large")
        if not verify_webhook_signature(monitor.webhook_secret, raw_body, signature):
            raise OmnigentError("invalid webhook signature", code=ErrorCode.FORBIDDEN)
        try:
            import json

            parsed = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise _invalid("webhook body must be valid JSON") from exc
        try:
            body, event_id = validate_webhook_payload(parsed)
        except ValueError as exc:
            raise _invalid(str(exc)) from exc
        if header_event_id is not None and header_event_id != event_id:
            raise _invalid("webhook event id header does not match the signed payload")
        current_time = self._now() if now is None else int(now)
        observed_at = body.get("observed_at", current_time)
        source_url = body.get("source_url")
        content = payload_or_data(body)
        extraction = monitor.extraction if isinstance(monitor.extraction, dict) else {}
        path = extraction.get("json_path") or extraction.get("field")
        if (
            monitor.source_type == "generic"
            and isinstance(path, str)
            and (path in {"content", "payload"} or path.startswith(("content.", "payload.")))
        ):
            content = body
        source = parse_source_payload(
            monitor,
            content,
            now=int(observed_at),
            source_url=source_url if isinstance(source_url, str) else None,
            event_id=event_id,
        )
        return self.process_observation(
            monitor,
            source,
            now=current_time,
            observation_key=f"event:{event_id}",
        )
