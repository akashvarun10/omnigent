"""Pure monitor evaluation: transitions, cooldown, quiet hours, and schedules."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from omnigent.entities.monitor import Monitor
from omnigent.server.monitors.engine import (
    evaluate_observation,
    is_in_quiet_hours,
    is_missed_schedule,
    next_check_time,
    quiet_hours_end_epoch,
)


def _monitor(**overrides: object) -> Monitor:
    base = {
        "id": "1" * 32,
        "user_id": "local",
        "name": "Price",
        "source_type": "price",
        "source_config": {"url": "https://example.com/item"},
        "extraction": {},
        "comparison": "below",
        "threshold": 45.0,
        "quiet_hours": None,
        "timezone": "UTC",
        "cooldown_seconds": 0,
        "delivery": {"destination": "dry_run"},
        "schedule_rrule": "FREQ=HOURLY",
        "created_at": 1_700_000_000,
    }
    base.update(overrides)
    return Monitor(**base)  # type: ignore[arg-type]


def _apply(monitor: Monitor, value: float | None, t: int, *, status: str = "ok"):
    evaluation = evaluate_observation(
        monitor,
        observation_id=f"obs-{t}",
        status=status,
        value=value,
        value_text=None,
        observed_at=t,
        error=None if status == "ok" else "check failed",
        source_url="https://example.com/item",
    )
    changes = evaluation.changes()
    return Monitor(**{**monitor.__dict__, **changes}), evaluation


def test_threshold_sequence_alerts_on_crossings_and_rearms_after_recovery() -> None:
    monitor = _monitor()
    t = 1_700_000_100
    alerts: list[int] = []
    events: list[str] = []
    for value, status in (
        (55.0, "ok"),
        (44.0, "ok"),
        (44.0, "ok"),
        (None, "unavailable"),
        (48.0, "ok"),
        (43.0, "ok"),
    ):
        t += 60
        monitor, evaluation = _apply(monitor, value, t, status=status)
        events.extend(event.kind for event in evaluation.events)
        alerts.extend(
            event.kind for event in evaluation.events if event.kind == "threshold_breach"
        )
        if status == "unavailable":
            assert monitor.last_value == 44.0
            assert monitor.last_status == "unavailable"
            assert monitor.last_error == "check failed"
    assert len(alerts) == 2
    assert events == ["threshold_breach", "recovery", "threshold_breach"]


def test_same_value_does_not_repeat_or_change_last_successful_value() -> None:
    monitor = _monitor()
    monitor, _ = _apply(monitor, 44.0, 100)
    assert monitor.condition_active is True
    assert monitor.armed is False
    monitor, evaluation = _apply(monitor, 44.0, 160)
    assert evaluation.events == ()
    assert monitor.last_value == 44.0


def test_cooldown_suppresses_a_crossing_until_after_recovery_and_window() -> None:
    monitor = _monitor(cooldown_seconds=3600)
    monitor, first = _apply(monitor, 44.0, 1000)
    assert [event.kind for event in first.events] == ["threshold_breach"]
    assert first.events[0].delivery_status == "pending"
    monitor, _ = _apply(monitor, 48.0, 1100)
    assert monitor.armed is True
    monitor, suppressed = _apply(monitor, 43.0, 1200)
    assert [event.delivery_status for event in suppressed.events] == ["suppressed_cooldown"]
    assert monitor.last_alerted_at == 1000
    monitor, _ = _apply(monitor, 48.0, 1300)
    monitor, later = _apply(monitor, 43.0, 5000)
    assert [event.delivery_status for event in later.events] == ["pending"]
    assert monitor.last_alerted_at == 5000


def test_quiet_hours_hold_until_local_end_and_support_overnight_windows() -> None:
    tz = ZoneInfo("America/New_York")
    # 2026-01-15 23:00 in New York.
    night = int(datetime(2026, 1, 15, 23, 0, tzinfo=tz).timestamp())
    quiet = {"start": "22:00", "end": "07:00", "timezone": "America/New_York"}
    assert is_in_quiet_hours(quiet, "UTC", night)
    end = quiet_hours_end_epoch(quiet, "UTC", night)
    assert end == int(datetime(2026, 1, 16, 7, 0, tzinfo=tz).timestamp())
    day = int(datetime(2026, 1, 16, 7, 1, tzinfo=tz).timestamp())
    assert not is_in_quiet_hours(quiet, "UTC", day)


def test_quiet_hours_produce_pending_event_with_deliver_after() -> None:
    tz = ZoneInfo("America/New_York")
    night = int(datetime(2026, 1, 15, 23, 0, tzinfo=tz).timestamp())
    monitor = _monitor(
        timezone="America/New_York",
        quiet_hours={"start": "22:00", "end": "07:00"},
    )
    monitor, evaluation = _apply(monitor, 44.0, night)
    assert evaluation.events[0].delivery_status == "pending"
    assert evaluation.events[0].deliver_after == int(
        datetime(2026, 1, 16, 7, 0, tzinfo=tz).timestamp()
    )


def test_next_check_time_uses_monitor_timezone_and_missed_schedule_detects_late_checks() -> None:
    tz = ZoneInfo("America/Los_Angeles")
    created = int(datetime(2026, 1, 15, 8, 0, tzinfo=tz).timestamp())
    monitor = _monitor(
        timezone="America/Los_Angeles",
        schedule_rrule="FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=9;BYMINUTE=0",
        created_at=created,
    )
    next_at = next_check_time(monitor, created)
    assert next_at is not None
    assert datetime.fromtimestamp(next_at, tz).strftime("%Y-%m-%d %H:%M") == "2026-01-15 09:00"
    assert not is_missed_schedule(monitor, now=next_at, grace_seconds=60)
    assert is_missed_schedule(_monitor(next_check_at=next_at), now=next_at + 120, grace_seconds=60)
