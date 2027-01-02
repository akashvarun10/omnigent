"""SQLAlchemy-backed monitor store."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlMonitor,
    SqlMonitorEvent,
    SqlMonitorObservation,
    current_workspace_id,
)
from omnigent.db.utils import (
    SchemaPolicy,
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
    schema_options,
)
from omnigent.entities.monitor import Monitor, MonitorEvent, MonitorObservation
from omnigent.stores.monitor_store import MonitorStore


def _monitor_to_entity(row: SqlMonitor) -> Monitor:
    return Monitor(
        workspace_id=row.workspace_id,
        id=row.id,
        user_id=row.user_id,
        name=row.name,
        state=row.state,
        source_type=row.source_type,
        source_config=row.source_config,
        extraction=row.extraction,
        comparison=row.comparison,
        threshold=row.threshold,
        quiet_hours=row.quiet_hours,
        timezone=row.timezone,
        cooldown_seconds=row.cooldown_seconds,
        delivery=row.delivery,
        schedule_rrule=row.schedule_rrule,
        next_check_at=row.next_check_at,
        webhook_secret=row.webhook_secret,
        created_at=row.created_at,
        updated_at=row.updated_at,
        last_check_at=row.last_check_at,
        last_status=row.last_status,
        last_error=row.last_error,
        last_value=row.last_value,
        last_value_text=row.last_value_text,
        last_successful_at=row.last_successful_at,
        condition_active=row.condition_active,
        armed=row.armed,
        last_alerted_at=row.last_alerted_at,
    )


def _observation_to_entity(row: SqlMonitorObservation) -> MonitorObservation:
    return MonitorObservation(
        workspace_id=row.workspace_id,
        id=row.id,
        monitor_id=row.monitor_id,
        observed_at=row.observed_at,
        status=row.status,
        value=row.value,
        value_text=row.value_text,
        source_url=row.source_url,
        evidence=row.evidence,
        error=row.error,
        dedupe_key=row.dedupe_key,
        created_at=row.created_at,
    )


def _event_to_entity(row: SqlMonitorEvent) -> MonitorEvent:
    return MonitorEvent(
        workspace_id=row.workspace_id,
        id=row.id,
        monitor_id=row.monitor_id,
        event_key=row.event_key,
        kind=row.kind,
        observed_at=row.observed_at,
        created_at=row.created_at,
        previous_value=row.previous_value,
        new_value=row.new_value,
        threshold=row.threshold,
        summary=row.summary,
        source_url=row.source_url,
        observation_id=row.observation_id,
        delivery_status=row.delivery_status,
        delivered_at=row.delivered_at,
        deliver_after=row.deliver_after,
        inbox_item_id=row.inbox_item_id,
        delivery_error=row.delivery_error,
    )


_MONITOR_FIELDS = frozenset(
    {
        "name",
        "state",
        "source_type",
        "source_config",
        "extraction",
        "comparison",
        "threshold",
        "quiet_hours",
        "timezone",
        "cooldown_seconds",
        "delivery",
        "schedule_rrule",
        "next_check_at",
        "webhook_secret",
        "updated_at",
        "last_check_at",
        "last_status",
        "last_error",
        "last_value",
        "last_value_text",
        "last_successful_at",
        "condition_active",
        "armed",
        "last_alerted_at",
    }
)
_EVENT_FIELDS = frozenset(
    {
        "delivery_status",
        "delivered_at",
        "deliver_after",
        "inbox_item_id",
        "delivery_error",
        "summary",
        "source_url",
    }
)


class SqlAlchemyMonitorStore(MonitorStore):
    """SQLAlchemy-backed implementation of :class:`MonitorStore`."""

    def __init__(self, storage_location: str, *, schema_policy: SchemaPolicy = "create") -> None:
        super().__init__(storage_location)
        self._engine = get_or_create_engine(storage_location, **schema_options(schema_policy))
        self._session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.monitor_store",
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.monitor_store",
            immediate=True,
        )

    def create_monitor(self, monitor: Monitor) -> Monitor:
        monitor_id = monitor.id or uuid.uuid4().hex

        def write(session: Session) -> Monitor:
            row = SqlMonitor(
                workspace_id=current_workspace_id(),
                id=monitor_id,
                user_id=monitor.user_id,
                name=monitor.name,
                state=monitor.state,
                source_type=monitor.source_type,
                source_config=dict(monitor.source_config),
                extraction=dict(monitor.extraction),
                comparison=monitor.comparison,
                threshold=monitor.threshold,
                quiet_hours=monitor.quiet_hours,
                timezone=monitor.timezone,
                cooldown_seconds=monitor.cooldown_seconds,
                delivery=dict(monitor.delivery),
                schedule_rrule=monitor.schedule_rrule,
                next_check_at=monitor.next_check_at,
                webhook_secret=monitor.webhook_secret,
                created_at=monitor.created_at,
                updated_at=monitor.updated_at,
                last_check_at=monitor.last_check_at,
                last_status=monitor.last_status,
                last_error=monitor.last_error,
                last_value=monitor.last_value,
                last_value_text=monitor.last_value_text,
                last_successful_at=monitor.last_successful_at,
                condition_active=monitor.condition_active,
                armed=monitor.armed,
                last_alerted_at=monitor.last_alerted_at,
            )
            session.add(row)
            session.flush()
            return _monitor_to_entity(row)

        return run_write_transaction(self._session_immediate, "insert_monitor", write)

    def get_monitor(self, monitor_id: str) -> Monitor | None:
        stmt = select(SqlMonitor).where(
            SqlMonitor.workspace_id == current_workspace_id(),
            SqlMonitor.id == monitor_id,
        )
        with self._session("select_monitor") as session:
            row = session.execute(stmt).scalars().first()
            return _monitor_to_entity(row) if row is not None else None

    def get_owned_monitor(self, monitor_id: str, user_id: str) -> Monitor | None:
        stmt = select(SqlMonitor).where(
            SqlMonitor.workspace_id == current_workspace_id(),
            SqlMonitor.id == monitor_id,
            SqlMonitor.user_id == user_id,
        )
        with self._session("select_owned_monitor") as session:
            row = session.execute(stmt).scalars().first()
            return _monitor_to_entity(row) if row is not None else None

    def list_monitors(self, user_id: str) -> list[Monitor]:
        stmt = (
            select(SqlMonitor)
            .where(
                SqlMonitor.workspace_id == current_workspace_id(),
                SqlMonitor.user_id == user_id,
            )
            .order_by(SqlMonitor.created_at.desc(), SqlMonitor.id.desc())
        )
        with self._session("select_monitors") as session:
            return [_monitor_to_entity(row) for row in session.execute(stmt).scalars().all()]

    def list_active_scheduled_monitors(self) -> list[Monitor]:
        stmt = (
            select(SqlMonitor)
            .where(
                SqlMonitor.workspace_id == current_workspace_id(),
                SqlMonitor.state == "active",
                SqlMonitor.schedule_rrule.is_not(None),
            )
            .order_by(SqlMonitor.created_at.asc(), SqlMonitor.id.asc())
        )
        with self._session("select_active_scheduled_monitors") as session:
            return [_monitor_to_entity(row) for row in session.execute(stmt).scalars().all()]

    def update_monitor(
        self, monitor_id: str, user_id: str, changes: dict[str, Any]
    ) -> Monitor | None:
        unknown = set(changes) - _MONITOR_FIELDS
        if unknown:
            raise ValueError(f"unknown monitor fields: {sorted(unknown)}")

        def write(session: Session) -> Monitor | None:
            row = (
                session.execute(
                    select(SqlMonitor).where(
                        SqlMonitor.workspace_id == current_workspace_id(),
                        SqlMonitor.id == monitor_id,
                        SqlMonitor.user_id == user_id,
                    )
                )
                .scalars()
                .first()
            )
            if row is None:
                return None
            for field, value in changes.items():
                setattr(row, field, value)
            session.flush()
            return _monitor_to_entity(row)

        return run_write_transaction(self._session_immediate, "update_monitor", write)

    def delete_monitor(self, monitor_id: str, user_id: str) -> bool:
        def write(session: Session) -> bool:
            row = (
                session.execute(
                    select(SqlMonitor).where(
                        SqlMonitor.workspace_id == current_workspace_id(),
                        SqlMonitor.id == monitor_id,
                        SqlMonitor.user_id == user_id,
                    )
                )
                .scalars()
                .first()
            )
            if row is None:
                return False
            for model in (SqlMonitorObservation, SqlMonitorEvent):
                session.execute(
                    delete(model).where(
                        model.workspace_id == current_workspace_id(),
                        model.monitor_id == monitor_id,
                    )
                )
            session.delete(row)
            return True

        return run_write_transaction(self._session_immediate, "delete_monitor", write)

    def record_observation(
        self, observation: MonitorObservation
    ) -> tuple[MonitorObservation, bool]:
        observation_id = observation.id or uuid.uuid4().hex

        def write(session: Session) -> tuple[MonitorObservation, bool]:
            if observation.dedupe_key is not None:
                existing = (
                    session.execute(
                        select(SqlMonitorObservation).where(
                            SqlMonitorObservation.workspace_id == current_workspace_id(),
                            SqlMonitorObservation.monitor_id == observation.monitor_id,
                            SqlMonitorObservation.dedupe_key == observation.dedupe_key,
                        )
                    )
                    .scalars()
                    .first()
                )
                if existing is not None:
                    return _observation_to_entity(existing), False
            row = SqlMonitorObservation(
                workspace_id=current_workspace_id(),
                id=observation_id,
                monitor_id=observation.monitor_id,
                observed_at=observation.observed_at,
                status=observation.status,
                value=observation.value,
                value_text=observation.value_text,
                source_url=observation.source_url,
                evidence=observation.evidence,
                error=observation.error,
                dedupe_key=observation.dedupe_key,
                created_at=observation.created_at or observation.observed_at,
            )
            session.add(row)
            session.flush()
            return _observation_to_entity(row), True

        return run_write_transaction(self._session_immediate, "insert_monitor_observation", write)

    def create_event(self, event: MonitorEvent) -> tuple[MonitorEvent, bool]:
        event_id = event.id or uuid.uuid4().hex

        def write(session: Session) -> tuple[MonitorEvent, bool]:
            existing = (
                session.execute(
                    select(SqlMonitorEvent).where(
                        SqlMonitorEvent.workspace_id == current_workspace_id(),
                        SqlMonitorEvent.monitor_id == event.monitor_id,
                        SqlMonitorEvent.event_key == event.event_key,
                    )
                )
                .scalars()
                .first()
            )
            if existing is not None:
                return _event_to_entity(existing), False
            row = SqlMonitorEvent(
                workspace_id=current_workspace_id(),
                id=event_id,
                monitor_id=event.monitor_id,
                event_key=event.event_key,
                kind=event.kind,
                observed_at=event.observed_at,
                created_at=event.created_at or event.observed_at,
                previous_value=event.previous_value,
                new_value=event.new_value,
                threshold=event.threshold,
                summary=event.summary,
                source_url=event.source_url,
                observation_id=event.observation_id,
                delivery_status=event.delivery_status,
                delivered_at=event.delivered_at,
                deliver_after=event.deliver_after,
                inbox_item_id=event.inbox_item_id,
                delivery_error=event.delivery_error,
            )
            session.add(row)
            session.flush()
            return _event_to_entity(row), True

        return run_write_transaction(self._session_immediate, "insert_monitor_event", write)

    def update_event(self, event_id: str, changes: dict[str, Any]) -> MonitorEvent | None:
        unknown = set(changes) - _EVENT_FIELDS
        if unknown:
            raise ValueError(f"unknown event fields: {sorted(unknown)}")

        def write(session: Session) -> MonitorEvent | None:
            row = (
                session.execute(
                    select(SqlMonitorEvent).where(
                        SqlMonitorEvent.workspace_id == current_workspace_id(),
                        SqlMonitorEvent.id == event_id,
                    )
                )
                .scalars()
                .first()
            )
            if row is None:
                return None
            for field, value in changes.items():
                setattr(row, field, value)
            session.flush()
            return _event_to_entity(row)

        return run_write_transaction(self._session_immediate, "update_monitor_event", write)

    def list_observations(self, monitor_id: str, *, limit: int = 50) -> list[MonitorObservation]:
        stmt = (
            select(SqlMonitorObservation)
            .where(
                SqlMonitorObservation.workspace_id == current_workspace_id(),
                SqlMonitorObservation.monitor_id == monitor_id,
            )
            .order_by(
                SqlMonitorObservation.observed_at.desc(),
                SqlMonitorObservation.id.desc(),
            )
            .limit(limit)
        )
        with self._session("select_monitor_observations") as session:
            return [_observation_to_entity(row) for row in session.execute(stmt).scalars().all()]

    def list_events(self, monitor_id: str, *, limit: int = 50) -> list[MonitorEvent]:
        stmt = (
            select(SqlMonitorEvent)
            .where(
                SqlMonitorEvent.workspace_id == current_workspace_id(),
                SqlMonitorEvent.monitor_id == monitor_id,
            )
            .order_by(SqlMonitorEvent.observed_at.desc(), SqlMonitorEvent.id.desc())
            .limit(limit)
        )
        with self._session("select_monitor_events") as session:
            return [_event_to_entity(row) for row in session.execute(stmt).scalars().all()]

    def list_pending_events(
        self, monitor_id: str, *, now: int, limit: int = 20
    ) -> list[MonitorEvent]:
        stmt = (
            select(SqlMonitorEvent)
            .where(
                SqlMonitorEvent.workspace_id == current_workspace_id(),
                SqlMonitorEvent.monitor_id == monitor_id,
                SqlMonitorEvent.delivery_status == "pending",
                SqlMonitorEvent.deliver_after <= now,
            )
            .order_by(SqlMonitorEvent.observed_at.asc(), SqlMonitorEvent.id.asc())
            .limit(limit)
        )
        with self._session("select_pending_monitor_events") as session:
            return [_event_to_entity(row) for row in session.execute(stmt).scalars().all()]

    def cancel_pending_events(self, monitor_id: str) -> None:
        def write(session: Session) -> None:
            rows = (
                session.execute(
                    select(SqlMonitorEvent).where(
                        SqlMonitorEvent.workspace_id == current_workspace_id(),
                        SqlMonitorEvent.monitor_id == monitor_id,
                        SqlMonitorEvent.delivery_status == "pending",
                    )
                )
                .scalars()
                .all()
            )
            for row in rows:
                row.delivery_status = "none"
                row.deliver_after = None
                row.delivery_error = "cancelled by recovery or state change"
            session.flush()

        run_write_transaction(self._session_immediate, "cancel_pending_monitor_events", write)

    def delete_monitor_data(self, monitor_id: str) -> None:
        def write(session: Session) -> None:
            for model in (SqlMonitorObservation, SqlMonitorEvent):
                session.execute(
                    delete(model).where(
                        model.workspace_id == current_workspace_id(),
                        model.monitor_id == monitor_id,
                    )
                )

        run_write_transaction(self._session_immediate, "delete_monitor_data", write)
