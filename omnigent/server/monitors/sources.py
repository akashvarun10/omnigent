"""Source adapters for proactive monitors.

Every adapter normalizes a source into the same :class:`SourceObservation`
contract. Fetched or posted external content is always treated as data: JSON is
traversed, regex extraction is bounded, URLs are validated, and stored evidence
is a small sanitized excerpt rather than arbitrary payloads.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import math
import re
import socket
import time
import zlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

from omnigent.entities.monitor import (
    MAX_MONITOR_ERROR_CHARS,
    MAX_MONITOR_URL_CHARS,
    Monitor,
)

MAX_PAYLOAD_BYTES = 1_000_000
MAX_RESPONSE_RAW_BYTES = 1_000_000
MAX_RESPONSE_DECODED_BYTES = 1_000_000
MAX_EXTRACT_PATTERN_CHARS = 512
MAX_EXTRACT_INPUT_CHARS = 1_000_000
MAX_EXTRACT_PATH_CHARS = 256
MAX_EVIDENCE_TEXT_CHARS = 500
MAX_REDIRECTS = 5
MAX_FETCH_SECONDS = 15.0
MAX_REGEX_SECONDS = 0.05
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

_BLOCKED_PAGE_MARKERS = (
    "captcha",
    "access denied",
    "are you a robot",
    "verify you are human",
    "checking your browser",
    "bot detection",
    "request blocked",
)
_PRICE_RE = re.compile(r"(?:[$€£]|USD\s*|EUR\s*|GBP\s*)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)")
_NUMBER_RE = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?")
_GITHUB_METRIC_PATHS = {
    "stars": ("stargazers_count",),
    "forks": ("forks_count",),
    "open_issues": ("open_issues_count",),
    "watchers": ("subscribers_count", "watchers_count"),
}


class SourceParseError(ValueError):
    """The source returned content the configured extraction rule cannot read."""


class SourceDestinationError(ValueError):
    """A network destination is not a public internet destination."""


class SourceResponseTooLarge(ValueError):
    """A response exceeded the raw or decoded byte cap."""


class SourceResponseError(ValueError):
    """A response used an unsupported or invalid encoding."""


@dataclass(frozen=True)
class HttpResponse:
    """Minimal HTTP response handed to adapters."""

    status_code: int
    text: str
    final_url: str | None = None


HttpFetcher = Callable[[str], HttpResponse]


@dataclass(frozen=True)
class SourceObservation:
    """Normalized result from one source check before it is persisted."""

    status: str
    value: float | None = None
    value_text: str | None = None
    source_url: str | None = None
    evidence: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    observed_at: int | None = None
    event_id: str | None = None


def _bounded_error(error: object) -> str:
    text = str(error).strip() or error.__class__.__name__
    return text[:MAX_MONITOR_ERROR_CHARS]


def sanitize_url(url: object) -> str | None:
    """Return an http(s) URL without credentials, or raise :class:`ValueError`."""
    if not isinstance(url, str):
        raise ValueError("URL must be a string")
    value = url.strip()
    if not value or len(value) > MAX_MONITOR_URL_CHARS:
        raise ValueError("URL is empty or too long")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"invalid URL: {exc}") from exc
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        raise ValueError("URL must be an http or https URL with a host")
    if parts.username is not None or parts.password is not None:
        raise ValueError("URL must not carry a username or password")
    del port
    return value


def _is_public_ip(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def resolve_public_ip(host: str, port: int) -> str:
    """Resolve *host* and require every answer to be a public IP address."""
    if not host:
        raise SourceDestinationError("destination host is required")
    literal = host.split("%", 1)[0]
    try:
        ipaddress.ip_address(literal)
    except ValueError:
        pass
    else:
        if not _is_public_ip(literal):
            raise SourceDestinationError(f"destination host {host!r} is not a public address")
        return literal
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise SourceDestinationError(f"could not resolve destination host {host!r}") from exc
    addresses: list[str] = []
    for info in infos:
        try:
            address = str(info[4][0])
        except (IndexError, TypeError):
            continue
        if address and address not in addresses:
            addresses.append(address)
    if not addresses:
        raise SourceDestinationError(f"destination host {host!r} resolved to no addresses")
    for address in addresses:
        if not _is_public_ip(address):
            raise SourceDestinationError(
                f"destination host {host!r} resolves to a non-public address"
            )
    return addresses[0]


def require_public_url(url: object) -> str:
    """Validate an HTTP(S) URL and require its host to resolve only publicly."""
    target = sanitize_url(url)
    assert target is not None
    parts = urlsplit(target)
    default_port = 443 if parts.scheme.lower() == "https" else 80
    resolve_public_ip(parts.hostname or "", parts.port or default_port)
    return target


def _public_network_backend() -> Any:
    import httpcore

    class _PublicOnlyNetworkBackend(httpcore.SyncBackend):
        """Resolve and verify at TCP connect time, then connect to the checked IP."""

        def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,
            local_address: str | None = None,
            socket_options: Any = None,
        ) -> Any:
            address = resolve_public_ip(host, port)
            return super().connect_tcp(
                address,
                port,
                timeout=timeout,
                local_address=local_address,
                socket_options=socket_options,
            )

    return _PublicOnlyNetworkBackend()


def _public_http_transport() -> Any:
    """Build an HTTP transport with no proxy, no ambient env, and public-only DNS."""
    import httpcore
    import httpx

    class _PublicOnlyTransport(httpx.HTTPTransport):
        def __init__(self) -> None:
            super().__init__(verify=True, trust_env=False, proxy=None)
            ssl_context = httpx.create_ssl_context(verify=True, trust_env=False)
            self._pool = httpcore.ConnectionPool(
                ssl_context=ssl_context,
                max_connections=1,
                max_keepalive_connections=0,
                keepalive_expiry=0.0,
                network_backend=_public_network_backend(),
            )

    return _PublicOnlyTransport()


def _public_http_client() -> Any:
    import httpx

    return httpx.Client(
        transport=_public_http_transport(),
        trust_env=False,
        proxy=None,
        auth=None,
        cookies=None,
        follow_redirects=False,
        timeout=httpx.Timeout(10.0, connect=5.0, read=5.0, write=5.0, pool=5.0),
        headers={
            "User-Agent": "OmnigentMonitor/1.0",
            "Accept-Encoding": "identity",
        },
    )


def _decode_bounded_body(
    raw_chunks: Iterable[bytes],
    content_encoding: str,
    *,
    max_raw: int | None = None,
    max_decoded: int | None = None,
    deadline: float | None = None,
) -> bytes:
    """Read a response stream with independent raw and decoded byte caps."""
    max_raw = MAX_RESPONSE_RAW_BYTES if max_raw is None else max_raw
    max_decoded = MAX_RESPONSE_DECODED_BYTES if max_decoded is None else max_decoded
    encoding = (content_encoding or "").strip().lower()
    if encoding in {"", "identity"}:
        decompressor: Any = None
    elif encoding == "gzip":
        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    elif encoding == "deflate":
        decompressor = zlib.decompressobj()
    else:
        raise SourceResponseError(f"unsupported content encoding: {encoding}")
    raw_total = 0
    decoded_total = 0
    chunks: list[bytes] = []
    for chunk in raw_chunks:
        if deadline is not None and time.monotonic() > deadline:
            raise TimeoutError("source fetch exceeded its time limit")
        raw_total += len(chunk)
        if raw_total > max_raw:
            raise SourceResponseTooLarge("source response exceeds the raw byte limit")
        if decompressor is None:
            decoded = chunk
        else:
            remaining = max_decoded - decoded_total
            try:
                decoded = decompressor.decompress(chunk, remaining + 1)
            except zlib.error as exc:
                raise SourceResponseError("invalid compressed response") from exc
        decoded_total += len(decoded)
        if decoded_total > max_decoded:
            raise SourceResponseTooLarge("source response exceeds the decoded byte limit")
        chunks.append(decoded)
    if decompressor is not None:
        remaining = max_decoded - decoded_total
        if getattr(decompressor, "unconsumed_tail", b""):
            raise SourceResponseTooLarge("source response exceeds the decoded byte limit")
        try:
            tail = decompressor.flush(remaining + 1)
        except zlib.error as exc:
            raise SourceResponseError("invalid compressed response") from exc
        if len(tail) > remaining:
            raise SourceResponseTooLarge("source response exceeds the decoded byte limit")
        chunks.append(tail)
    return b"".join(chunks)


def _read_response_text(response: Any, *, deadline: float) -> str:
    body = _decode_bounded_body(
        response.iter_raw(chunk_size=8192),
        response.headers.get("content-encoding", ""),
        deadline=deadline,
    )
    charset = response.encoding or "utf-8"
    try:
        text = body.decode(charset, errors="replace")
    except LookupError:
        text = body.decode("utf-8", errors="replace")
    return text[:MAX_EXTRACT_INPUT_CHARS]


def default_http_fetcher(url: str) -> HttpResponse:
    """Fetch *url* through public-only connections and manual bounded redirects."""
    target = require_public_url(url)
    deadline = time.monotonic() + MAX_FETCH_SECONDS
    with _public_http_client() as client:
        for redirect_count in range(MAX_REDIRECTS + 1):
            if time.monotonic() > deadline:
                raise TimeoutError("source fetch exceeded its time limit")
            target = require_public_url(target)
            with client.stream("GET", target) as response:
                if response.status_code in _REDIRECT_STATUSES:
                    location = response.headers.get("location")
                    if redirect_count >= MAX_REDIRECTS:
                        raise ValueError("source redirected too many times")
                    if not location:
                        raise ValueError("source redirect is missing a location")
                    target = urljoin(target, location)
                    continue
                text = _read_response_text(response, deadline=deadline)
                return HttpResponse(
                    status_code=response.status_code,
                    text=text,
                    final_url=target,
                )
    raise ValueError("source redirected too many times")


def _lookup_json_path(value: Any, path: str) -> Any:
    if not path or len(path) > MAX_EXTRACT_PATH_CHARS:
        raise SourceParseError("extraction json_path is empty or too long")
    current = value
    for raw_part in path.split("."):
        part = raw_part.strip()
        if not part:
            raise SourceParseError("extraction json_path has an empty segment")
        if isinstance(current, Mapping):
            if part not in current:
                return None
            current = current[part]
        elif isinstance(current, list):
            if not part.isdigit():
                return None
            index = int(part)
            if index >= len(current):
                return None
            current = current[index]
        else:
            return None
    return current


_UNSAFE_REGEX_MARKERS = (
    "(?=",
    "(?!",
    "(?<=",
    "(?<!",
    "(?>",
    "(?(",
    "(?P=",
    "\\g<",
    "\\1",
    "\\2",
    "\\3",
    "\\4",
    "\\5",
    "\\6",
    "\\7",
    "\\8",
    "\\9",
)


def _validate_restricted_regex(pattern: str, *, strict_fallback: bool = False) -> None:
    """Reject constructs that make regex extraction unbounded in practice."""
    if any(marker in pattern for marker in _UNSAFE_REGEX_MARKERS):
        raise SourceParseError("extraction regex uses a restricted construct")
    try:
        from re import _parser as sre_parse  # type: ignore[attr-defined]
    except ImportError:
        return

    def has_unbounded_repeat(sub: Any) -> bool:
        for op, av in sub.data:
            if op in {
                sre_parse.MAX_REPEAT,
                sre_parse.MIN_REPEAT,
                getattr(sre_parse, "POSSESSIVE_REPEAT", object()),
            }:
                if av[1] is None or av[1] > 10:
                    return True
            if op is sre_parse.SUBPATTERN and has_unbounded_repeat(av[3]):
                return True
        return False

    def has_branch(sub: Any) -> bool:
        for op, av in sub.data:
            if op is sre_parse.BRANCH:
                return True
            if op is sre_parse.SUBPATTERN and has_branch(av[3]):
                return True
            if op in {
                sre_parse.MAX_REPEAT,
                sre_parse.MIN_REPEAT,
                getattr(sre_parse, "POSSESSIVE_REPEAT", object()),
            } and has_branch(av[2]):
                return True
        return False

    def walk(sub: Any, repeat_depth: int = 0) -> None:
        for op, av in sub.data:
            if op in {
                sre_parse.MAX_REPEAT,
                sre_parse.MIN_REPEAT,
                getattr(sre_parse, "POSSESSIVE_REPEAT", object()),
            }:
                child = av[2]
                if strict_fallback and has_branch(child):
                    raise SourceParseError("extraction regex uses an ambiguous repetition")
                if repeat_depth > 0 and (
                    av[1] is None or av[1] > 10 or has_unbounded_repeat(child) or has_branch(child)
                ):
                    raise SourceParseError("extraction regex has nested ambiguous repetition")
                walk(child, repeat_depth + 1)
            elif op is sre_parse.SUBPATTERN:
                walk(av[3], repeat_depth)
            elif op is sre_parse.BRANCH:
                for branch in av[1]:
                    walk(branch, repeat_depth)
            elif op in {
                sre_parse.ASSERT,
                sre_parse.ASSERT_NOT,
                sre_parse.GROUPREF,
                getattr(sre_parse, "GROUPREF_EXISTS", object()),
            }:
                raise SourceParseError("extraction regex uses a restricted construct")

    walk(sre_parse.parse(pattern))


def _compile_extraction_regex(pattern: str) -> Any:
    try:
        import regex as bounded_regex
    except ImportError:
        _validate_restricted_regex(pattern, strict_fallback=True)
        try:
            return re.compile(pattern)
        except re.error as exc:
            raise SourceParseError(f"invalid extraction regex: {exc}") from exc
    _validate_restricted_regex(pattern)
    try:
        return bounded_regex.compile(pattern)
    except bounded_regex.error as exc:
        raise SourceParseError(f"invalid extraction regex: {exc}") from exc


def _search_bounded_regex(compiled: Any, text: str) -> Any:
    bounded_input = text[:MAX_EXTRACT_INPUT_CHARS]
    try:
        if "regex" in compiled.__class__.__module__:
            return compiled.search(bounded_input, timeout=MAX_REGEX_SECONDS)
        return compiled.search(bounded_input)
    except TimeoutError as exc:
        raise SourceParseError("extraction regex timed out") from exc


def _extract_from_text(extraction: Mapping[str, Any], text: str) -> Any:
    pattern = extraction.get("regex")
    if pattern is not None:
        if not isinstance(pattern, str) or not pattern or len(pattern) > MAX_EXTRACT_PATTERN_CHARS:
            raise SourceParseError("extraction regex must be 1-512 characters")
        compiled = _compile_extraction_regex(pattern)
        match = _search_bounded_regex(compiled, text)
        if match is None:
            return None
        group = extraction.get("group", 1)
        if not isinstance(group, int) or group < 0 or group > compiled.groups:
            raise SourceParseError("extraction regex group is out of range")
        return match.group(group)
    return None


def extract_raw(extraction: Mapping[str, Any], content: Any) -> Any:
    """Extract one raw value from *content* using a bounded, data-only rule."""
    if not isinstance(extraction, Mapping):
        raise SourceParseError("extraction must be an object")
    path = extraction.get("json_path") or extraction.get("field")
    if isinstance(path, str) and path:
        value = content
        if isinstance(value, (str, bytes, bytearray)):
            try:
                value = json.loads(value)
            except (TypeError, ValueError) as exc:
                raise SourceParseError("source content is not valid JSON") from exc
        return _lookup_json_path(value, path)
    if isinstance(content, Mapping):
        if "value" in content:
            return content["value"]
        content = json.dumps(content, ensure_ascii=False)
    if isinstance(content, bytes | bytearray):
        content = content.decode("utf-8", errors="replace")
    if not isinstance(content, str):
        content = str(content)
    extracted = _extract_from_text(extraction, content)
    if extracted is not None:
        return extracted
    return content


def parse_number(value: Any) -> float | None:
    """Parse a finite numeric value from a number or currency-like string."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    match = _NUMBER_RE.search(text.replace("$", "").replace("€", "").replace("£", ""))
    if match is None:
        return None
    try:
        number = float(match.group(0).replace(",", ""))
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _parse_value(monitor: Monitor, raw: Any) -> tuple[float | None, str | None]:
    if raw is None:
        return None, None
    numeric_comparison = monitor.comparison in {
        "below",
        "above",
        "at_or_below",
        "at_or_above",
        "equals",
    }
    number = parse_number(raw)
    text_value = None if numeric_comparison else str(raw).strip()[:1024]
    if numeric_comparison and number is None:
        return None, None
    return number, text_value or (None if number is None else str(raw).strip()[:1024])


def _evidence_excerpt(content: Any) -> str:
    if isinstance(content, (str, bytes, bytearray)):
        text = (
            content.decode("utf-8", errors="replace")
            if isinstance(content, (bytes, bytearray))
            else content
        )
    else:
        try:
            text = json.dumps(content, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            text = str(content)
    return " ".join(text.split())[:MAX_EVIDENCE_TEXT_CHARS]


def _base_evidence(monitor: Monitor, source_url: str | None) -> dict[str, Any]:
    evidence: dict[str, Any] = {"source_type": monitor.source_type}
    if source_url:
        evidence["url"] = source_url
    return evidence


def _blocked_text(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _BLOCKED_PAGE_MARKERS)


def _status_for_http(status_code: int, text: str) -> str | None:
    if status_code in {401, 403, 429} or _blocked_text(text):
        return "blocked"
    if status_code >= 500 or status_code in {404, 408, 410}:
        return "unavailable"
    if status_code >= 400:
        return "error"
    return None


def _extraction_regex(monitor: Monitor) -> Mapping[str, Any]:
    extraction = monitor.extraction
    if extraction.get("regex") or extraction.get("json_path") or extraction.get("field"):
        return extraction
    if monitor.source_type == "price":
        return {"regex": _PRICE_RE.pattern, "group": 1}
    return extraction


def parse_source_payload(
    monitor: Monitor,
    payload: Any,
    *,
    now: int,
    source_url: str | None = None,
    event_id: str | None = None,
) -> SourceObservation:
    """Normalize an incoming or fixture payload through the monitor's adapter."""
    observed_at = int(now)
    configured_url = (
        monitor.source_config.get("url") if isinstance(monitor.source_config, Mapping) else None
    )
    if source_url is None and isinstance(configured_url, str):
        try:
            source_url = sanitize_url(configured_url)
        except ValueError:
            source_url = None
    evidence = _base_evidence(monitor, source_url)
    if monitor.source_type == "email" and isinstance(payload, Mapping):
        evidence["subject"] = str(payload.get("subject") or "")[:200]
        evidence["from"] = str(payload.get("from") or payload.get("sender") or "")[:200]
        content: Any = "\n".join(
            str(payload.get(key) or "")
            for key in ("subject", "text", "body", "html")
            if payload.get(key)
        )
        if not content.strip():
            return SourceObservation(
                status="unavailable",
                source_url=source_url,
                evidence=evidence,
                error="email payload has no readable content",
                observed_at=observed_at,
                event_id=event_id,
            )
    elif monitor.source_type == "github" and isinstance(payload, Mapping):
        metric = monitor.source_config.get("metric")
        extraction: Mapping[str, Any] = monitor.extraction
        if (
            not extraction.get("json_path")
            and not extraction.get("field")
            and isinstance(metric, str)
        ):
            paths = _GITHUB_METRIC_PATHS.get(metric)
            if paths is not None:
                extraction = {
                    "json_path": next((path for path in paths if path in payload), paths[0])
                }
        try:
            raw = extract_raw(extraction, payload)
        except SourceParseError as exc:
            return SourceObservation(
                status="unavailable",
                source_url=source_url,
                evidence=evidence,
                error=_bounded_error(exc),
                observed_at=observed_at,
                event_id=event_id,
            )
        content = payload
        return _observation_from_raw(
            monitor, raw, content, source_url, evidence, observed_at, event_id
        )
    else:
        content = payload

    extraction = _extraction_regex(monitor)
    try:
        raw = extract_raw(extraction, content)
    except SourceParseError as exc:
        return SourceObservation(
            status="unavailable",
            source_url=source_url,
            evidence=evidence,
            error=_bounded_error(exc),
            observed_at=observed_at,
            event_id=event_id,
        )
    return _observation_from_raw(
        monitor, raw, content, source_url, evidence, observed_at, event_id
    )


def _observation_from_raw(
    monitor: Monitor,
    raw: Any,
    content: Any,
    source_url: str | None,
    evidence: dict[str, Any],
    observed_at: int,
    event_id: str | None,
) -> SourceObservation:
    try:
        value, value_text = _parse_value(monitor, raw)
    except (OSError, TypeError, ValueError) as exc:
        return SourceObservation(
            status="error",
            source_url=source_url,
            evidence={**evidence, "raw": _evidence_excerpt(raw)},
            error=_bounded_error(exc),
            observed_at=observed_at,
            event_id=event_id,
        )
    if value is None and not value_text:
        return SourceObservation(
            status="unavailable",
            source_url=source_url,
            evidence={**evidence, "excerpt": _evidence_excerpt(content)},
            error="extraction found no value",
            observed_at=observed_at,
            event_id=event_id,
        )
    excerpt = _evidence_excerpt(content)
    evidence = {**evidence, "raw": _evidence_excerpt(raw)}
    if excerpt:
        evidence["excerpt"] = excerpt
    return SourceObservation(
        status="ok",
        value=value,
        value_text=value_text,
        source_url=source_url,
        evidence=evidence,
        observed_at=observed_at,
        event_id=event_id,
    )


def _fetch_url(
    monitor: Monitor,
    fetcher: HttpFetcher,
    now: int,
) -> SourceObservation | tuple[HttpResponse, str]:
    url_value = monitor.source_config.get("url")
    try:
        url = sanitize_url(url_value)
    except ValueError as exc:
        return SourceObservation(
            status="error",
            evidence=_base_evidence(monitor, None),
            error=f"source URL is not configured: {_bounded_error(exc)}",
            observed_at=now,
        )
    assert url is not None
    try:
        response = fetcher(url)
    except Exception as exc:  # noqa: BLE001 - arbitrary fetchers report failures as data
        return SourceObservation(
            status="error",
            source_url=url,
            evidence=_base_evidence(monitor, url),
            error=_bounded_error(exc),
            observed_at=now,
        )
    if len(response.text.encode("utf-8", errors="ignore")) > MAX_RESPONSE_DECODED_BYTES:
        return SourceObservation(
            status="error",
            source_url=url,
            evidence=_base_evidence(monitor, url),
            error="source response exceeds the decoded byte limit",
            observed_at=now,
        )
    final_url = response.final_url or url
    try:
        final_url = sanitize_url(final_url) or url
    except ValueError:
        final_url = url
    failure = _status_for_http(response.status_code, response.text)
    if failure is not None:
        return SourceObservation(
            status=failure,
            source_url=final_url,
            evidence={
                **_base_evidence(monitor, final_url),
                "http_status": response.status_code,
                "excerpt": _evidence_excerpt(response.text),
            },
            error=(
                "source blocked the check"
                if failure == "blocked"
                else f"source returned HTTP {response.status_code}"
            ),
            observed_at=now,
        )
    return response, final_url


def _fetch_website_like(
    monitor: Monitor,
    fetcher: HttpFetcher,
    now: int,
) -> SourceObservation:
    fetched = _fetch_url(monitor, fetcher, now)
    if isinstance(fetched, SourceObservation):
        return fetched
    response, final_url = fetched
    evidence = {
        **_base_evidence(monitor, final_url),
        "http_status": response.status_code,
    }
    extraction = _extraction_regex(monitor)
    try:
        raw = extract_raw(extraction, response.text)
    except SourceParseError as exc:
        return SourceObservation(
            status="unavailable",
            source_url=final_url,
            evidence={**evidence, "excerpt": _evidence_excerpt(response.text)},
            error=_bounded_error(exc),
            observed_at=now,
        )
    return _observation_from_raw(monitor, raw, response.text, final_url, evidence, now, None)


def _fetch_github(monitor: Monitor, fetcher: HttpFetcher, now: int) -> SourceObservation:
    fetched = _fetch_url(monitor, fetcher, now)
    if isinstance(fetched, SourceObservation):
        return fetched
    response, final_url = fetched
    try:
        payload = json.loads(response.text)
    except ValueError as exc:
        return SourceObservation(
            status="unavailable",
            source_url=final_url,
            evidence={
                **_base_evidence(monitor, final_url),
                "http_status": response.status_code,
                "excerpt": _evidence_excerpt(response.text),
            },
            error=_bounded_error(exc),
            observed_at=now,
        )
    return parse_source_payload(monitor, payload, now=now, source_url=final_url)


def fetch_source_observation(
    monitor: Monitor,
    *,
    fetcher: HttpFetcher | None = None,
    now: int | None = None,
) -> SourceObservation:
    """Fetch and normalize one scheduled check for *monitor*."""
    observed_at = int(time.time()) if now is None else int(now)
    http_fetcher = fetcher or default_http_fetcher
    if monitor.source_type in {"price", "website"}:
        return _fetch_website_like(monitor, http_fetcher, observed_at)
    if monitor.source_type == "github":
        return _fetch_github(monitor, http_fetcher, observed_at)
    config = monitor.source_config if isinstance(monitor.source_config, Mapping) else {}
    if isinstance(config.get("url"), str):
        fetched = _fetch_url(monitor, http_fetcher, observed_at)
        if isinstance(fetched, SourceObservation):
            return fetched
        response, final_url = fetched
        try:
            payload = json.loads(response.text)
        except ValueError:
            payload = response.text
        return parse_source_payload(monitor, payload, now=observed_at, source_url=final_url)
    if monitor.source_type in {"email", "generic"}:
        return SourceObservation(
            status="unavailable",
            evidence=_base_evidence(monitor, None),
            error=(
                f"{monitor.source_type} sources are webhook-driven; no scheduled URL is configured"
            ),
            observed_at=observed_at,
        )
    return SourceObservation(
        status="error",
        evidence=_base_evidence(monitor, None),
        error=f"unsupported source type: {monitor.source_type}",
        observed_at=observed_at,
    )


def verify_webhook_signature(secret: str, body: bytes, signature: str | None) -> bool:
    """Validate an ``X-Monitor-Signature`` HMAC-SHA256 header for *body*."""
    if not secret or not signature:
        return False
    provided = signature.strip()
    if provided.lower().startswith("sha256="):
        provided = provided.split("=", 1)[1]
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(provided.lower(), expected)


def validate_webhook_payload(payload: Any) -> tuple[dict[str, Any], str]:
    """Validate a webhook envelope and return ``(body, event_id)``.

    :raises ValueError: If the envelope is malformed or too large.
    """
    if not isinstance(payload, dict):
        raise ValueError("webhook body must be a JSON object")
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if len(encoded) > MAX_PAYLOAD_BYTES:
        raise ValueError("webhook body is too large")
    event_id = payload.get("event_id") or payload.get("id")
    if event_id is None:
        event_id = hashlib.sha256(encoded).hexdigest()
    if not isinstance(event_id, str) or not event_id or len(event_id) > 128:
        raise ValueError("webhook event_id must be a non-empty string of at most 128 chars")
    observed_at = payload.get("observed_at")
    if observed_at is not None and (
        isinstance(observed_at, bool) or not isinstance(observed_at, int) or observed_at < 0
    ):
        raise ValueError("webhook observed_at must be a non-negative integer")
    return payload, event_id


def payload_or_data(payload: Mapping[str, Any]) -> Any:
    """Return the content field of a validated webhook envelope, or the envelope."""
    if "content" in payload:
        return payload["content"]
    if "payload" in payload:
        return payload["payload"]
    return payload
