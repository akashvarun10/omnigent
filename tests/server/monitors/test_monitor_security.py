"""Security controls for monitor fetching, extraction, and webhooks."""

from __future__ import annotations

import gzip
import hashlib
import hmac
import json
import socket
import time

import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.monitors import sources
from omnigent.server.monitors.service import MonitorService
from omnigent.server.monitors.sources import (
    MAX_PAYLOAD_BYTES,
    SourceDestinationError,
    SourceResponseTooLarge,
    _decode_bounded_body,
    _public_http_client,
    _public_network_backend,
    default_http_fetcher,
    parse_source_payload,
    require_public_url,
)
from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore
from omnigent.stores.monitor_store.sqlalchemy_store import SqlAlchemyMonitorStore


def _addr_info(ip: str, port: int = 443) -> list[tuple]:
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sockaddr = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
    return [(family, socket.SOCK_STREAM, 6, "", sockaddr)]


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://10.0.0.5/",
        "http://169.254.169.254/latest/meta-data",
        "http://[::1]/",
        "http://0.0.0.0/",
        "http://user:pass@example.com/",
    ],
)
def test_non_public_or_credential_destinations_are_rejected(url: str) -> None:
    with pytest.raises(ValueError):
        default_http_fetcher(url)


def test_dns_is_checked_at_connection_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, **kwargs: _addr_info("10.1.2.3", port),
    )
    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not connect")),
    )
    with pytest.raises(SourceDestinationError):
        default_http_fetcher("https://public.example.com/")
    with pytest.raises(SourceDestinationError):
        _public_network_backend().connect_tcp("internal.example.com", 443)


def test_dns_rebinding_is_rechecked_when_tcp_connects(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = [
        _addr_info("93.184.216.34"),
        _addr_info("127.0.0.1"),
    ]
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, **kwargs: answers.pop(0))
    assert require_public_url("https://rebind.example.com/") == "https://rebind.example.com/"
    with pytest.raises(SourceDestinationError):
        _public_network_backend().connect_tcp("rebind.example.com", 443)


def test_every_redirect_is_validated_before_connecting(monkeypatch: pytest.MonkeyPatch) -> None:
    original_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host: str, port: int, **kwargs: object) -> list[tuple]:
        if host == "public.example.com":
            return _addr_info("93.184.216.34", int(port))
        return original_getaddrinfo(host, port, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    calls: list[str] = []

    class FakeResponse:
        status_code = 302
        headers = {"location": "http://127.0.0.1/private"}
        encoding = "utf-8"

        def __enter__(self) -> FakeResponse:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def iter_raw(self, chunk_size: int = 8192):
            raise AssertionError("redirect body must not be buffered")

    class FakeClient:
        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def stream(self, method: str, url: str) -> FakeResponse:
            calls.append(url)
            return FakeResponse()

    monkeypatch.setattr(sources, "_public_http_client", lambda: FakeClient())
    with pytest.raises(SourceDestinationError):
        default_http_fetcher("https://public.example.com/start")
    assert calls == ["https://public.example.com/start"]


def test_public_client_ignores_ambient_proxy_and_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")
    with _public_http_client() as client:
        assert client._trust_env is False
        assert client.auth is None
        assert client._transport.__class__.__name__ == "_PublicOnlyTransport"
        pool = client._transport._pool
        assert pool.__class__.__name__ == "ConnectionPool"
        assert pool._proxy is None
        assert pool._network_backend.__class__.__name__ == "_PublicOnlyNetworkBackend"


def test_streaming_caps_raw_and_decoded_bytes_and_total_time() -> None:
    too_large_raw = [b"a" * 20, b"b" * 20]
    with pytest.raises(SourceResponseTooLarge):
        _decode_bounded_body(too_large_raw, "", max_raw=30, max_decoded=100)
    compressed = gzip.compress(b"a" * 1000)
    with pytest.raises(SourceResponseTooLarge):
        _decode_bounded_body([compressed], "gzip", max_raw=10_000, max_decoded=100)
    assert _decode_bounded_body([b"hello"], "", max_raw=10, max_decoded=10) == b"hello"
    with pytest.raises(TimeoutError):
        _decode_bounded_body(
            [b"late"],
            "",
            deadline=time.monotonic() - 1,
        )


def test_default_fetcher_reads_response_incrementally_with_decoded_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda host, port, **kwargs: _addr_info("93.184.216.34", port)
    )

    class Response:
        status_code = 200
        headers = {"content-encoding": "gzip"}
        encoding = "utf-8"

        def __enter__(self) -> Response:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def iter_raw(self, chunk_size: int = 8192):
            yield gzip.compress(b"x" * 1000)

    class Client:
        def __enter__(self) -> Client:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def stream(self, method: str, url: str) -> Response:
            return Response()

    monkeypatch.setattr(sources, "_public_http_client", lambda: Client())
    monkeypatch.setattr(sources, "MAX_RESPONSE_DECODED_BYTES", 100)
    with pytest.raises(SourceResponseTooLarge):
        default_http_fetcher("https://public.example.com/")


def test_regex_extraction_is_restricted_and_time_bounded() -> None:
    from omnigent.entities.monitor import Monitor

    monitor = Monitor(
        id="1" * 32,
        user_id="local",
        name="Regex",
        source_type="generic",
        source_config={},
        extraction={"regex": "(a|aa)+$", "group": 0},
        comparison="changed",
        threshold=None,
        quiet_hours=None,
        timezone="UTC",
        cooldown_seconds=0,
        delivery={"destination": "dry_run"},
        schedule_rrule=None,
        created_at=1000,
    )
    started = time.monotonic()
    observation = parse_source_payload(monitor, "a" * 5000 + "!", now=1000)
    assert observation.status == "unavailable"
    assert "timed out" in (observation.error or "")
    assert time.monotonic() - started < 1.0

    unsafe = Monitor(
        **{
            **monitor.__dict__,
            "extraction": {"regex": "(a+)+$", "group": 0},
        }
    )
    observation = parse_source_payload(unsafe, "a" * 5000 + "!", now=1000)
    assert observation.status == "unavailable"
    assert "nested ambiguous" in (observation.error or "")


def test_webhook_identity_is_authenticated_not_header_override(db_uri: str) -> None:
    store = SqlAlchemyMonitorStore(db_uri)
    inbox = SqlAlchemyInboxItemStore(db_uri)
    service = MonitorService(store, inbox_store=inbox, clock=lambda: 1000)
    monitor = service.create_monitor(
        "alice@example.com",
        name="Webhook",
        source_type="generic",
        source_config={},
        extraction={"json_path": "content.price"},
        comparison="below",
        threshold=45,
        delivery={"destination": "inbox"},
        webhook_secret="secret-token",
    )
    body = json.dumps(
        {"event_id": "evt-signed", "observed_at": 1000, "content": {"price": 44}}
    ).encode()
    signature = hmac.new(b"secret-token", body, hashlib.sha256).hexdigest()
    first = service.ingest_webhook(monitor, body, signature=signature, now=1000)
    assert first.duplicate is False
    with pytest.raises(OmnigentError) as mismatch:
        service.ingest_webhook(
            monitor, body, signature=signature, now=1001, header_event_id="evt-attacker"
        )
    assert mismatch.value.code == ErrorCode.INVALID_INPUT
    assert len(service.store.list_events(monitor.id)) == 1


def test_webhook_oversized_body_rejected_before_parsing(db_uri: str) -> None:
    store = SqlAlchemyMonitorStore(db_uri)
    service = MonitorService(store, clock=lambda: 1000)
    monitor = service.create_monitor(
        "alice@example.com",
        name="Webhook",
        source_type="generic",
        source_config={},
        extraction={},
        comparison="exists",
        threshold=None,
        delivery={"destination": "dry_run"},
        webhook_secret="secret-token",
    )
    oversized = b"x" * (MAX_PAYLOAD_BYTES + 1)
    with pytest.raises(OmnigentError) as error:
        service.ingest_webhook(monitor, oversized, signature="ignored", now=1000)
    assert error.value.code == ErrorCode.INVALID_INPUT
    assert "too large" in str(error.value)
