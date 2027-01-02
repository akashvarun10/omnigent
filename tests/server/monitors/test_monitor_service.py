"""Monitor service persistence, delivery, replay dedupe, and source adapters."""

from __future__ import annotations

import hashlib
import hmac
import json

import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.monitors.engine import next_check_time
from omnigent.server.monitors.service import MonitorService
from omnigent.server.monitors.sources import (
    HttpResponse,
    SourceObservation,
    fetch_source_observation,
    parse_source_payload,
    validate_webhook_payload,
    verify_webhook_signature,
)
from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore
from omnigent.stores.monitor_store.sqlalchemy_store import SqlAlchemyMonitorStore


@pytest.fixture()
def stores(db_uri: str):
    return SqlAlchemyMonitorStore(db_uri), SqlAlchemyInboxItemStore(db_uri)


def _service(stores, *, now: int = 1000) -> MonitorService:
    monitor_store, inbox_store = stores
    clock = {"now": now}
    service = MonitorService(monitor_store, inbox_store=inbox_store, clock=lambda: clock["now"])
    service._clock = clock  # type: ignore[attr-defined]
    return service


def _price_monitor(service: MonitorService, **overrides):
    defaults = {
        "name": "Price Scout",
        "source_type": "price",
        "source_config": {"url": "https://example.com/item"},
        "extraction": {"regex": r"(?:[$])\s*([0-9]+(?:\.[0-9]{1,2})?)", "group": 1},
        "comparison": "below",
        "threshold": 45,
        "schedule_rrule": "FREQ=HOURLY",
        "delivery": {"destination": "inbox"},
    }
    defaults.update(overrides)
    return service.create_monitor("alice@example.com", **defaults)


def test_acceptance_sequence_delivers_two_alerts_and_shows_failed_check(stores) -> None:
    service = _service(stores)
    monitor = _price_monitor(service)
    observations = [
        (55.0, "ok", 1060),
        (44.0, "ok", 1120),
        (44.0, "ok", 1180),
        (None, "unavailable", 1240),
        (48.0, "ok", 1300),
        (43.0, "ok", 1360),
    ]
    for value, status, observed_at in observations:
        result = service.process_observation(
            monitor,
            SourceObservation(
                status=status,
                value=value,
                source_url="https://example.com/item",
                error="page unavailable" if status != "ok" else None,
                observed_at=observed_at,
            ),
            now=observed_at,
        )
        monitor = result.monitor
        if status == "unavailable":
            assert monitor.last_value == 44.0
            assert monitor.last_status == "unavailable"
            assert monitor.last_error == "page unavailable"
    assert len(result.alerts) == 1
    _, inbox_store = stores
    items, _ = inbox_store.list_for_user("alice@example.com")
    assert len(items) == 2
    assert all("$44.00" in item.body_md or "$43.00" in item.body_md for item in items)
    events = service.store.list_events(monitor.id)
    assert [event.kind for event in events] == [
        "threshold_breach",
        "recovery",
        "threshold_breach",
    ]
    assert all(
        event.delivery_status == "delivered"
        for event in events
        if event.kind == "threshold_breach"
    )
    observations_history = service.store.list_observations(monitor.id)
    assert [obs.status for obs in observations_history] == [
        "ok",
        "ok",
        "unavailable",
        "ok",
        "ok",
        "ok",
    ]


def test_replaying_the_same_event_creates_no_duplicate_observation_or_alert(stores) -> None:
    service = _service(stores)
    monitor = _price_monitor(service, delivery={"destination": "inbox"})
    source = SourceObservation(
        status="ok",
        value=44.0,
        source_url="https://example.com/item",
        observed_at=1000,
        event_id="evt-1",
    )
    first = service.process_observation(monitor, source, now=1000, observation_key="event:evt-1")
    replay = service.process_observation(monitor, source, now=1001, observation_key="event:evt-1")
    assert first.duplicate is False
    assert replay.duplicate is True
    assert replay.events == []
    assert len(service.store.list_observations(monitor.id)) == 1
    assert len(service.store.list_events(monitor.id)) == 1
    _, inbox_store = stores
    items, _ = inbox_store.list_for_user("alice@example.com")
    assert len(items) == 1


def test_webhook_signature_validation_and_replay_dedupe(stores) -> None:
    service = _service(stores)
    monitor = _price_monitor(
        service,
        source_type="generic",
        comparison="below",
        threshold=45,
        delivery={"destination": "inbox"},
        webhook_secret="secret-token",
        schedule_rrule=None,
    )
    body = json.dumps(
        {"event_id": "evt-42", "observed_at": 1000, "content": {"price": 44}}
    ).encode()
    signature = hmac.new(b"secret-token", body, hashlib.sha256).hexdigest()
    first = service.ingest_webhook(monitor, body, signature=signature, now=1000)
    replay = service.ingest_webhook(monitor, body, signature=signature, now=1001)
    assert first.duplicate is False
    assert replay.duplicate is True
    assert len(service.store.list_events(monitor.id)) == 1
    with pytest.raises(OmnigentError) as invalid:
        service.ingest_webhook(monitor, body, signature="bad", now=1002)
    assert invalid.value.code == ErrorCode.FORBIDDEN


def test_source_adapters_share_contract_and_keep_blocked_pages_separate(stores) -> None:
    service = _service(stores)
    price = _price_monitor(service, extraction={}, schedule_rrule="FREQ=HOURLY")
    price_observation = fetch_source_observation(
        price,
        fetcher=lambda _url: HttpResponse(200, "<span>$44.99</span>"),
        now=1000,
    )
    assert "44" in str(price_observation.value)
    blocked = fetch_source_observation(
        price, fetcher=lambda _url: HttpResponse(403, "Access Denied captcha"), now=1000
    )
    assert blocked.status == "blocked"
    unavailable = fetch_source_observation(
        price, fetcher=lambda _url: HttpResponse(503, "down"), now=1000
    )
    assert unavailable.status == "unavailable"
    error = fetch_source_observation(
        price, fetcher=lambda _url: (_ for _ in ()).throw(RuntimeError("network reset")), now=1000
    )
    assert error.status == "error"

    website = service.create_monitor(
        "alice@example.com",
        name="Page",
        source_type="website",
        source_config={"url": "https://example.com/page"},
        extraction={"regex": r"Version ([0-9]+)", "group": 1},
        comparison="above",
        threshold=1,
        schedule_rrule="FREQ=HOURLY",
        delivery={"destination": "dry_run"},
    )
    parsed = fetch_source_observation(
        website, fetcher=lambda _url: HttpResponse(200, "Version 7"), now=1000
    )
    assert (parsed.status, parsed.value) == ("ok", 7.0)

    github = service.create_monitor(
        "alice@example.com",
        name="Repo stars",
        source_type="github",
        source_config={"repo": "acme/app", "metric": "stars"},
        extraction={},
        comparison="above",
        threshold=10,
        schedule_rrule="FREQ=HOURLY",
        delivery={"destination": "dry_run"},
    )
    github_obs = parse_source_payload(github, {"stargazers_count": 12}, now=1000)
    assert (github_obs.status, github_obs.value) == ("ok", 12.0)

    email = service.create_monitor(
        "alice@example.com",
        name="Inbox price",
        source_type="email",
        source_config={},
        extraction={"regex": r"\$([0-9]+)"},
        comparison="below",
        threshold=45,
        delivery={"destination": "dry_run"},
        webhook_secret="secret-token",
    )
    email_obs = parse_source_payload(
        email,
        {"subject": "Deal", "from": "store@example.com", "text": "Now $39 today"},
        now=1000,
    )
    assert (email_obs.status, email_obs.value) == ("ok", 39.0)
    generic = service.create_monitor(
        "alice@example.com",
        name="Event",
        source_type="generic",
        source_config={},
        extraction={"json_path": "payload.price"},
        comparison="below",
        threshold=10,
        delivery={"destination": "dry_run"},
        webhook_secret="secret-token",
    )
    generic_obs = parse_source_payload(generic, {"payload": {"price": 8}}, now=1000)
    assert (generic_obs.status, generic_obs.value) == ("ok", 8.0)


def test_webhook_payload_validation_and_signature_helpers() -> None:
    body, event_id = validate_webhook_payload({"id": "abc", "content": {"value": 1}})
    assert body["id"] == "abc" and event_id == "abc"
    with pytest.raises(ValueError):
        validate_webhook_payload(["not", "an", "object"])
    with pytest.raises(ValueError):
        validate_webhook_payload({"event_id": "x" * 129})
    signature = "sha256=" + hmac.new(b"secret", b"{}", hashlib.sha256).hexdigest()
    assert verify_webhook_signature("secret", b"{}", signature)


def test_run_check_updates_schedule_and_dry_run_rollout(stores) -> None:
    service = _service(stores)
    monitor = _price_monitor(service, delivery={"destination": "dry_run"})
    service.fetcher = lambda _url: HttpResponse(200, "<span>$44.00</span>")
    result = service.run_check(monitor, now=1000)
    assert result.monitor.last_value == 44.0
    assert result.monitor.last_status == "ok"
    assert result.events[0].delivery_status == "dry_run"
    assert result.monitor.next_check_at == next_check_time(result.monitor, 1000)
    assert result.monitor.next_check_at is not None and result.monitor.next_check_at > 1000
    _, inbox_store = stores
    items, _ = inbox_store.list_for_user("alice@example.com")
    assert items == []


def test_quiet_hours_defer_delivery_until_window_ends(stores) -> None:
    service = _service(stores)
    monitor = _price_monitor(
        service,
        timezone="America/New_York",
        quiet_hours={"start": "22:00", "end": "07:00"},
        delivery={"destination": "inbox"},
    )
    # 2026-01-15 23:00 New York.
    from datetime import datetime
    from zoneinfo import ZoneInfo

    new_york = ZoneInfo("America/New_York")
    night = int(datetime(2026, 1, 15, 23, 0, tzinfo=new_york).timestamp())
    first = service.process_observation(
        monitor,
        SourceObservation(status="ok", value=44.0, observed_at=night),
        now=night,
    )
    assert first.events[0].delivery_status == "pending"
    assert first.delivered_events == []
    _, inbox_store = stores
    assert inbox_store.list_for_user("alice@example.com")[0] == []
    day = int(datetime(2026, 1, 16, 7, 1, tzinfo=new_york).timestamp())
    delivered = service.deliver_due_events(first.monitor, now=day)
    assert [event.delivery_status for event in delivered] == ["delivered"]
    items, _ = inbox_store.list_for_user("alice@example.com")
    assert len(items) == 1
