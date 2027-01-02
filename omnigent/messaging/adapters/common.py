"""Shared parsing helpers for provider adapters."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from omnigent.messaging.contracts import MalformedProviderEvent


def decode_json_object(raw_body: bytes) -> dict[str, Any]:
    try:
        decoded = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MalformedProviderEvent("Provider body is not valid JSON") from exc
    if not isinstance(decoded, dict):
        raise MalformedProviderEvent("Provider body must be a JSON object")
    return decoded


def required_text(value: Any, field: str) -> str:
    if isinstance(value, (str, int)) and str(value).strip():
        return str(value).strip()
    raise MalformedProviderEvent(f"Provider event is missing {field}")


def optional_text(value: Any) -> str | None:
    if isinstance(value, (str, int)) and str(value).strip():
        return str(value).strip()
    return None


def int_value(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def ms_from_seconds(value: Any, *, default_ms: int = 0) -> int:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value * 1000)
    if isinstance(value, str):
        try:
            return int(float(value) * 1000)
        except ValueError:
            return default_ms
    return default_ms


def ms_from_slack_ts(value: Any) -> int:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(float(value) * 1000)
    if isinstance(value, str):
        try:
            return int(float(value) * 1000)
        except ValueError:
            return 0
    return 0


def ms_from_iso(value: Any) -> int:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # Discord timestamps are milliseconds; tolerate seconds for small values.
        number = int(value)
        return number if number > 10_000_000_000 else number * 1000
    if not isinstance(value, str) or not value.strip():
        return 0
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return 0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return int(parsed.timestamp() * 1000)


def truncate_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    suffix = "…"
    if max_chars <= len(suffix):
        return text[:max_chars]
    return text[: max_chars - len(suffix)] + suffix
