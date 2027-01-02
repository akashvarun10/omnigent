"""In-process scheduler for monitor checks with missed-schedule handling."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from omnigent.entities.monitor import Monitor
from omnigent.server.monitors.engine import (
    MISSED_SCHEDULE_GRACE_SECONDS,
    is_missed_schedule,
    next_check_time,
)

_logger = logging.getLogger(__name__)

_MAX_TIMER_DELAY_S = 24 * 24 * 60 * 60
_DUE_TOLERANCE_S = 1.0


class _MonitorSource(Protocol):
    def list_active_scheduled_monitors(self) -> list[Monitor]: ...
    def get_monitor(self, monitor_id: str) -> Monitor | None: ...


OnDue = Callable[[Monitor, int], Awaitable[None]]
OnMissed = Callable[[Monitor, int, int], Awaitable[None]]


@dataclass
class _Job:
    monitor_id: str
    snapshot: Monitor
    next_check_at: int | None = None
    timer: Any = None
    running: bool = False


class MonitorScheduler:
    """Arm one timer per active scheduled monitor and run checks when due."""

    def __init__(
        self,
        store: _MonitorSource,
        on_due: OnDue,
        *,
        on_missed: OnMissed | None = None,
        now: Callable[[], float] = time.time,
        schedule_call: Callable[[float, Callable[[], Any]], Any] | None = None,
        cancel_call: Callable[[Any], None] | None = None,
    ) -> None:
        self._store = store
        self._on_due = on_due
        self._on_missed = on_missed
        self._now = now
        self._schedule_call = schedule_call or _default_schedule_call
        self._cancel_call = cancel_call or _default_cancel_call
        self._jobs: dict[str, _Job] = {}
        self._started = False
        self._changes: set[str] | None = None

    async def start(self) -> None:
        """Load active scheduled monitors and arm their timers."""
        if self._started:
            return
        changed: set[str] = set()
        self._changes = changed
        monitors = await asyncio.to_thread(self._store.list_active_scheduled_monitors)
        if self._changes is not changed:
            return
        observed = int(self._now())
        for monitor in monitors:
            if monitor.id in changed:
                continue
            try:
                await self._register_loaded(monitor, observed)
            except Exception:
                _logger.warning("monitor %s could not be scheduled", monitor.id, exc_info=True)
        self._started = True

    async def stop(self) -> None:
        """Cancel all armed monitor timers."""
        for job in list(self._jobs.values()):
            self._cancel_job(job)
        self._jobs.clear()
        self._started = False
        self._changes = None

    def register(self, monitor: Monitor) -> None:
        """Register or replace a monitor's timer after a route write."""
        if self._changes is not None:
            self._changes.add(monitor.id)
        self._drop(monitor.id)
        if not self._started:
            return
        if monitor.state != "active" or not monitor.schedule_rrule:
            return
        observed = int(self._now())
        job = _Job(monitor_id=monitor.id, snapshot=monitor)
        job.next_check_at = monitor.next_check_at
        self._jobs[monitor.id] = job
        if job.next_check_at is None:
            job.next_check_at = next_check_time(monitor, observed)
        if job.next_check_at is not None:
            self._arm(job, observed)

    def unregister(self, monitor_id: str) -> None:
        """Remove a monitor's timer."""
        if self._changes is not None:
            self._changes.add(monitor_id)
        self._drop(monitor_id)

    def _drop(self, monitor_id: str) -> None:
        job = self._jobs.pop(monitor_id, None)
        if job is not None:
            self._cancel_job(job)

    def _cancel_job(self, job: _Job) -> None:
        if job.timer is not None:
            self._cancel_call(job.timer)
            job.timer = None

    async def _register_loaded(self, monitor: Monitor, observed: int) -> None:
        if monitor.state != "active" or not monitor.schedule_rrule:
            return
        scheduled_at = monitor.next_check_at
        if scheduled_at is not None and is_missed_schedule(
            monitor, now=observed, grace_seconds=MISSED_SCHEDULE_GRACE_SECONDS
        ):
            if self._on_missed is not None:
                await self._on_missed(monitor, scheduled_at, observed)
            refreshed = await asyncio.to_thread(self._store.get_monitor, monitor.id)
            monitor = refreshed or monitor
        job = _Job(monitor_id=monitor.id, snapshot=monitor)
        job.next_check_at = monitor.next_check_at or next_check_time(monitor, observed)
        self._jobs[monitor.id] = job
        if job.next_check_at is not None:
            self._arm(job, observed)

    def _arm(self, job: _Job, observed: int) -> None:
        if job.next_check_at is None:
            return
        delay = max(0.0, float(job.next_check_at - observed))
        delay = min(delay, float(_MAX_TIMER_DELAY_S))
        job.timer = self._schedule_call(delay, lambda: self._tick(job))

    async def _tick(self, job: _Job) -> None:
        if job.running or self._jobs.get(job.monitor_id) is not job:
            return
        job.timer = None
        if job.next_check_at is None:
            return
        observed = int(self._now())
        if observed + _DUE_TOLERANCE_S < job.next_check_at:
            self._arm(job, observed)
            return
        if observed > job.next_check_at + MISSED_SCHEDULE_GRACE_SECONDS:
            if self._on_missed is not None:
                await self._on_missed(job.snapshot, job.next_check_at, observed)
        else:
            job.running = True
            try:
                await self._on_due(job.snapshot, observed)
            except Exception:
                _logger.exception("monitor %s check failed", job.monitor_id)
            finally:
                job.running = False
        refreshed = await asyncio.to_thread(self._store.get_monitor, job.monitor_id)
        if refreshed is None:
            self._drop(job.monitor_id)
            return
        job.snapshot = refreshed
        job.next_check_at = refreshed.next_check_at or next_check_time(refreshed, observed)
        if refreshed.state == "active" and refreshed.schedule_rrule and job.next_check_at:
            self._arm(job, observed)
        else:
            self._drop(job.monitor_id)


def _default_schedule_call(delay: float, factory: Callable[[], Any]) -> Any:
    loop = asyncio.get_running_loop()
    return loop.call_later(delay, lambda: asyncio.create_task(factory()))


def _default_cancel_call(handle: Any) -> None:
    handle.cancel()
