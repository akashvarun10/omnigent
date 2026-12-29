"""Runner-side handlers for the ``sys_bot_*`` tools.

Proxies each tool to the Omnigent server's ``/v1/bots`` REST endpoints and
forwards ``ORCHESTRATION_SOURCE_HEADER`` whenever a calling ``conversation_id``
is present so the server can attribute and authorize the request.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

import httpx

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.stores.memory_store import MAX_DESCRIPTION_LENGTH
from omnigent.tools.builtins.bots import (
    MAX_BOT_AVATAR_SEED_LENGTH,
    MAX_BOT_NAME_LENGTH,
    MAX_BOT_SLUG_LENGTH,
    MAX_BOT_TITLE_LENGTH,
)

_TIMEOUT = 30.0
_STRING_EDITABLE_LIMITS: dict[str, int | None] = {
    "name": MAX_BOT_NAME_LENGTH,
    "title": MAX_BOT_TITLE_LENGTH,
    "instructions": None,
    "slug": MAX_BOT_SLUG_LENGTH,
}
_NULLABLE_STRING_EDITABLE_LIMITS: dict[str, int | None] = {
    "avatar_seed": MAX_BOT_AVATAR_SEED_LENGTH,
    "default_agent_id": None,
    "default_model": None,
    "default_reasoning_effort": None,
    "execution_mode": None,
}


def _headers(source_id: str | None) -> dict[str, str] | None:
    return {ORCHESTRATION_SOURCE_HEADER: source_id} if source_id else None


def _error_json(message: str, **extra: Any) -> str:
    return json.dumps({"error": message, **extra})


def _http_error(tool_name: str, response: httpx.Response) -> str:
    detail: str | None = None
    try:
        body = response.json()
        if isinstance(body, dict):
            error = body.get("error")
            if isinstance(error, dict) and isinstance(error.get("message"), str):
                detail = error["message"]
            elif isinstance(body.get("detail"), str):
                detail = body["detail"]
    except (ValueError, AttributeError):
        detail = None
    if not detail:
        detail = response.text[:1000]
    return _error_json(f"{tool_name} failed: HTTP {response.status_code}", detail=detail)


def _response_json(tool_name: str, response: httpx.Response) -> str:
    if response.is_error:
        return _http_error(tool_name, response)
    try:
        return json.dumps(response.json())
    except ValueError:
        return _error_json(
            f"{tool_name}: server returned invalid JSON",
            detail=response.text[:1000],
        )


def _non_empty_string(args: dict[str, Any], key: str, *, max_length: int | None = None) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be a non-empty string")
    trimmed = value.strip()
    if max_length is not None and len(trimmed) > max_length:
        raise ValueError(f"{key} must be at most {max_length} characters")
    return trimmed


def _segment(value: str) -> str:
    return quote(value, safe="")


def _collect_bot_fields(args: dict[str, Any], *, allow_null: bool) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    for key, max_length in _STRING_EDITABLE_LIMITS.items():
        if key not in args:
            continue
        payload[key] = _non_empty_string(args, key, max_length=max_length)
    for key, max_length in _NULLABLE_STRING_EDITABLE_LIMITS.items():
        if key not in args:
            continue
        value = args[key]
        if value is None and allow_null:
            payload[key] = None
            continue
        if not isinstance(value, str):
            expected = "a string or null" if allow_null else "a string"
            raise ValueError(f"{key} must be {expected}")
        if max_length is not None and len(value) > max_length:
            raise ValueError(f"{key} must be at most {max_length} characters")
        payload[key] = value
    if "linked_project_ids" in args:
        project_ids = args["linked_project_ids"]
        if not isinstance(project_ids, list) or not all(
            isinstance(item, str) and item.strip() for item in project_ids
        ):
            raise ValueError("linked_project_ids must be a list of non-empty strings")
        payload["linked_project_ids"] = [item.strip() for item in project_ids]
    return payload


async def _request_json(
    tool_name: str,
    client: httpx.AsyncClient | None,
    method: str,
    path: str,
    source_id: str | None,
    *,
    params: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
) -> str:
    if client is None:
        return _error_json(f"{tool_name} requires server access")
    try:
        response = await client.request(
            method,
            path,
            params=params,
            json=json_body,
            headers=_headers(source_id),
            timeout=_TIMEOUT,
        )
    except httpx.HTTPError as exc:
        return _error_json(f"{tool_name}: server unreachable: {exc}")
    return _response_json(tool_name, response)


async def execute_bot_list(
    args: dict[str, Any],
    client: httpx.AsyncClient | None,
    source_id: str | None,
) -> str:
    """List all Omnigent bots via ``GET /v1/bots``."""
    del args
    return await _request_json("sys_bot_list", client, "GET", "/v1/bots", source_id)


async def execute_bot_create(
    args: dict[str, Any],
    client: httpx.AsyncClient | None,
    source_id: str | None,
) -> str:
    """Create a specialist bot via ``POST /v1/bots``."""
    try:
        payload = _collect_bot_fields(args, allow_null=False)
        for required in ("name", "title", "instructions"):
            if required not in payload:
                raise ValueError(f"{required} is required")
    except ValueError as exc:
        return _error_json(str(exc))
    return await _request_json(
        "sys_bot_create",
        client,
        "POST",
        "/v1/bots",
        source_id,
        json_body=payload,
    )


async def execute_bot_update(
    args: dict[str, Any],
    client: httpx.AsyncClient | None,
    source_id: str | None,
) -> str:
    """Update an existing bot via ``PATCH /v1/bots/{id}``."""
    try:
        bot_id = _non_empty_string(args, "bot_id")
        payload = _collect_bot_fields(args, allow_null=True)
        if not payload:
            raise ValueError("nothing to update: pass at least one editable bot field")
    except ValueError as exc:
        return _error_json(str(exc))
    return await _request_json(
        "sys_bot_update",
        client,
        "PATCH",
        f"/v1/bots/{_segment(bot_id)}",
        source_id,
        json_body=payload,
    )


async def execute_bot_message(
    args: dict[str, Any],
    client: httpx.AsyncClient | None,
    source_id: str | None,
) -> str:
    """Send a typed delegation message to a bot via ``POST /v1/bots/{id}/message``."""
    try:
        target_bot = _non_empty_string(args, "target_bot")
        payload: dict[str, Any] = {"task": _non_empty_string(args, "task")}
        for key in ("constraints", "expected_output", "context_mode"):
            if key not in args:
                continue
            value = args[key]
            if not isinstance(value, str):
                raise ValueError(f"{key} must be a string")
            payload[key] = value
        if "project_id" in args:
            payload["project_id"] = _non_empty_string(args, "project_id")
        if "create_topic_thread" in args:
            if not isinstance(args["create_topic_thread"], bool):
                raise ValueError("create_topic_thread must be true or false")
            payload["create_topic_thread"] = args["create_topic_thread"]
    except ValueError as exc:
        return _error_json(str(exc))
    return await _request_json(
        "sys_bot_message",
        client,
        "POST",
        f"/v1/bots/{_segment(target_bot)}/message",
        source_id,
        json_body=payload,
    )


async def execute_bot_project_context(
    args: dict[str, Any],
    client: httpx.AsyncClient | None,
    source_id: str | None,
) -> str:
    """Read a bot's sanitized project context digest."""
    try:
        bot_id = _non_empty_string(args, "bot_id")
        project_id = _non_empty_string(args, "project_id")
    except ValueError as exc:
        return _error_json(str(exc))
    return await _request_json(
        "sys_bot_project_context",
        client,
        "GET",
        f"/v1/bots/{_segment(bot_id)}/projects/{_segment(project_id)}/context",
        source_id,
    )


async def execute_bot_memory_read(
    args: dict[str, Any],
    client: httpx.AsyncClient | None,
    source_id: str | None,
) -> str:
    """List or read scoped memory entries for a bot via ``GET /v1/bots/{id}/memory``."""
    try:
        bot_id = _non_empty_string(args, "bot_id")
        params: dict[str, str] | None = None
        if "path" in args and args["path"] is not None:
            params = {"path": _non_empty_string(args, "path")}
    except ValueError as exc:
        return _error_json(str(exc))
    return await _request_json(
        "sys_bot_memory_read",
        client,
        "GET",
        f"/v1/bots/{_segment(bot_id)}/memory",
        source_id,
        params=params,
    )


async def execute_bot_memory_write(
    args: dict[str, Any],
    client: httpx.AsyncClient | None,
    source_id: str | None,
) -> str:
    """Write a scoped memory entry for a bot via ``PUT /v1/bots/{id}/memory``."""
    try:
        bot_id = _non_empty_string(args, "bot_id")
        path = _non_empty_string(args, "path")
        content = args.get("content")
        if not isinstance(content, str):
            raise ValueError("content must be a string")
        payload: dict[str, Any] = {"path": path, "content": content}
        if "description" in args and args["description"] is not None:
            description = args["description"]
            if not isinstance(description, str) or len(description) > MAX_DESCRIPTION_LENGTH:
                raise ValueError(
                    f"description must be a string of at most {MAX_DESCRIPTION_LENGTH} characters"
                )
            payload["description"] = description
    except ValueError as exc:
        return _error_json(str(exc))
    return await _request_json(
        "sys_bot_memory_write",
        client,
        "PUT",
        f"/v1/bots/{_segment(bot_id)}/memory",
        source_id,
        json_body=payload,
    )


async def execute_bot_memory_patch(
    args: dict[str, Any],
    client: httpx.AsyncClient | None,
    source_id: str | None,
) -> str:
    """Patch curated or topic bot memory via ``POST /v1/bots/{id}/memory/patch``."""
    try:
        bot_id = _non_empty_string(args, "bot_id")
        target = _non_empty_string(args, "target")
        if target not in ("core", "user_profile", "topic", "playbook"):
            raise ValueError("target must be one of 'core', 'user_profile', 'topic', 'playbook'")
        action = _non_empty_string(args, "action")
        if action not in ("add", "replace", "remove"):
            raise ValueError("action must be one of 'add', 'replace', 'remove'")
        payload: dict[str, Any] = {"target": target, "action": action}
        for key in ("content", "old_text", "path", "description"):
            if key in args and args[key] is not None:
                val = args[key]
                if not isinstance(val, str):
                    raise ValueError(f"{key} must be a string")
                if key == "description" and len(val) > MAX_DESCRIPTION_LENGTH:
                    raise ValueError(
                        f"description must be at most {MAX_DESCRIPTION_LENGTH} characters"
                    )
                payload[key] = val
    except ValueError as exc:
        return _error_json(str(exc))
    return await _request_json(
        "sys_bot_memory_patch",
        client,
        "POST",
        f"/v1/bots/{_segment(bot_id)}/memory/patch",
        source_id,
        json_body=payload,
    )


async def execute_bot_recall(
    args: dict[str, Any],
    client: httpx.AsyncClient | None,
    source_id: str | None,
) -> str:
    """Search a bot's episodic history via ``POST /v1/bots/{id}/recall``."""
    try:
        bot_id = _non_empty_string(args, "bot_id")
        query = _non_empty_string(args, "query", max_length=400)
        payload: dict[str, Any] = {"query": query}
        if "include_projects" in args and args["include_projects"] is not None:
            if not isinstance(args["include_projects"], bool):
                raise ValueError("include_projects must be true or false")
            payload["include_projects"] = args["include_projects"]
        if "limit" in args and args["limit"] is not None:
            limit = args["limit"]
            if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= 20):
                raise ValueError("limit must be an integer between 1 and 20")
            payload["limit"] = limit
    except ValueError as exc:
        return _error_json(str(exc))
    return await _request_json(
        "sys_bot_recall",
        client,
        "POST",
        f"/v1/bots/{_segment(bot_id)}/recall",
        source_id,
        json_body=payload,
    )
