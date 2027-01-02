"""Monitor scheduler: due checks and missed schedules without replaying them."""

from __future__ import annotations

import asyncio

from omnigent.entities.monitor import Monitor
from omnigent.server.monitors.scheduler import MonitorScheduler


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
        "next_check_at": 1_700_000_600,
    }
    base.update(overrides)
    return Monitor(**base)  # type: ignore[arg-type]


class _FakeStore:
    def __init__(self, monitor: Monitor) -> None:
        self.monitor = monitor

    def list_active_scheduled_monitors(self) -> list[Monitor]:
        return [self.monitor]

    def get_monitor(self, monitor_id: str) -> Monitor | None:
        return self.monitor if self.monitor.id == monitor_id else None


def test_start_records_a_missed_schedule_and_arms_next_occurrence() -> None:
    monitor = _monitor(next_check_at=1_700_000_600)
    store = _FakeStore(monitor)
    missed: list[tuple[int, int]] = []
    scheduled: list[float] = []

    async def on_due(_monitor: Monitor, _observed: int) -> None:
        raise AssertionError("missed schedule must not run the check")

    async def on_missed(_monitor: Monitor, scheduled_at: int, observed: int) -> None:
        missed.append((scheduled_at, observed))
        monitor.next_check_at = 1_700_008_600
        store.monitor = monitor

    async def run() -> None:
        scheduler = MonitorScheduler(
            store,
            on_due,
            on_missed=on_missed,
            now=lambda: 1_700_005_000,
            schedule_call=lambda delay, factory: scheduled.append(delay) or object(),
            cancel_call=lambda _handle: None,
        )
        await scheduler.start()
        await scheduler.stop()

    asyncio.run(run())
    assert missed == [(1_700_000_600, 1_700_005_000)]
    assert scheduled == [3600.0]


def test_due_check_runs_and_rearms_from_refreshed_monitor() -> None:
    monitor = _monitor(next_check_at=1_700_001_000)
    store = _FakeStore(monitor)
    due: list[int] = []
    scheduled: list[float] = []
    handles: list[object] = []

    async def on_due(_monitor: Monitor, observed: int) -> None:
        due.append(observed)
        monitor.next_check_at = observed + 3600
        store.monitor = monitor

    async def run() -> None:
        scheduler = MonitorScheduler(
            store,
            on_due,
            now=lambda: 1_700_001_000,
            schedule_call=lambda delay, factory: (
                scheduled.append(delay) or handles.append(object()) or handles[-1]
            ),
            cancel_call=lambda _handle: None,
        )
        scheduler.register(_monitor(next_check_at=1_700_001_000))
        # Not started yet: register is a no-op.
        assert scheduled == []
        scheduler._started = True
        scheduler.register(_monitor(next_check_at=1_700_001_000))
        assert scheduled == [0.0]
        job = scheduler._jobs[monitor.id]
        await scheduler._tick(job)
        await scheduler.stop()

    asyncio.run(run())
    assert due == [1_700_001_000]
    assert scheduled == [0.0, 3600.0]
