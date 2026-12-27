"""Unit tests for ``sys_session_create`` standalone and role orchestration support."""

from __future__ import annotations

import json
from uuid import uuid4

import httpx
import pytest

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runner.tool_dispatch import (
    ORCHESTRATED_BY_LABEL_KEY,
    SESSION_ROLE_LABEL_KEY,
    _build_session_create_body,
    execute_tool,
)
from omnigent.tools.builtins.spawn import SysSessionCreateTool


def test_sys_session_create_schema_exposes_standalone_and_role() -> None:
    schema = SysSessionCreateTool().get_schema()
    params = schema["function"]["parameters"]
    props = params["properties"]

    assert "standalone" in props
    assert props["standalone"]["type"] == "boolean"
    assert "standalone" not in params["required"]

    assert "role" in props
    assert props["role"]["type"] == "string"
    assert "role" not in params["required"]
    role_desc = props["role"]["description"]
    for example in ("orchestrator", "coder", "reviewer"):
        assert example in role_desc

    assert params["additionalProperties"] is False


def test_build_session_create_body_default_preserves_backward_compatibility() -> None:
    body = _build_session_create_body(
        "ag_worker",
        "conv_parent",
        "Subtask",
        model="claude-sonnet",
        reasoning_effort="high",
    )
    assert body == {
        "agent_id": "ag_worker",
        "parent_session_id": "conv_parent",
        "title": "Subtask",
        "model_override": "claude-sonnet",
        "reasoning_effort": "high",
    }
    assert "standalone" not in body
    assert "labels" not in body


def test_build_session_create_body_standalone_with_role() -> None:
    body = _build_session_create_body(
        "ag_codex",
        "conv_orch",
        "Implement auth",
        standalone=True,
        role="  coder  ",
    )
    assert body == {
        "agent_id": "ag_codex",
        "title": "Implement auth",
        "standalone": True,
        "labels": {
            ORCHESTRATED_BY_LABEL_KEY: "conv_orch",
            SESSION_ROLE_LABEL_KEY: "coder",
        },
    }
    assert "parent_session_id" not in body


def test_build_session_create_body_standalone_without_role() -> None:
    body = _build_session_create_body(
        "ag_codex",
        "conv_orch",
        "Implement auth",
        standalone=True,
    )
    assert body == {
        "agent_id": "ag_codex",
        "title": "Implement auth",
        "standalone": True,
        "labels": {
            ORCHESTRATED_BY_LABEL_KEY: "conv_orch",
        },
    }
    assert "parent_session_id" not in body


def test_build_session_create_body_nested_with_role_keeps_parent_session_id() -> None:
    body = _build_session_create_body(
        "ag_codex",
        "conv_orch",
        "Review PR",
        standalone=False,
        role="reviewer",
    )
    assert body == {
        "agent_id": "ag_codex",
        "parent_session_id": "conv_orch",
        "title": "Review PR",
        "labels": {
            SESSION_ROLE_LABEL_KEY: "reviewer",
        },
    }
    assert "standalone" not in body


@pytest.mark.asyncio
async def test_execute_session_create_standalone_defaults_placement_to_same_host() -> None:
    captured: list[tuple[str, dict[str, str], dict[str, object]]] = []
    created_id = uuid4().hex

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/projects/proj_1":
            return httpx.Response(200, json={"id": "proj_1", "name": "Kanban Demo"})
        body = json.loads(request.content)
        captured.append((request.url.path, dict(request.headers), body))
        return httpx.Response(
            201,
            json={
                "id": created_id,
                "agent_id": "ag_codex",
                "title": "Implement auth",
                "status": "created",
                "project_id": "proj_1",
                "family": None,
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps(
                    {
                        "agent_id": "ag_codex",
                        "standalone": True,
                        "role": "coder",
                        "title": "Implement auth",
                    }
                ),
                server_client=client,
                conversation_id="conv_orch",
            )
        )

    assert "error" not in result, result
    assert result["conversation_id"] == created_id
    assert result["kind"] == "default"
    assert result["family"] is None
    assert result["standalone"] is True
    assert result["role"] == "coder"
    assert result["project_id"] == "proj_1"
    assert result["project_name"] == "Kanban Demo"

    assert len(captured) == 1
    path, headers, body = captured[0]
    assert path == "/v1/sessions/orchestrated"
    assert headers[ORCHESTRATION_SOURCE_HEADER.lower()] == "conv_orch"
    assert "parent_session_id" not in body
    assert body["standalone"] is True
    assert body["labels"] == {
        ORCHESTRATED_BY_LABEL_KEY: "conv_orch",
        SESSION_ROLE_LABEL_KEY: "coder",
    }


@pytest.mark.asyncio
async def test_execute_session_create_standalone_rejects_child_placement() -> None:
    called = False

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(201, json={"id": uuid4().hex})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps(
                    {
                        "agent_id": "ag_codex",
                        "placement": "child",
                        "standalone": True,
                    }
                ),
                server_client=client,
                conversation_id="conv_orch",
            )
        )

    assert "standalone=true cannot be combined with placement='child'" in result["error"]
    assert not called


@pytest.mark.asyncio
async def test_execute_session_create_standalone_rejects_config_path() -> None:
    called = False

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(201, json={"id": uuid4().hex})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps(
                    {
                        "config_path": "agent.yaml",
                        "standalone": True,
                    }
                ),
                server_client=client,
                conversation_id="conv_orch",
            )
        )

    assert result == {"error": "Standalone sessions require agent_id"}
    assert not called


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bad_args", "expected_error"),
    [
        ({"agent_id": "ag_1", "standalone": "true"}, "standalone must be a boolean"),
        ({"agent_id": "ag_1", "standalone": 1}, "standalone must be a boolean"),
        ({"agent_id": "ag_1", "role": ""}, "role must be a nonempty string"),
        ({"agent_id": "ag_1", "role": "   "}, "role must be a nonempty string"),
        ({"agent_id": "ag_1", "role": 123}, "role must be a nonempty string"),
        ({"agent_id": "ag_1", "role": "x" * 65}, "role must be at most 64 characters"),
    ],
)
async def test_execute_session_create_validates_standalone_and_role(
    bad_args: dict[str, object], expected_error: str
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected HTTP call to {request.url}")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps(bad_args),
                server_client=client,
                conversation_id="conv_orch",
            )
        )

    assert expected_error in result["error"]


@pytest.mark.asyncio
async def test_execute_session_create_default_nested_placement_unchanged() -> None:
    captured: list[tuple[str, dict[str, object]]] = []
    created_id = uuid4().hex

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.append((request.url.path, body))
        return httpx.Response(
            201,
            json={
                "id": created_id,
                "agent_id": "ag_codex",
                "family": {"id": "conv_orch"},
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps({"agent_id": "ag_codex", "placement": "same_host"}),
                server_client=client,
                conversation_id="conv_orch",
            )
        )

    assert "error" not in result, result
    assert result["family"] == {"id": "conv_orch"}
    assert "standalone" not in result
    assert "role" not in result

    assert len(captured) == 1
    path, body = captured[0]
    assert path == "/v1/sessions/orchestrated"
    assert "standalone" not in body
    assert "labels" not in body
