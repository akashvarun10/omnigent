"""Monitor store: persisted monitor definitions, observations, and alert events."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from omnigent.entities.monitor import Monitor, MonitorEvent, MonitorObservation


class MonitorStore(ABC):
    """Abstract base for proactive monitor persistence."""

    def __init__(self, storage_location: str) -> None:
        self.storage_location = storage_location

    @abstractmethod
    def create_monitor(self, monitor: Monitor) -> Monitor:
        """Insert *monitor* and return the saved entity."""

    @abstractmethod
    def get_monitor(self, monitor_id: str) -> Monitor | None:
        """Return a monitor by id, or ``None``."""

    @abstractmethod
    def get_owned_monitor(self, monitor_id: str, user_id: str) -> Monitor | None:
        """Return a monitor by id when it belongs to *user_id*."""

    @abstractmethod
    def list_monitors(self, user_id: str) -> list[Monitor]:
        """Return the caller's monitors newest first."""

    @abstractmethod
    def list_active_scheduled_monitors(self) -> list[Monitor]:
        """Return active monitors with a schedule for the scheduler to arm."""

    @abstractmethod
    def update_monitor(
        self,
        monitor_id: str,
        user_id: str,
        changes: dict[str, Any],
    ) -> Monitor | None:
        """Apply *changes* to the caller's monitor and return the updated row."""

    @abstractmethod
    def delete_monitor(self, monitor_id: str, user_id: str) -> bool:
        """Delete the caller's monitor and its history."""

    @abstractmethod
    def record_observation(
        self, observation: MonitorObservation
    ) -> tuple[MonitorObservation, bool]:
        """Insert an observation unless its dedupe key is already recorded.

        Returns the stored observation and whether it was newly created.
        """

    @abstractmethod
    def create_event(self, event: MonitorEvent) -> tuple[MonitorEvent, bool]:
        """Insert an event unless its monitor-scoped event key exists."""

    @abstractmethod
    def update_event(self, event_id: str, changes: dict[str, Any]) -> MonitorEvent | None:
        """Apply delivery or state changes to an event."""

    @abstractmethod
    def list_observations(self, monitor_id: str, *, limit: int = 50) -> list[MonitorObservation]:
        """Return observations newest first."""

    @abstractmethod
    def list_events(self, monitor_id: str, *, limit: int = 50) -> list[MonitorEvent]:
        """Return events newest first."""

    @abstractmethod
    def list_pending_events(
        self, monitor_id: str, *, now: int, limit: int = 20
    ) -> list[MonitorEvent]:
        """Return pending events whose delivery is due now or earlier."""

    @abstractmethod
    def cancel_pending_events(self, monitor_id: str) -> None:
        """Suppress pending alert events for a monitor, e.g. after recovery."""

    @abstractmethod
    def delete_monitor_data(self, monitor_id: str) -> None:
        """Remove observations and events for a monitor."""
