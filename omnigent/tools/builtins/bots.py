"""Schema-only built-in tools for managing and delegating to Omnigent Bots.

All seven tools are runner-dispatched to the Omnigent server's ``/v1/bots``
REST routes (see ``omnigent/runner/bots.py``), mirroring the posture of
``omnigent/tools/builtins/session_projects.py`` and
``omnigent/tools/builtins/memory.py``.
"""

from __future__ import annotations

from typing import Any

from omnigent.stores.memory_store import MAX_DESCRIPTION_LENGTH
from omnigent.tools.base import Tool

MAX_BOT_NAME_LENGTH = 120
MAX_BOT_TITLE_LENGTH = 200
MAX_BOT_SLUG_LENGTH = 48
MAX_BOT_AVATAR_SEED_LENGTH = 128


def _schema(
    name: str,
    description: str,
    properties: dict[str, Any],
    required: list[str],
) -> dict[str, Any]:
    """Build an OpenAI-format function schema with no extra properties."""
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
        },
    }


def _editable_bot_properties(*, allow_null: bool) -> dict[str, Any]:
    nullable_string: dict[str, Any] = {"type": ["string", "null"] if allow_null else "string"}
    return {
        "name": {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_BOT_NAME_LENGTH,
            "description": "Display name for the bot.",
        },
        "title": {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_BOT_TITLE_LENGTH,
            "description": "Short role or specialty title for the bot.",
        },
        "instructions": {
            "type": "string",
            "minLength": 1,
            "description": "System instructions defining the bot's role and behavior.",
        },
        "slug": {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_BOT_SLUG_LENGTH,
            "description": "Unique URL-safe handle for addressing the bot.",
        },
        "avatar_seed": {
            **nullable_string,
            "maxLength": MAX_BOT_AVATAR_SEED_LENGTH,
            "description": "Deterministic seed used to render the bot's avatar.",
        },
        "default_agent_id": {
            **nullable_string,
            "description": "Default agent ID used when starting sessions for this bot.",
        },
        "default_model": {
            **nullable_string,
            "description": "Default model override for this bot.",
        },
        "default_reasoning_effort": {
            **nullable_string,
            "description": "Default reasoning effort setting for this bot.",
        },
        "execution_mode": {
            **nullable_string,
            "description": "Default execution mode for this bot's runs.",
        },
        "linked_project_ids": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Project IDs linked to this bot.",
        },
    }


class SysBotListTool(Tool):
    """List all bots. Runner-dispatched to ``GET /v1/bots``."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_bot_list"``."""
        return "sys_bot_list"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "List all Omnigent bots along with their IDs, slugs, statuses, "
            "role titles, runtimes, defaults, and linked projects."
        )

    def get_schema(self) -> dict[str, Any]:
        """:returns: The OpenAI-format tool schema."""
        return _schema(self.name(), self.description(), {}, [])


class SysBotCreateTool(Tool):
    """Create a specialist bot. Runner-dispatched to ``POST /v1/bots``."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_bot_create"``."""
        return "sys_bot_create"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Create a new specialist Omnigent bot with a name, role title, "
            "instructions, and optional handle, avatar seed, runtime defaults, "
            "execution mode, and linked projects."
        )

    def get_schema(self) -> dict[str, Any]:
        """:returns: The OpenAI-format tool schema."""
        return _schema(
            self.name(),
            self.description(),
            _editable_bot_properties(allow_null=False),
            ["name", "title", "instructions"],
        )


class SysBotUpdateTool(Tool):
    """Update an existing bot. Runner-dispatched to ``PATCH /v1/bots/{id}``."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_bot_update"``."""
        return "sys_bot_update"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Update an existing Omnigent bot identified by bot_id or slug. "
            "Pass only the editable fields you want to change."
        )

    def get_schema(self) -> dict[str, Any]:
        """:returns: The OpenAI-format tool schema."""
        properties: dict[str, Any] = {
            "bot_id": {
                "type": "string",
                "minLength": 1,
                "description": "ID or slug of the bot to update.",
            },
            **_editable_bot_properties(allow_null=True),
        }
        return _schema(self.name(), self.description(), properties, ["bot_id"])


class SysBotMessageTool(Tool):
    """Delegate a task to another bot via ``POST /v1/bots/{id}/message``."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_bot_message"``."""
        return "sys_bot_message"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Send a structured task delegation message to another Omnigent bot "
            "by bot ID or slug, with optional constraints, expected output, "
            "project ID, topic-thread option, and context mode."
        )

    def get_schema(self) -> dict[str, Any]:
        """:returns: The OpenAI-format tool schema."""
        return _schema(
            self.name(),
            self.description(),
            {
                "target_bot": {
                    "type": "string",
                    "minLength": 1,
                    "description": "ID or slug of the target bot to message.",
                },
                "task": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Clear task prompt to delegate to the target bot.",
                },
                "constraints": {
                    "type": "string",
                    "description": "Optional constraints, guardrails, or scope limits.",
                },
                "expected_output": {
                    "type": "string",
                    "description": "Optional description of the expected deliverable or format.",
                },
                "project_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Optional project ID associated with this delegation.",
                },
                "create_topic_thread": {
                    "type": "boolean",
                    "description": (
                        "When true, start a dedicated topic thread for this delegation "
                        "instead of reusing the target bot's main thread."
                    ),
                },
                "context_mode": {
                    "type": "string",
                    "description": (
                        "Optional context mode controlling what caller or project context "
                        "is forwarded with the message."
                    ),
                },
            },
            ["target_bot", "task"],
        )


class SysBotProjectContextTool(Tool):
    """Read a bot's project context digest.

    Runner-dispatched to ``GET /v1/bots/{id}/projects/{project_id}/context``.
    """

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_bot_project_context"``."""
        return "sys_bot_project_context"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Read the sanitized project context digest available to a bot "
            "for a given linked project."
        )

    def get_schema(self) -> dict[str, Any]:
        """:returns: The OpenAI-format tool schema."""
        return _schema(
            self.name(),
            self.description(),
            {
                "bot_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "ID or slug of the bot.",
                },
                "project_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "ID of the project whose sanitized context digest to read.",
                },
            },
            ["bot_id", "project_id"],
        )


class SysBotMemoryReadTool(Tool):
    """List or read bot-scoped memory. Runner-dispatched to ``GET /v1/bots/{id}/memory``."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_bot_memory_read"``."""
        return "sys_bot_memory_read"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "List scoped memory entries for a bot, or read one specific entry "
            "when path is provided."
        )

    def get_schema(self) -> dict[str, Any]:
        """:returns: The OpenAI-format tool schema."""
        return _schema(
            self.name(),
            self.description(),
            {
                "bot_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "ID or slug of the bot.",
                },
                "path": {
                    "type": "string",
                    "minLength": 1,
                    "description": (
                        "Optional memory entry path to read; omit to list all scoped entries."
                    ),
                },
            },
            ["bot_id"],
        )


class SysBotMemoryWriteTool(Tool):
    """Write bot-scoped memory. Runner-dispatched to ``PUT /v1/bots/{id}/memory``."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_bot_memory_write"``."""
        return "sys_bot_memory_write"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Save or replace a scoped memory entry for a bot at the given path. "
            "Do not store secrets or credentials."
        )

    def get_schema(self) -> dict[str, Any]:
        """:returns: The OpenAI-format tool schema."""
        return _schema(
            self.name(),
            self.description(),
            {
                "bot_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "ID or slug of the bot.",
                },
                "path": {
                    "type": "string",
                    "minLength": 1,
                    "description": (
                        "Relative memory path within the bot's scope, e.g. 'notes/decisions'."
                    ),
                },
                "content": {
                    "type": "string",
                    "description": "The memory entry content, as markdown.",
                },
                "description": {
                    "type": "string",
                    "maxLength": MAX_DESCRIPTION_LENGTH,
                    "description": "Optional one-line summary of the memory entry.",
                },
            },
            ["bot_id", "path", "content"],
        )


class SysBotMemoryPatchTool(Tool):
    """Surgical add/replace/remove patch on bot core, shared profile, topic, or playbook memory."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_bot_memory_patch"``."""
        return "sys_bot_memory_patch"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Atomically add, replace, or remove a fact in bot core memory, shared user profile, "
            "topic note, or playbook using unique substring matching. Returns updated budget "
            "usage. Do not store secrets or credentials."
        )

    def get_schema(self) -> dict[str, Any]:
        """:returns: The OpenAI-format tool schema."""
        return _schema(
            self.name(),
            self.description(),
            {
                "bot_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "ID or slug of the bot.",
                },
                "target": {
                    "type": "string",
                    "enum": ["core", "user_profile", "topic", "playbook"],
                    "description": "Which memory tier to patch.",
                },
                "action": {
                    "type": "string",
                    "enum": ["add", "replace", "remove"],
                    "description": "Mutation action to apply.",
                },
                "content": {
                    "type": "string",
                    "description": "New or replacement text (required for add and replace).",
                },
                "old_text": {
                    "type": "string",
                    "description": (
                        "Unique substring identifying the entry or span to replace/remove."
                    ),
                },
                "path": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Relative path (required for target='topic' or 'playbook').",
                },
                "description": {
                    "type": "string",
                    "maxLength": MAX_DESCRIPTION_LENGTH,
                    "description": "Optional one-line summary when updating a topic or playbook.",
                },
            },
            ["bot_id", "target", "action"],
        )


class SysBotRecallTool(Tool):
    """Search a bot's past sessions and optionally linked project sessions via FTS5."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_bot_recall"``."""
        return "sys_bot_recall"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Search this bot's past conversation history (and optionally linked project sessions) "
            "for decisions, discussions, and prior context."
        )

    def get_schema(self) -> dict[str, Any]:
        """:returns: The OpenAI-format tool schema."""
        return _schema(
            self.name(),
            self.description(),
            {
                "bot_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "ID or slug of the bot.",
                },
                "query": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 400,
                    "description": "Keywords or phrase to search in past bot transcripts.",
                },
                "include_projects": {
                    "type": "boolean",
                    "description": "Also search sessions in projects linked to this bot.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 20,
                    "description": "Maximum number of matching snippets to return (default 8).",
                },
            },
            ["bot_id", "query"],
        )


BOT_TOOL_NAMES: frozenset[str] = frozenset(
    {
        SysBotListTool.name(),
        SysBotCreateTool.name(),
        SysBotUpdateTool.name(),
        SysBotMessageTool.name(),
        SysBotProjectContextTool.name(),
        SysBotMemoryReadTool.name(),
        SysBotMemoryWriteTool.name(),
        SysBotMemoryPatchTool.name(),
        SysBotRecallTool.name(),
    }
)
