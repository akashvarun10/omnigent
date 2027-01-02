"""REST routes for proactive monitors (``/v1/monitors``).

The routes expose monitor definitions, pause/resume/test/history controls,
fixture observation ingestion, and signed incoming webhooks. Every read and
write is owner-scoped except the signed webhook endpoint, which validates the
monitor's secret before treating the posted payload as data.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from omnigent.entities.monitor import (
    OBSERVATION_STATUSES,
    Monitor,
    MonitorEvent,
    MonitorObservation,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.monitors.service import MonitorProcessResult, MonitorService
from omnigent.server.monitors.sources import (
    MAX_PAYLOAD_BYTES,
    SourceObservation,
    parse_source_payload,
)
from omnigent.server.routes._auth_helpers import require_user
from omnigent.stores.monitor_store import MonitorStore


class MonitorCreateRequest(BaseModel):
    """Body for ``POST /v1/monitors``."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=256)
    source_type: str = Field(min_length=1, max_length=32)
    source_config: dict[str, Any] = Field(default_factory=dict)
    extraction: dict[str, Any] = Field(default_factory=dict)
    comparison: str = Field(min_length=1, max_length=32)
    threshold: float | None = None
    quiet_hours: dict[str, Any] | None = None
    timezone: str = Field(default="UTC", max_length=64)
    cooldown_seconds: int = Field(default=0, ge=0)
    delivery: dict[str, Any] = Field(default_factory=lambda: {"destination": "inbox"})
    schedule_rrule: str | None = Field(default=None, max_length=512)
    webhook_secret: str | None = Field(default=None, max_length=256)


class MonitorUpdateRequest(BaseModel):
    """Body for ``PATCH /v1/monitors/{monitor_id}``."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=256)
    source_config: dict[str, Any] | None = None
    extraction: dict[str, Any] | None = None
    comparison: str | None = Field(default=None, min_length=1, max_length=32)
    threshold: float | None = None
    quiet_hours: dict[str, Any] | None = None
    timezone: str | None = Field(default=None, max_length=64)
    cooldown_seconds: int | None = Field(default=None, ge=0)
    delivery: dict[str, Any] | None = None
    schedule_rrule: str | None = Field(default=None, max_length=512)
    state: Literal["active", "paused"] | None = None


class MonitorTestRequest(BaseModel):
    """Body for ``POST /v1/monitors/{monitor_id}/test`` (dry run)."""

    model_config = ConfigDict(extra="forbid")

    status: str = Field(default="ok", max_length=16)
    value: float | None = None
    value_text: str | None = Field(default=None, max_length=1024)
    source_url: str | None = Field(default=None, max_length=2048)
    error: str | None = Field(default=None, max_length=1024)
    observed_at: int | None = Field(default=None, ge=0)
    payload: Any | None = None


class MonitorObservationRequest(BaseModel):
    """Body for ingesting a fixture or normalized observation."""

    model_config = ConfigDict(extra="forbid")

    status: str = Field(default="ok", max_length=16)
    value: float | None = None
    value_text: str | None = Field(default=None, max_length=1024)
    source_url: str | None = Field(default=None, max_length=2048)
    evidence: dict[str, Any] | None = None
    error: str | None = Field(default=None, max_length=1024)
    observed_at: int | None = Field(default=None, ge=0)
    event_id: str | None = Field(default=None, max_length=128)
    payload: Any | None = None


def monitor_json(monitor: Monitor) -> dict[str, Any]:
    """Serialize a monitor without exposing its webhook secret."""
    return {
        "id": monitor.id,
        "name": monitor.name,
        "source_type": monitor.source_type,
        "source_config": monitor.source_config,
        "extraction": monitor.extraction,
        "comparison": monitor.comparison,
        "threshold": monitor.threshold,
        "quiet_hours": monitor.quiet_hours,
        "timezone": monitor.timezone,
        "cooldown_seconds": monitor.cooldown_seconds,
        "delivery": monitor.delivery,
        "schedule_rrule": monitor.schedule_rrule,
        "next_check_at": monitor.next_check_at,
        "state": monitor.state,
        "created_at": monitor.created_at,
        "updated_at": monitor.updated_at,
        "last_check_at": monitor.last_check_at,
        "last_status": monitor.last_status,
        "last_error": monitor.last_error,
        "last_value": monitor.last_value,
        "last_value_text": monitor.last_value_text,
        "last_successful_at": monitor.last_successful_at,
        "condition_active": monitor.condition_active,
        "armed": monitor.armed,
        "last_alerted_at": monitor.last_alerted_at,
        "webhook_configured": monitor.webhook_secret is not None,
        "webhook_path": f"/v1/monitors/{monitor.id}/webhook",
    }


def observation_json(observation: MonitorObservation) -> dict[str, Any]:
    """Serialize one observation."""
    return {
        "id": observation.id,
        "monitor_id": observation.monitor_id,
        "observed_at": observation.observed_at,
        "status": observation.status,
        "value": observation.value,
        "value_text": observation.value_text,
        "source_url": observation.source_url,
        "evidence": observation.evidence,
        "error": observation.error,
        "created_at": observation.created_at,
    }


def event_json(event: MonitorEvent) -> dict[str, Any]:
    """Serialize one monitor event."""
    return {
        "id": event.id,
        "monitor_id": event.monitor_id,
        "event_key": event.event_key,
        "kind": event.kind,
        "observed_at": event.observed_at,
        "previous_value": event.previous_value,
        "new_value": event.new_value,
        "threshold": event.threshold,
        "summary": event.summary,
        "source_url": event.source_url,
        "observation_id": event.observation_id,
        "delivery_status": event.delivery_status,
        "delivered_at": event.delivered_at,
        "deliver_after": event.deliver_after,
        "inbox_item_id": event.inbox_item_id,
        "delivery_error": event.delivery_error,
        "created_at": event.created_at,
    }


def _process_result_json(result: MonitorProcessResult) -> dict[str, Any]:
    return {
        "monitor": monitor_json(result.monitor),
        "observation": observation_json(result.observation),
        "duplicate": result.duplicate,
        "events": [event_json(event) for event in result.events],
        "delivered_events": [event_json(event) for event in result.delivered_events],
        "alerts": [event_json(event) for event in result.alerts],
    }


def create_monitors_router(
    store: MonitorStore,
    *,
    service: MonitorService | None = None,
    auth_provider: AuthProvider | None = None,
) -> APIRouter:
    """Build the monitor router mounted under ``/v1``."""
    monitor_service = service or MonitorService(store)
    if monitor_service.store is not store:
        monitor_service = MonitorService(
            store,
            inbox_store=monitor_service.inbox_store,
            fetcher=monitor_service.fetcher,
            clock=monitor_service.clock,
        )
    router = APIRouter()

    def _owner(request: Request) -> str:
        user_id = require_user(request, auth_provider)
        return user_id if user_id is not None else RESERVED_USER_LOCAL

    def _scheduler(request: Request) -> Any | None:
        return getattr(request.app.state, "monitor_scheduler", None)

    async def _owned(request: Request, monitor_id: str) -> Monitor:
        owner = _owner(request)
        monitor = await asyncio.to_thread(store.get_owned_monitor, monitor_id, owner)
        if monitor is None:
            raise OmnigentError("Monitor not found", code=ErrorCode.NOT_FOUND)
        return monitor

    async def _sync_scheduler(
        request: Request, monitor: Monitor, *, removed: bool = False
    ) -> None:
        scheduler = _scheduler(request)
        if scheduler is None:
            return
        if removed:
            scheduler.unregister(monitor.id)
        else:
            scheduler.register(monitor)

    @router.get("/monitors")
    async def list_monitors(request: Request) -> dict[str, Any]:
        monitors = await asyncio.to_thread(store.list_monitors, _owner(request))
        return {"monitors": [monitor_json(monitor) for monitor in monitors]}

    @router.post("/monitors", status_code=201)
    async def create_monitor(request: Request, body: MonitorCreateRequest) -> dict[str, Any]:
        monitor = await asyncio.to_thread(
            monitor_service.create_monitor,
            _owner(request),
            name=body.name,
            source_type=body.source_type,
            source_config=body.source_config,
            extraction=body.extraction,
            comparison=body.comparison,
            threshold=body.threshold,
            quiet_hours=body.quiet_hours,
            timezone=body.timezone,
            cooldown_seconds=body.cooldown_seconds,
            delivery=body.delivery,
            schedule_rrule=body.schedule_rrule,
            webhook_secret=body.webhook_secret,
        )
        await _sync_scheduler(request, monitor)
        return {"monitor": monitor_json(monitor)}

    @router.get("/monitors/{monitor_id}")
    async def get_monitor(request: Request, monitor_id: str) -> dict[str, Any]:
        monitor = await _owned(request, monitor_id)
        return {"monitor": monitor_json(monitor)}

    @router.patch("/monitors/{monitor_id}")
    async def update_monitor(
        request: Request, monitor_id: str, body: MonitorUpdateRequest
    ) -> dict[str, Any]:
        monitor = await _owned(request, monitor_id)
        changes = body.model_dump(exclude_unset=True)
        updated = await asyncio.to_thread(monitor_service.update_monitor, monitor, changes)
        await _sync_scheduler(request, updated)
        return {"monitor": monitor_json(updated)}

    @router.delete("/monitors/{monitor_id}")
    async def delete_monitor(request: Request, monitor_id: str) -> dict[str, Any]:
        monitor = await _owned(request, monitor_id)
        deleted = await asyncio.to_thread(monitor_service.delete_monitor, monitor)
        if deleted:
            await _sync_scheduler(request, monitor, removed=True)
        return {"deleted": deleted}

    @router.post("/monitors/{monitor_id}/pause")
    async def pause_monitor(request: Request, monitor_id: str) -> dict[str, Any]:
        monitor = await _owned(request, monitor_id)
        updated = await asyncio.to_thread(monitor_service.pause, monitor)
        await _sync_scheduler(request, updated)
        return {"monitor": monitor_json(updated)}

    @router.post("/monitors/{monitor_id}/resume")
    async def resume_monitor(request: Request, monitor_id: str) -> dict[str, Any]:
        monitor = await _owned(request, monitor_id)
        updated = await asyncio.to_thread(monitor_service.resume, monitor)
        await _sync_scheduler(request, updated)
        return {"monitor": monitor_json(updated)}

    @router.post("/monitors/{monitor_id}/test")
    async def test_monitor(
        request: Request, monitor_id: str, body: MonitorTestRequest
    ) -> dict[str, Any]:
        monitor = await _owned(request, monitor_id)
        if body.payload is None and body.status not in OBSERVATION_STATUSES:
            raise OmnigentError(
                f"status must be one of {OBSERVATION_STATUSES}",
                code=ErrorCode.INVALID_INPUT,
            )
        result = await asyncio.to_thread(
            monitor_service.test_monitor,
            monitor,
            payload=body.payload,
            status=body.status,
            value=body.value,
            value_text=body.value_text,
            source_url=body.source_url,
            error=body.error,
            observed_at=body.observed_at,
        )
        return {"result": result}

    @router.post("/monitors/{monitor_id}/check")
    async def check_monitor(request: Request, monitor_id: str) -> dict[str, Any]:
        monitor = await _owned(request, monitor_id)
        result = await asyncio.to_thread(monitor_service.run_check, monitor)
        await _sync_scheduler(request, result.monitor)
        return _process_result_json(result)

    @router.post("/monitors/{monitor_id}/observations")
    async def ingest_observation(
        request: Request, monitor_id: str, body: MonitorObservationRequest
    ) -> dict[str, Any]:
        monitor = await _owned(request, monitor_id)
        if body.payload is not None:
            source = await asyncio.to_thread(
                parse_source_payload,
                monitor,
                body.payload,
                now=int(time.time()) if body.observed_at is None else body.observed_at,
                source_url=body.source_url,
                event_id=body.event_id,
            )
            if body.status != "ok":
                source = SourceObservation(
                    status=body.status,
                    value=source.value,
                    value_text=source.value_text,
                    source_url=source.source_url,
                    evidence=source.evidence,
                    error=body.error or source.error,
                    observed_at=source.observed_at,
                    event_id=source.event_id,
                )
        else:
            if body.status not in OBSERVATION_STATUSES:
                raise OmnigentError(
                    f"status must be one of {OBSERVATION_STATUSES}",
                    code=ErrorCode.INVALID_INPUT,
                )
            source = SourceObservation(
                status=body.status,
                value=body.value,
                value_text=body.value_text,
                source_url=body.source_url,
                evidence=body.evidence or {},
                error=body.error,
                observed_at=body.observed_at,
                event_id=body.event_id,
            )
        result = await asyncio.to_thread(
            monitor_service.process_observation,
            monitor,
            source,
            now=body.observed_at,
        )
        return _process_result_json(result)

    @router.get("/monitors/{monitor_id}/history")
    async def monitor_history(
        request: Request,
        monitor_id: str,
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        monitor = await _owned(request, monitor_id)
        observations, events = await asyncio.to_thread(
            lambda: (
                store.list_observations(monitor.id, limit=limit),
                store.list_events(monitor.id, limit=limit),
            )
        )
        return {
            "monitor": monitor_json(monitor),
            "observations": [observation_json(item) for item in observations],
            "events": [event_json(item) for item in events],
        }

    @router.get("/monitors/{monitor_id}/observations")
    async def list_observations(
        request: Request,
        monitor_id: str,
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        monitor = await _owned(request, monitor_id)
        observations = await asyncio.to_thread(store.list_observations, monitor.id, limit=limit)
        return {"observations": [observation_json(item) for item in observations]}

    @router.get("/monitors/{monitor_id}/events")
    async def list_events(
        request: Request,
        monitor_id: str,
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        monitor = await _owned(request, monitor_id)
        events = await asyncio.to_thread(store.list_events, monitor.id, limit=limit)
        return {"events": [event_json(item) for item in events]}

    async def _read_webhook_body(request: Request) -> bytes:
        declared = request.headers.get("content-length")
        if declared is not None:
            try:
                if int(declared) > MAX_PAYLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="webhook body is too large")
            except ValueError:
                pass
        chunks: list[bytes] = []
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > MAX_PAYLOAD_BYTES:
                raise HTTPException(status_code=413, detail="webhook body is too large")
            chunks.append(chunk)
        return b"".join(chunks)

    @router.post("/monitors/{monitor_id}/webhook")
    async def monitor_webhook(request: Request, monitor_id: str) -> dict[str, Any]:
        """Validate and ingest a signed webhook for *monitor_id*."""
        monitor = await asyncio.to_thread(store.get_monitor, monitor_id)
        if monitor is None or monitor.webhook_secret is None:
            raise HTTPException(status_code=404, detail="not found")
        raw_body = await _read_webhook_body(request)
        signature = request.headers.get("X-Monitor-Signature")
        header_event_id = request.headers.get("X-Monitor-Event-Id")
        result = await asyncio.to_thread(
            monitor_service.ingest_webhook,
            monitor,
            raw_body,
            signature=signature,
            header_event_id=header_event_id,
        )
        return _process_result_json(result)

    return router
