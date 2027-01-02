"""Routes for proactive monitors: create/control/history/fixtures/webhooks."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from omnigent.server.app import create_app
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore
from omnigent.stores.monitor_store.sqlalchemy_store import SqlAlchemyMonitorStore


@asynccontextmanager
async def _client(db_uri: str, tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=LocalArtifactStore(str(tmp_path / "artifacts")),
        agent_cache=None,  # type: ignore[arg-type]
        inbox_item_store=SqlAlchemyInboxItemStore(db_uri),
        monitor_store=SqlAlchemyMonitorStore(db_uri),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


def _create_body(**overrides):
    body = {
        "name": "Price Scout",
        "source_type": "price",
        "source_config": {"url": "https://example.com/item"},
        "extraction": {},
        "comparison": "below",
        "threshold": 45,
        "schedule_rrule": "FREQ=HOURLY",
        "delivery": {"destination": "inbox"},
    }
    body.update(overrides)
    return body


@pytest.mark.asyncio
async def test_create_pause_test_history_and_fixture_ingestion(
    db_uri: str, tmp_path: Path
) -> None:
    async with _client(db_uri, tmp_path) as client:
        info = await client.get("/v1/info")
        assert info.status_code == 200
        assert info.json()["monitors_available"] is True
        created = await client.post("/v1/monitors", json=_create_body())
        assert created.status_code == 201, created.text
        monitor = created.json()["monitor"]
        assert "webhook_secret" not in monitor
        monitor_id = monitor["id"]

        listed = await client.get("/v1/monitors")
        assert [item["id"] for item in listed.json()["monitors"]] == [monitor_id]

        paused = await client.post(f"/v1/monitors/{monitor_id}/pause")
        assert paused.json()["monitor"]["state"] == "paused"
        resumed = await client.post(f"/v1/monitors/{monitor_id}/resume")
        assert resumed.json()["monitor"]["state"] == "active"

        dry = await client.post(
            f"/v1/monitors/{monitor_id}/test",
            json={"status": "ok", "value": 44},
        )
        assert dry.status_code == 200, dry.text
        assert dry.json()["result"]["would_alert"] is True
        assert dry.json()["result"]["summary"].startswith("Price Scout:")

        for value, status in ((55, "ok"), (44, "ok"), (44, "ok"), (48, "ok"), (43, "ok")):
            resp = await client.post(
                f"/v1/monitors/{monitor_id}/observations",
                json={
                    "status": status,
                    "value": value,
                    "observed_at": 1000 + value,
                    "source_url": "https://example.com/item",
                },
            )
            assert resp.status_code == 200, resp.text
        history = await client.get(f"/v1/monitors/{monitor_id}/history")
        assert history.status_code == 200
        body = history.json()
        assert len(body["observations"]) == 5
        alerts = [event for event in body["events"] if event["kind"] == "threshold_breach"]
        assert len(alerts) == 2
        assert body["monitor"]["last_value"] == 43.0


@pytest.mark.asyncio
async def test_webhook_validates_signature_and_dedupes_replays(
    db_uri: str, tmp_path: Path
) -> None:
    async with _client(db_uri, tmp_path) as client:
        created = await client.post(
            "/v1/monitors",
            json=_create_body(
                name="Webhook price",
                source_type="generic",
                source_config={},
                extraction={"json_path": "content.price"},
                schedule_rrule=None,
                webhook_secret="webhook-secret",
            ),
        )
        assert created.status_code == 201, created.text
        monitor_id = created.json()["monitor"]["id"]
        body = json.dumps(
            {"event_id": "evt-1", "observed_at": 1000, "content": {"price": 44}}
        ).encode()
        signature = hmac.new(b"webhook-secret", body, hashlib.sha256).hexdigest()
        headers = {"X-Monitor-Signature": signature, "Content-Type": "application/json"}

        rejected = await client.post(
            f"/v1/monitors/{monitor_id}/webhook",
            content=body,
            headers={"X-Monitor-Signature": "bad"},
        )
        assert rejected.status_code == 403

        first = await client.post(
            f"/v1/monitors/{monitor_id}/webhook", content=body, headers=headers
        )
        assert first.status_code == 200, first.text
        assert first.json()["duplicate"] is False
        replay = await client.post(
            f"/v1/monitors/{monitor_id}/webhook", content=body, headers=headers
        )
        assert replay.status_code == 200
        assert replay.json()["duplicate"] is True
        events = (await client.get(f"/v1/monitors/{monitor_id}/events")).json()["events"]
        assert len(events) == 1

        mismatch = await client.post(
            f"/v1/monitors/{monitor_id}/webhook",
            content=body,
            headers={**headers, "X-Monitor-Event-Id": "unsigned-override"},
        )
        assert mismatch.status_code == 400
        events = (await client.get(f"/v1/monitors/{monitor_id}/events")).json()["events"]
        assert len(events) == 1


@pytest.mark.asyncio
async def test_webhook_streams_and_caps_oversized_body(db_uri: str, tmp_path: Path) -> None:
    async with _client(db_uri, tmp_path) as client:
        created = await client.post(
            "/v1/monitors",
            json=_create_body(
                name="Webhook cap",
                source_type="generic",
                source_config={},
                extraction={},
                comparison="exists",
                schedule_rrule=None,
                webhook_secret="webhook-secret",
            ),
        )
        assert created.status_code == 201, created.text
        monitor_id = created.json()["monitor"]["id"]

        async def oversized_chunks():
            yield b"x" * 600_000
            yield b"x" * 500_000

        response = await client.post(
            f"/v1/monitors/{monitor_id}/webhook",
            content=oversized_chunks(),
            headers={"X-Monitor-Signature": "ignored"},
        )
        assert response.status_code == 413
