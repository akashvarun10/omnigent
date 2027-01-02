"""Production HTTP outbound transport for Slack and Telegram text replies.

The transport performs one provider request per call and maps provider errors to
the delivery ledger's retry policy. Tests inject an ``httpx.Client`` backed by a
mock transport; production reads bot tokens from the environment per send.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import Any

import httpx

from omnigent.messaging.contracts import DeliveryResult, Provider
from omnigent.messaging.delivery import DeliveryAttempt

_SLACK_TOKEN_ENV = "OMNIGENT_MESSAGING_SLACK_BOT_TOKEN"
_TELEGRAM_TOKEN_ENV = "OMNIGENT_MESSAGING_TELEGRAM_BOT_TOKEN"
_TOKEN_URL_SAFE = re.compile(r"[^A-Za-z0-9_:-]")


def _clean_error_code(value: object, *, fallback: str) -> str:
    cleaned = _TOKEN_URL_SAFE.sub("_", str(value or fallback)).strip("_")
    return cleaned[:60] or fallback


def _retry_after(response: httpx.Response, body: Mapping[str, Any] | None = None) -> int:
    header = response.headers.get("retry-after")
    if header:
        try:
            return max(1, int(float(header)))
        except ValueError:
            pass
    if isinstance(body, Mapping):
        raw = body.get("retry_after")
        if raw is None and isinstance(body.get("parameters"), Mapping):
            raw = body["parameters"].get("retry_after")
        try:
            if raw is not None:
                return max(1, int(float(raw)))
        except (TypeError, ValueError):
            pass
    return 60


def _json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        parsed = response.json()
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


class HttpChannelTransport:
    """Send Slack and Telegram text replies over provider HTTP endpoints."""

    def __init__(
        self,
        *,
        client: httpx.Client | None = None,
        tokens: Mapping[str, str] | None = None,
        timeout: float = 10.0,
    ) -> None:
        self._client = client or httpx.Client(timeout=timeout)
        self._owns_client = client is None
        self._tokens = dict(tokens) if tokens is not None else None

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _token(self, provider: Provider) -> str:
        if self._tokens is not None:
            return str(self._tokens.get(provider.value) or "")
        env_name = {
            Provider.SLACK: _SLACK_TOKEN_ENV,
            Provider.TELEGRAM: _TELEGRAM_TOKEN_ENV,
        }.get(provider, "")
        return os.environ.get(env_name, "") if env_name else ""

    def send(self, attempt: DeliveryAttempt) -> DeliveryResult:
        provider = Provider(attempt.delivery.provider)
        if provider is Provider.SLACK:
            return self._send_slack(attempt)
        if provider is Provider.TELEGRAM:
            return self._send_telegram(attempt)
        return DeliveryResult(
            ok=False,
            retryable=False,
            error_code="outbound_not_supported",
        )

    def _send_slack(self, attempt: DeliveryAttempt) -> DeliveryResult:
        token = self._token(Provider.SLACK)
        if not token:
            return DeliveryResult(
                ok=False,
                retryable=False,
                error_code="outbound_not_configured",
            )
        method = str(attempt.preview.get("method") or "chat.postMessage")
        if method not in ("chat.postMessage", "chat.update"):
            return DeliveryResult(ok=False, retryable=False, error_code="outbound_not_supported")
        payload = attempt.preview.get("payload")
        url = f"https://slack.com/api/{method}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        }
        try:
            response = self._client.post(url, json=payload, headers=headers)
        except httpx.TimeoutException:
            return DeliveryResult(ok=False, retryable=True, error_code="timeout")
        except httpx.HTTPError:
            return DeliveryResult(ok=False, retryable=True, error_code="transport_error")
        body = _json_object(response)
        if response.status_code == 429:
            return DeliveryResult(
                ok=False,
                retryable=True,
                retry_after_seconds=_retry_after(response, body),
                error_code="rate_limited",
                http_status=429,
            )
        if response.status_code >= 500:
            return DeliveryResult(
                ok=False,
                retryable=True,
                error_code="provider_unavailable",
                http_status=response.status_code,
            )
        if response.status_code >= 400:
            return DeliveryResult(
                ok=False,
                retryable=False,
                error_code=f"http_{response.status_code}",
                http_status=response.status_code,
            )
        if body.get("ok") is True:
            message = body.get("message")
            provider_message_id = body.get("ts")
            if provider_message_id is None and isinstance(message, Mapping):
                provider_message_id = message.get("ts")
            return DeliveryResult(
                ok=True,
                provider_message_id=(
                    str(provider_message_id) if provider_message_id is not None else None
                ),
                http_status=response.status_code,
            )
        slack_error = body.get("error") or "slack_error"
        if str(slack_error) in ("ratelimited", "rate_limited"):
            return DeliveryResult(
                ok=False,
                retryable=True,
                retry_after_seconds=_retry_after(response, body),
                error_code="rate_limited",
                http_status=response.status_code,
            )
        return DeliveryResult(
            ok=False,
            retryable=False,
            error_code=_clean_error_code(slack_error, fallback="slack_error"),
            http_status=response.status_code,
        )

    def _send_telegram(self, attempt: DeliveryAttempt) -> DeliveryResult:
        token = self._token(Provider.TELEGRAM)
        if not token:
            return DeliveryResult(
                ok=False,
                retryable=False,
                error_code="outbound_not_configured",
            )
        method = str(attempt.preview.get("method") or "sendMessage")
        if method not in ("sendMessage", "editMessageText"):
            return DeliveryResult(ok=False, retryable=False, error_code="outbound_not_supported")
        payload = attempt.preview.get("payload")
        url = f"https://api.telegram.org/bot{token}/{method}"
        try:
            response = self._client.post(url, json=payload)
        except httpx.TimeoutException:
            return DeliveryResult(ok=False, retryable=True, error_code="timeout")
        except httpx.HTTPError:
            return DeliveryResult(ok=False, retryable=True, error_code="transport_error")
        body = _json_object(response)
        if response.status_code == 429:
            return DeliveryResult(
                ok=False,
                retryable=True,
                retry_after_seconds=_retry_after(response, body),
                error_code="rate_limited",
                http_status=429,
            )
        if response.status_code >= 500:
            return DeliveryResult(
                ok=False,
                retryable=True,
                error_code="provider_unavailable",
                http_status=response.status_code,
            )
        if response.status_code >= 400:
            description = body.get("description") or f"http_{response.status_code}"
            return DeliveryResult(
                ok=False,
                retryable=False,
                error_code=_clean_error_code(description, fallback="telegram_error"),
                http_status=response.status_code,
            )
        if body.get("ok") is True:
            result = body.get("result")
            message_id = result.get("message_id") if isinstance(result, Mapping) else None
            return DeliveryResult(
                ok=True,
                provider_message_id=str(message_id) if message_id is not None else None,
                http_status=response.status_code,
            )
        error = body.get("description") or body.get("error_code") or "telegram_error"
        return DeliveryResult(
            ok=False,
            retryable=False,
            error_code=_clean_error_code(error, fallback="telegram_error"),
            http_status=response.status_code,
        )


__all__ = ["HttpChannelTransport"]
