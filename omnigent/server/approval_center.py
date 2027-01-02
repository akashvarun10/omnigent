"""Approval Center: normalized pending actions and atomic decisions.

One queue carries every human-approval request regardless of harness or host.
The pending index remains the source of pending state; this module layers a
stable, redacted action view over each pending elicitation and binds decisions
to the exact payload digest in the durable decision ledger.

Producers can stamp ``params.proposed_action`` with a structured target
(``kind`` one of ``command``, ``payment``/``purchase``, ``deletion``,
``deployment``, ``message``, or any future kind) plus its fields and optional
``expires_at``; existing tool, command, file-edit, question, and plan prompts
are inferred from their existing elicitation params. The same queue and
``POST /v1/approvals/{session_id}/{elicitation_id}/decision`` contract then
serves every surface, including future purchase, messaging, deletion and
production-action producers.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from collections.abc import Mapping
from typing import Any

from omnigent.debug_logging import debug_event
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.process_logging import redact_log_text
from omnigent.runtime import pending_elicitations
from omnigent.runtime.pending_elicitations import canonical_payload_digest
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_OWNER,
    RESERVED_USER_LOCAL,
)
from omnigent.stores.approval_decision_store import (
    DECISION_APPROVE,
    DECISION_CANCEL,
    DECISION_DENY,
    DECISION_REQUEST_CHANGES,
    ApprovalDecisionRecord,
    ApprovalDecisionStore,
    NewApprovalDecision,
)
from omnigent.stores.conversation_store import runner_seen_is_fresh
from omnigent.stores.permission_store import PermissionStore

_logger = logging.getLogger(__name__)

# Default lifetime for a pending approval when the producer did not stamp one.
DEFAULT_ACTION_TTL_S = 30 * 60
MAX_COMMENT_CHARS = 2000
_MAX_TARGET_JSON_CHARS = 12_000
_MAX_LIST_ITEMS = 50
_MAX_STRING_CHARS = 4_000
_SECRET_KEY_RE = re.compile(
    r"(?i)(?:^|[_-])(?:token|secret|password|passwd|authorization|cookie|credential|api[_-]?key)(?:$|[_-])"
)
_DESTRUCTIVE_COMMAND_RE = re.compile(
    r"(?i)(\brm\s+-[^\n]*r[^\n]*f|\bsudo\b|\bmkfs\b|\bdd\s+if=|\bchmod\s+-R\b|"
    r"\bgit\s+push\b[^\n]*(?:--force|\s-f\b)|\bdrop\s+(?:table|database)\b|"
    r"\bcurl\b[^\n]*\|\s*(?:sh|bash)\b|\bdelete\s+from\b|\btruncate\s+table\b)"
)
_COMMAND_FIELD_RE = re.compile(r'"command"\s*:\s*"((?:[^"\\]|\\[\s\S])*)("?)')


def _decode_json_string(raw: str) -> str:
    try:
        return json.loads(f'"{raw}"')
    except (ValueError, json.JSONDecodeError):
        return raw


def _parse_preview(preview: Any) -> tuple[str | None, dict[str, Any] | None, str]:
    """Parse a content_preview into ``(tool_name, object, raw_body)``."""
    if not isinstance(preview, str):
        return None, None, ""
    trimmed = preview.strip()
    if not trimmed:
        return None, None, ""
    tool_name: str | None = None
    body = trimmed
    call = re.match(r"^([A-Za-z_][\w.-]*)\(([\s\S]*)$", trimmed)
    if call:
        tool_name = call.group(1)
        body = call.group(2)
        if body.endswith(")"):
            body = body[:-1]
    if body.startswith(("{", "[")):
        try:
            parsed = json.loads(body)
        except (ValueError, json.JSONDecodeError):
            parsed = None
        if isinstance(parsed, dict):
            return tool_name, parsed, body
    return tool_name, None, body


def _preview_command(preview: Any) -> str | None:
    tool_name, parsed, body = _parse_preview(preview)
    if parsed is not None:
        command = parsed.get("command")
        if isinstance(command, str) and command:
            return command
        if isinstance(command, list) and command:
            parts = [part for part in command if isinstance(part, str)]
            if parts:
                return " ".join(parts)
    if tool_name and tool_name.lower() in {"bash", "shell", "terminal", "sys_os_shell"}:
        field = _COMMAND_FIELD_RE.search(body)
        if field:
            return _decode_json_string(field.group(1))
    return None


def _first_line(text: str, limit: int = 120) -> str:
    line = next((part.strip() for part in text.splitlines() if part.strip()), "")
    if len(line) > limit:
        return f"{line[: limit - 1]}…"
    return line


def _string_list(value: Any, *, limit: int = _MAX_LIST_ITEMS) -> list[str]:
    if isinstance(value, str):
        return [value] if value else []
    if not isinstance(value, list):
        return []
    items: list[str] = []
    for entry in value:
        if isinstance(entry, str):
            items.append(entry)
        elif isinstance(entry, Mapping):
            path = entry.get("path") or entry.get("file") or entry.get("name")
            if isinstance(path, str):
                items.append(path)
        if len(items) >= limit:
            break
    return items


def _edit_paths(params: Mapping[str, Any]) -> list[str]:
    paths: list[str] = []
    file_edit = params.get("file_edit")
    if isinstance(file_edit, Mapping):
        tool_input = file_edit.get("tool_input")
        if isinstance(tool_input, Mapping):
            for key in ("file_path", "path", "target_file"):
                value = tool_input.get(key)
                if isinstance(value, str) and value:
                    paths.append(value)
                    break
            changes = tool_input.get("changes")
            if isinstance(changes, list):
                paths.extend(_string_list(changes))
            edits = tool_input.get("edits")
            if isinstance(edits, list):
                for edit in edits:
                    if isinstance(edit, Mapping):
                        value = edit.get("file_path") or edit.get("path")
                        if isinstance(value, str):
                            paths.append(value)
    if not paths:
        tool_input = params.get("tool_input")
        if isinstance(tool_input, Mapping):
            for key in ("file_path", "path", "target_file"):
                value = tool_input.get(key)
                if isinstance(value, str) and value:
                    paths.append(value)
                    break
    # De-duplicate while preserving order.
    seen: set[str] = set()
    unique: list[str] = []
    for path in paths:
        if path and path not in seen:
            seen.add(path)
            unique.append(path)
    return unique[:_MAX_LIST_ITEMS]


def _structured_action(raw: Mapping[str, Any]) -> dict[str, Any]:
    kind = raw.get("kind") or raw.get("type") or "approval"
    kind = str(kind).strip().lower() or "approval"
    aliases = {"purchase": "purchase", "pay": "payment", "payment": "payment"}
    kind = aliases.get(kind, kind)
    target: dict[str, Any] = {"kind": kind}
    if isinstance(raw.get("summary"), str) and raw["summary"].strip():
        target["summary"] = raw["summary"].strip()

    if kind in {"payment", "purchase"}:
        for key in ("amount", "currency", "recipient", "merchant", "description", "reference"):
            value = raw.get(key)
            if value is not None:
                target[key] = value
        if isinstance(raw.get("recipients"), list):
            target["recipients"] = _string_list(raw.get("recipients"))
        if "summary" not in target:
            amount = target.get("amount", "")
            currency = target.get("currency", "")
            recipient = target.get("recipient") or target.get("merchant") or "recipient"
            summary = f"Pay {currency} {amount} to {recipient}".replace("  ", " ").strip()
            target["summary"] = summary
    elif kind == "message":
        for key in ("recipient", "channel", "subject", "body"):
            value = raw.get(key)
            if value is not None:
                target[key] = value
        if isinstance(raw.get("recipients"), list):
            target["recipients"] = _string_list(raw.get("recipients"))
        if "summary" not in target:
            recipient = (
                target.get("recipient")
                or target.get("channel")
                or (target.get("recipients") or ["recipient"])[0]
            )
            target["summary"] = f"Send message to {recipient}"
    elif kind in {"deletion", "delete"}:
        target["kind"] = "deletion"
        paths = _string_list(raw.get("paths") or raw.get("files") or raw.get("resources"))
        target["paths"] = paths
        for key in ("target", "resource", "description"):
            if raw.get(key) is not None:
                target[key] = raw[key]
        if "summary" not in target:
            target["summary"] = f"Delete {len(paths)} item(s)" if paths else "Delete resource"
    elif kind in {"deployment", "deploy"}:
        target["kind"] = "deployment"
        for key in ("environment", "service", "version", "diff", "changes", "description"):
            if raw.get(key) is not None:
                target[key] = raw[key]
        if "summary" not in target:
            service = target.get("service", "deployment")
            env = target.get("environment", "environment")
            target["summary"] = f"Deploy {service} to {env}"
    elif kind == "command":
        for key in ("command", "cwd", "description"):
            if raw.get(key) is not None:
                target[key] = raw[key]
        command = target.get("command")
        if "summary" not in target and isinstance(command, str):
            target["summary"] = _first_line(command)
    else:
        for key, value in raw.items():
            if key in {"kind", "type", "summary", "expires_at", "requester"}:
                continue
            target[key] = value
    return target


def _target_from_params(params: Mapping[str, Any]) -> dict[str, Any]:
    proposed = params.get("proposed_action")
    if isinstance(proposed, Mapping):
        target = _structured_action(proposed)
    else:
        target = _infer_target_from_elicitation(params)
    return _redact_target(_fit_target(target))[0]


def _infer_target_from_elicitation(params: Mapping[str, Any]) -> dict[str, Any]:
    message = params.get("message")
    message = message if isinstance(message, str) else ""
    codex_command = params.get("command")
    cwd = params.get("cwd") if isinstance(params.get("cwd"), str) else None
    if isinstance(codex_command, list):
        codex_command = " ".join(part for part in codex_command if isinstance(part, str))
    if isinstance(codex_command, str) and codex_command:
        return {
            "kind": "command",
            "command": codex_command,
            "cwd": cwd,
            "summary": _first_line(codex_command),
        }

    preview = params.get("content_preview")
    tool_name, parsed, _body = _parse_preview(preview)
    preview_command = _preview_command(preview)
    if preview_command:
        preview_cwd = cwd
        if parsed is not None and isinstance(parsed.get("cwd"), str):
            preview_cwd = parsed["cwd"]
        return {
            "kind": "command",
            "command": preview_command,
            "cwd": preview_cwd,
            "tool_name": tool_name,
            "summary": _first_line(preview_command),
        }

    edit_tools = {"Edit", "MultiEdit", "Write", "apply_patch", "sys_os_edit", "sys_os_write"}
    if params.get("file_edit") is not None or (tool_name and tool_name in edit_tools):
        paths = _edit_paths(params)
        edit_name = tool_name or "file_edit"
        if isinstance(params.get("file_edit"), Mapping):
            edit_name = str(params["file_edit"].get("tool_name") or edit_name)
        is_delete = edit_name.lower() in {"delete", "remove", "rm"} or any(
            path.lower().endswith(("/", "")) and "delete" in edit_name.lower() for path in paths
        )
        return {
            "kind": "deletion" if is_delete else "file_edit",
            "tool_name": edit_name,
            "paths": paths,
            "summary": (
                f"Delete {len(paths)} file(s)" if is_delete else f"Edit {len(paths) or 1} file(s)"
            ),
        }

    if params.get("ask_user_question") is not None:
        return {"kind": "question", "summary": _first_line(message) or "Question"}
    if params.get("exit_plan_mode") is not None:
        return {"kind": "plan", "summary": _first_line(message) or "Plan review"}

    tool_input = params.get("tool_input")
    if isinstance(tool_input, Mapping):
        command = tool_input.get("command")
        if isinstance(command, str) and command:
            target_cwd = tool_input.get("cwd") if isinstance(tool_input.get("cwd"), str) else cwd
            return {
                "kind": "command",
                "command": command,
                "cwd": target_cwd,
                "tool_name": params.get("tool_name") or tool_name,
                "summary": _first_line(command),
            }
        paths = _edit_paths(params)
        if paths:
            return {
                "kind": "file_edit",
                "tool_name": params.get("tool_name") or tool_name,
                "paths": paths,
                "summary": f"Edit {len(paths)} file(s)",
            }

    if isinstance(parsed, Mapping):
        # Generic tool call preview: keep structured fields, still redacted.
        return {
            "kind": "tool_call",
            "tool_name": tool_name,
            "arguments": parsed,
            "summary": _first_line(message) or tool_name or "Tool call",
        }

    return {
        "kind": "approval",
        "tool_name": tool_name or params.get("tool_name"),
        "summary": _first_line(message) or "Approval required",
    }


def _redact_string(value: str) -> tuple[str, bool]:
    redacted = redact_log_text(value)
    return redacted, redacted != value


def _redact_value(value: Any) -> tuple[Any, bool]:
    if isinstance(value, str):
        return _redact_string(value)
    if isinstance(value, list):
        changed = False
        items: list[Any] = []
        for entry in value[:_MAX_LIST_ITEMS]:
            redacted, entry_changed = _redact_value(entry)
            items.append(redacted)
            changed = changed or entry_changed
        return items, changed
    if isinstance(value, Mapping):
        changed = False
        result: dict[str, Any] = {}
        for key, entry in value.items():
            key_text = str(key)
            if _SECRET_KEY_RE.search(key_text):
                result[key_text] = "[REDACTED]"
                changed = True
                continue
            redacted, entry_changed = _redact_value(entry)
            result[key_text] = redacted
            changed = changed or entry_changed
        return result, changed
    return value, False


def _truncate_value(value: Any) -> Any:
    if isinstance(value, str):
        if len(value) > _MAX_STRING_CHARS:
            return f"{value[: _MAX_STRING_CHARS - 1]}…"
        return value
    if isinstance(value, list):
        return [_truncate_value(entry) for entry in value[:_MAX_LIST_ITEMS]]
    if isinstance(value, Mapping):
        return {str(key): _truncate_value(entry) for key, entry in value.items()}
    return value


def _fit_target(target: dict[str, Any]) -> dict[str, Any]:
    raw = _truncate_value(target)
    fitted: dict[str, Any] = (
        raw if isinstance(raw, dict) else {"kind": "approval", "summary": str(raw)}
    )
    while len(json.dumps(fitted, ensure_ascii=False, default=str)) > _MAX_TARGET_JSON_CHARS:
        # Drop the largest optional payload first: diff, then list fields.
        for key in ("diff", "changes", "arguments", "body"):
            if key in fitted and isinstance(fitted[key], str) and len(fitted[key]) > 256:
                fitted[key] = f"{fitted[key][:255]}…"
                break
            if key in fitted and isinstance(fitted[key], (list, dict)):
                fitted[key] = "[truncated]"
                break
        else:
            paths = fitted.get("paths")
            if isinstance(paths, list) and len(paths) > 1:
                fitted["paths"] = paths[: max(1, len(paths) // 2)]
                continue
            if isinstance(fitted.get("summary"), str) and len(fitted["summary"]) > 160:
                fitted["summary"] = f"{fitted['summary'][:159]}…"
                continue
            break
    return fitted


def _redact_target(target: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    raw, changed = _redact_value(target)
    redacted: dict[str, Any] = (
        raw if isinstance(raw, dict) else {"kind": "approval", "summary": str(raw)}
    )
    if changed:
        redacted["redacted"] = True
    return redacted, changed


def _risk_for(target: Mapping[str, Any]) -> str:
    kind = str(target.get("kind") or "approval")
    if kind in {"payment", "purchase", "deletion"}:
        return "critical"
    if kind == "deployment":
        environment = str(target.get("environment") or "").lower()
        return "critical" if environment in {"prod", "production"} else "high"
    if kind == "command":
        command = str(target.get("command") or "")
        if _DESTRUCTIVE_COMMAND_RE.search(command):
            return "high"
        return "medium"
    if kind == "message":
        return "medium"
    if kind == "file_edit":
        return "medium"
    if kind in {"question", "plan"}:
        return "low"
    return "medium"


def _required_approver_for(risk: str) -> str:
    return "owner" if risk == "critical" else "editor"


def required_level_for(action: Mapping[str, Any]) -> int:
    return LEVEL_OWNER if action.get("required_approver") == "owner" else LEVEL_EDIT


def _connection_status(connectivity: Any, now: int) -> str:
    if connectivity is None:
        return "unknown"
    runner_id = getattr(connectivity, "runner_id", None)
    host_id = getattr(connectivity, "host_id", None)
    runner_last_seen = getattr(connectivity, "runner_last_seen", None)
    if runner_id is None and host_id is None:
        return "connected"
    if runner_id is not None:
        return "connected" if runner_seen_is_fresh(runner_last_seen, now) else "disconnected"
    return "unknown"


def _expires_at_for(
    owner_session_id: str,
    elicitation_id: str,
    params: Mapping[str, Any],
    now: int,
) -> int:
    proposed = params.get("proposed_action")
    for source in (params, proposed if isinstance(proposed, Mapping) else {}):
        raw = source.get("expires_at")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return int(raw)
    parked = pending_elicitations.parked_at_for(owner_session_id, elicitation_id)
    base = int(parked) if parked is not None else now
    return base + DEFAULT_ACTION_TTL_S


def canonical_owner_session(conversation_id: str, event: Mapping[str, Any]) -> str:
    """Return the session whose resolve endpoint owns this pending event."""
    params = event.get("params")
    params = params if isinstance(params, Mapping) else {}
    target = params.get("target_session_id")
    return target if isinstance(target, str) and target else conversation_id


def normalize_pending_event(
    conversation_id: str,
    event: Mapping[str, Any],
    *,
    conversation: Any = None,
    connectivity: Any = None,
    owner_user_id: str | None = None,
    bot_name: str | None = None,
    now: int | None = None,
) -> dict[str, Any] | None:
    """Normalize one stored ``response.elicitation_request`` into an action."""
    elicitation_id = event.get("elicitation_id")
    if not isinstance(elicitation_id, str) or not elicitation_id:
        return None
    params = event.get("params")
    params = params if isinstance(params, Mapping) else {}
    owner_session_id = canonical_owner_session(conversation_id, event)
    reference = now if now is not None else int(time.time())
    parked = pending_elicitations.parked_at_for(owner_session_id, elicitation_id)
    created_at = int(parked) if parked is not None else reference
    expires_at = _expires_at_for(owner_session_id, elicitation_id, params, reference)
    target = _target_from_params(params)
    risk = _risk_for(target)
    required_approver = _required_approver_for(risk)
    connection = _connection_status(connectivity, reference)
    status = "expired" if reference >= expires_at else "pending"

    root_session_id = getattr(conversation, "root_conversation_id", None) or owner_session_id
    parent_session_id = getattr(conversation, "parent_conversation_id", None)
    labels = getattr(conversation, "labels", None) or {}
    agent_id = getattr(conversation, "agent_id", None)
    host_id = getattr(conversation, "host_id", None)
    runner_id = getattr(conversation, "runner_id", None)
    workspace = getattr(conversation, "workspace", None)
    title = getattr(conversation, "title", None)
    turn_id = params.get("turn_id") or params.get("response_id")
    item_id = params.get("item_id")
    session_link = f"/c/{owner_session_id}"
    turn_link = (
        f"{session_link}#{item_id}" if isinstance(item_id, str) and item_id else session_link
    )
    message = params.get("message")
    message = message if isinstance(message, str) else ""
    redacted_message, _ = _redact_string(message)
    return {
        "id": elicitation_id,
        "elicitation_id": elicitation_id,
        "session_id": owner_session_id,
        "status": status,
        "connection": connection,
        "message": redacted_message,
        "phase": params.get("phase") if isinstance(params.get("phase"), str) else "",
        "policy_name": (
            params.get("policy_name") if isinstance(params.get("policy_name"), str) else ""
        ),
        "requester": {
            "user_id": owner_user_id,
            "session_id": owner_session_id,
            "root_session_id": root_session_id,
            "parent_session_id": parent_session_id,
            "turn_id": turn_id if isinstance(turn_id, str) else None,
            "item_id": item_id if isinstance(item_id, str) else None,
            "link": turn_link,
        },
        "bot": {
            "agent_id": agent_id if isinstance(agent_id, str) else None,
            "name": bot_name,
            "harness": labels.get("omnigent.wrapper") if isinstance(labels, Mapping) else None,
        },
        "thread": {
            "session_id": owner_session_id,
            "root_session_id": root_session_id,
            "parent_session_id": parent_session_id,
            "title": title if isinstance(title, str) else None,
            "link": session_link,
        },
        "host": {
            "host_id": host_id if isinstance(host_id, str) else None,
            "runner_id": runner_id if isinstance(runner_id, str) else None,
            "workspace": workspace if isinstance(workspace, str) else None,
            "online": (None if connection == "unknown" else connection == "connected"),
        },
        "target": target,
        "payload_digest": canonical_payload_digest(owner_session_id, elicitation_id, event),
        "risk": risk,
        "expires_at": expires_at,
        "created_at": created_at,
        "required_approver": required_approver,
        "source": "elicitation",
    }


def _canonical_pending_entries() -> list[tuple[str, dict[str, Any]]]:
    """Deduplicate mirrored child prompts, preferring the owning session's entry."""
    selected: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}
    for conversation_id, event in pending_elicitations.all_pending():
        elicitation_id = event.get("elicitation_id")
        if not isinstance(elicitation_id, str) or not elicitation_id:
            continue
        owner = canonical_owner_session(conversation_id, event)
        key = (owner, elicitation_id)
        existing = selected.get(key)
        if existing is None or conversation_id == owner:
            selected[key] = (conversation_id, event)
    return list(selected.values())


def _load_action(
    conversation_id: str,
    event: Mapping[str, Any],
    *,
    conversation_store: Any,
    agent_store: Any,
    now: int,
    owner_cache: dict[str, str | None] | None = None,
    agent_cache: dict[str, str | None] | None = None,
) -> dict[str, Any] | None:
    owner_session_id = canonical_owner_session(conversation_id, event)
    conversation = conversation_store.get_conversation(owner_session_id)
    connectivity = None
    if conversation is not None:
        try:
            connectivity = conversation_store.get_session_connectivity([owner_session_id]).get(
                owner_session_id
            )
        except (AttributeError, NotImplementedError):
            connectivity = None
    root_session_id = getattr(conversation, "root_conversation_id", None) or owner_session_id
    owner_user_id: str | None = None
    if owner_cache is not None and root_session_id in owner_cache:
        owner_user_id = owner_cache[root_session_id]
    else:
        try:
            owner_user_id = conversation_store.get_session_owner(root_session_id, owner_only=True)
        except (AttributeError, NotImplementedError):
            owner_user_id = None
        if owner_cache is not None:
            owner_cache[root_session_id] = owner_user_id
    bot_name: str | None = None
    agent_id = getattr(conversation, "agent_id", None)
    if isinstance(agent_id, str) and agent_id:
        if agent_cache is not None and agent_id in agent_cache:
            bot_name = agent_cache[agent_id]
        else:
            if agent_store is not None:
                try:
                    agent = agent_store.get(agent_id)
                    bot_name = getattr(agent, "name", None)
                except Exception:  # noqa: BLE001 - display metadata is best effort
                    bot_name = None
            if agent_cache is not None:
                agent_cache[agent_id] = bot_name
    return normalize_pending_event(
        conversation_id,
        event,
        conversation=conversation,
        connectivity=connectivity,
        owner_user_id=owner_user_id,
        bot_name=bot_name,
        now=now,
    )


def find_pending_event(session_id: str, elicitation_id: str) -> dict[str, Any] | None:
    """Return the canonical pending event for a session/elicitation id."""
    found = pending_elicitations.lookup(elicitation_id, conversation_id=session_id)
    if found is None:
        return None
    params = found[1].get("params")
    params = params if isinstance(params, Mapping) else {}
    target = params.get("target_session_id")
    if target not in (None, session_id):
        return None
    return found[1]


def collect_pending_actions(
    *,
    conversation_store: Any,
    permission_store: PermissionStore | None,
    agent_store: Any = None,
    user_id: str | None,
    now: int | None = None,
) -> dict[str, Any]:
    """Build the authorized pending queue for *user_id*."""
    reference = now if now is not None else int(time.time())
    entries = _canonical_pending_entries()
    owner_cache: dict[str, str | None] = {}
    agent_cache: dict[str, str | None] = {}
    actions: list[dict[str, Any]] = []
    for conversation_id, event in entries:
        action = _load_action(
            conversation_id,
            event,
            conversation_store=conversation_store,
            agent_store=agent_store,
            now=reference,
            owner_cache=owner_cache,
            agent_cache=agent_cache,
        )
        if action is None:
            continue
        if permission_store is not None:
            from omnigent.server.permissions import check_session_access

            if user_id is None or not check_session_access(
                user_id,
                action["session_id"],
                required_level_for(action),
                permission_store,
                conversation_store,
            ):
                continue
        actions.append(action)
    actions.sort(key=lambda item: (item["status"] != "pending", item["expires_at"], item["id"]))
    pending_count = sum(1 for action in actions if action["status"] == "pending")
    expired_count = sum(1 for action in actions if action["status"] == "expired")
    revision_source = json.dumps(
        [
            {
                "session_id": action["session_id"],
                "id": action["id"],
                "digest": action["payload_digest"],
                "status": action["status"],
                "connection": action["connection"],
            }
            for action in actions
        ],
        sort_keys=True,
        separators=(",", ":"),
    )
    revision = hashlib.sha256(revision_source.encode("utf-8")).hexdigest()[:16]
    return {
        "data": actions,
        "pending_count": pending_count,
        "expired_count": expired_count,
        "revision": revision,
        "server_time": reference,
    }


def get_pending_action(
    *,
    session_id: str,
    elicitation_id: str,
    conversation_store: Any,
    agent_store: Any = None,
    now: int | None = None,
) -> dict[str, Any] | None:
    """Build one normalized pending action, or ``None`` when not pending."""
    event = find_pending_event(session_id, elicitation_id)
    if event is None:
        return None
    return _load_action(
        session_id,
        event,
        conversation_store=conversation_store,
        agent_store=agent_store,
        now=now if now is not None else int(time.time()),
    )


def decision_resolve_data(
    elicitation_id: str,
    decision: str,
    comment: str | None,
    content: Mapping[str, Any] | None = None,
    meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the shared resolver payload for a human decision."""
    trimmed = comment.strip() if isinstance(comment, str) else ""
    result_content: dict[str, Any] = dict(content) if isinstance(content, Mapping) else {}
    if decision == DECISION_APPROVE:
        payload: dict[str, Any] = {"elicitation_id": elicitation_id, "action": "accept"}
    elif decision == DECISION_CANCEL:
        payload = {"elicitation_id": elicitation_id, "action": "cancel"}
    elif decision == DECISION_REQUEST_CHANGES:
        payload = {"elicitation_id": elicitation_id, "action": "decline"}
        result_content["request_changes"] = True
        feedback = trimmed or result_content.get("feedback")
        if isinstance(feedback, str) and feedback.strip():
            result_content["feedback"] = feedback.strip()
        elif trimmed:
            result_content["feedback"] = trimmed
    elif decision == DECISION_DENY:
        payload = {"elicitation_id": elicitation_id, "action": "decline"}
        if trimmed and not isinstance(result_content.get("feedback"), str):
            result_content["feedback"] = trimmed
    else:
        raise OmnigentError("Unknown approval decision.", code=ErrorCode.INVALID_INPUT)
    if result_content:
        payload["content"] = result_content
    if meta:
        payload["_meta"] = dict(meta)
    return payload


def _decision_from_legacy_data(data: Mapping[str, Any]) -> str:
    action = data.get("action")
    content = data.get("content")
    if action == "accept":
        return DECISION_APPROVE
    if action == "cancel":
        return DECISION_CANCEL
    if action == "decline":
        if isinstance(content, Mapping) and content.get("request_changes") is True:
            return DECISION_REQUEST_CHANGES
        return DECISION_DENY
    raise OmnigentError("Invalid approval payload.", code=ErrorCode.INVALID_INPUT)


def _log_decision(record: ApprovalDecisionRecord, *, action_kind: str) -> None:
    try:
        _logger.info(
            "Approval decision recorded",
            extra=debug_event(
                "approval_decision",
                session_id=record.session_id,
                elicitation_id=record.elicitation_id,
                actor=record.actor,
                decision=record.decision,
                execution_status=record.execution_status,
                risk=record.risk,
                required_approver=record.required_approver,
                action_kind=action_kind,
                payload_digest=record.payload_digest,
            ),
        )
    except Exception:
        _logger.debug("Could not emit approval decision debug event", exc_info=True)


def _classify_execution(
    action: Mapping[str, Any],
    outcome: Mapping[str, Any],
    resolution: str | None,
) -> tuple[str, dict[str, Any]]:
    if resolution == "stale" or outcome.get("stale"):
        return "failed", {"reason": "stale"}
    if outcome.get("native_delivery"):
        return "succeeded", {"delivered_to": "native_delivery"}
    if outcome.get("pre_resolved"):
        return "succeeded", {"delivered_to": "pre_resolved"}
    if outcome.get("harness_delivered"):
        return "succeeded", {"delivered_to": "harness"}
    if outcome.get("runner_forwarded"):
        return "succeeded", {"delivered_to": "runner"}
    host_value = action.get("host")
    host = host_value if isinstance(host_value, Mapping) else {}
    runner_id = host.get("runner_id")
    connection = action.get("connection")
    if isinstance(runner_id, str) and runner_id:
        if connection == "disconnected":
            return "disconnected", {
                "reason": "runner_disconnected",
                "runner_id": runner_id,
                "connection": "disconnected",
            }
        return "failed", {"reason": "runner_not_delivered", "runner_id": runner_id}
    return "succeeded", {"delivered_to": "in_process"}


async def resolve_approval(
    *,
    session_id: str,
    elicitation_id: str,
    data: Mapping[str, Any],
    decision: str | None,
    expected_digest: str | None,
    comment: str | None,
    content: Mapping[str, Any] | None = None,
    meta: Mapping[str, Any] | None = None,
    actor: str | None,
    user_id: str | None,
    conversation_store: Any,
    permission_store: PermissionStore | None,
    approval_store: ApprovalDecisionStore | None,
    runner_router: Any,
    agent_store: Any = None,
    require_pending: bool = False,
    human_caller: bool = True,
) -> tuple[ApprovalDecisionRecord | None, bool]:
    """Validate, claim and execute one approval decision atomically.

    ``require_pending`` is true for the Approval Center decision endpoint,
    which refuses a missing/already-decided action. Legacy resolve paths pass
    false so an already-drained id stays an idempotent no-op.
    """
    now = int(time.time())
    event = find_pending_event(session_id, elicitation_id)
    if event is None:
        if not require_pending:
            return None, False
        existing = (
            approval_store.get_latest(session_id, elicitation_id)
            if approval_store is not None
            else None
        )
        if existing is not None:
            raise OmnigentError(
                "This approval was already decided or is no longer pending.",
                code=ErrorCode.CONFLICT,
                details={"reason": "already_decided", "decision": existing.to_json()},
            )
        raise OmnigentError("Approval request not found.", code=ErrorCode.NOT_FOUND)

    action = await asyncio.to_thread(
        _load_action,
        session_id,
        event,
        conversation_store=conversation_store,
        agent_store=agent_store,
        now=now,
    )
    if action is None:
        if not require_pending:
            return None, False
        raise OmnigentError("Approval request not found.", code=ErrorCode.NOT_FOUND)

    if permission_store is not None:
        from omnigent.server.routes._auth_helpers import require_access_and_level_sync

        await asyncio.to_thread(
            require_access_and_level_sync,
            user_id,
            action["session_id"],
            required_level_for(action),
            permission_store,
            conversation_store,
        )

    if action["status"] == "expired":
        raise OmnigentError(
            "This approval request expired before a decision was made.",
            code=ErrorCode.CONFLICT,
            details={"reason": "expired", "expires_at": action["expires_at"]},
        )

    sensitive = action["risk"] == "critical" or action["required_approver"] == "owner"
    if sensitive and not human_caller:
        raise OmnigentError(
            "Only a human can decide payment, deletion, or production actions.",
            code=ErrorCode.FORBIDDEN,
        )
    if decision is None and sensitive and expected_digest is None:
        raise OmnigentError(
            "This action requires a fresh digest-bound decision through the Approval Center.",
            code=ErrorCode.CONFLICT,
            details={
                "reason": "digest_required",
                "current_digest": action["payload_digest"],
            },
        )

    if expected_digest is not None and expected_digest != action["payload_digest"]:
        raise OmnigentError(
            "This approval request changed. Review the updated details before deciding.",
            code=ErrorCode.CONFLICT,
            details={
                "reason": "payload_changed",
                "current_digest": action["payload_digest"],
                "expected_digest": expected_digest,
            },
        )

    resolved_decision = decision if decision is not None else _decision_from_legacy_data(data)
    resolve_data = (
        dict(data)
        if decision is None
        else decision_resolve_data(elicitation_id, resolved_decision, comment, content, meta)
    )
    trimmed_comment = comment.strip() if isinstance(comment, str) and comment.strip() else None
    if len(trimmed_comment or "") > MAX_COMMENT_CHARS:
        raise OmnigentError(
            f"comment must be at most {MAX_COMMENT_CHARS} characters",
            code=ErrorCode.INVALID_INPUT,
        )
    resolved_actor = actor or user_id or RESERVED_USER_LOCAL
    record: ApprovalDecisionRecord | None = None
    if approval_store is not None:
        candidate = NewApprovalDecision(
            session_id=action["session_id"],
            elicitation_id=elicitation_id,
            payload_digest=action["payload_digest"],
            decision=resolved_decision,
            actor=resolved_actor,
            comment=trimmed_comment,
            required_approver=action["required_approver"],
            risk=action["risk"],
            target=action["target"],
            created_at=now,
        )
        record, created = await asyncio.to_thread(approval_store.claim, candidate)
        if not created:
            raise OmnigentError(
                "This approval was already decided. A changed request needs a new decision.",
                code=ErrorCode.CONFLICT,
                details={"reason": "already_decided", "decision": record.to_json()},
            )

    from omnigent.server.routes._sessions.orchestration import _resolve_elicitation

    outcome: dict[str, Any] = {}
    try:
        resolution = await _resolve_elicitation(
            session_id,
            resolve_data,
            runner_router,
            conversation_store,
            resolved_by=resolved_actor,
            outcome=outcome,
        )
    except Exception as exc:
        if record is not None and approval_store is not None:
            updated = await asyncio.to_thread(
                approval_store.update_execution,
                record.id,
                status="failed",
                result={
                    "error": getattr(exc, "message", str(exc)),
                    "code": getattr(exc, "code", None),
                },
                now=int(time.time()),
            )
            if updated is not None:
                _log_decision(updated, action_kind=str(action["target"].get("kind") or "unknown"))
        raise

    if record is not None and approval_store is not None:
        execution_status, execution_result = _classify_execution(action, outcome, resolution)
        execution_result = {**execution_result, "decision": resolved_decision}
        updated = await asyncio.to_thread(
            approval_store.update_execution,
            record.id,
            status=execution_status,
            result=execution_result,
            now=int(time.time()),
        )
        if updated is not None:
            record = updated
            _log_decision(record, action_kind=str(action["target"].get("kind") or "unknown"))
    if resolution == "stale" and require_pending:
        raise OmnigentError(
            "This approval is no longer current. Refresh the queue before deciding.",
            code=ErrorCode.CONFLICT,
            details={"reason": "stale"},
        )
    return record, True
