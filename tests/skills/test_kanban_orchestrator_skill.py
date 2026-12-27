"""Discovery, loading, and contract tests for the built-in ``kanban-orchestrator`` skill."""

from __future__ import annotations

import json
from pathlib import Path

from omnigent.spec.parser import _discover_skills
from omnigent.spec.skill_sources import FRAMEWORK_SKILLS_DIR
from omnigent.tools.base import ToolContext
from omnigent.tools.builtins.load_skill import LoadSkillTool

SKILL_NAME = "kanban-orchestrator"
SKILL_DIR = FRAMEWORK_SKILLS_DIR / SKILL_NAME
SKILL_FILE = SKILL_DIR / "SKILL.md"


def test_kanban_orchestrator_skill_is_discovered_cleanly() -> None:
    """``_discover_skills`` parses ``kanban-orchestrator/SKILL.md`` with no warnings."""
    assert SKILL_FILE.is_file()

    skipped: list[str] = []
    discovered = _discover_skills(FRAMEWORK_SKILLS_DIR, skipped=skipped)
    by_name = {skill.name: skill for skill in discovered}

    assert not any(SKILL_NAME in entry for entry in skipped), skipped
    assert SKILL_NAME in by_name

    skill = by_name[SKILL_NAME]
    assert skill.name == SKILL_NAME
    assert skill.description
    assert skill.user_invocable is True
    assert skill.skill_dir == SKILL_DIR


def test_kanban_orchestrator_skill_loads_via_load_skill_tool(tmp_path: Path) -> None:
    """``LoadSkillTool`` advertises and returns the ``kanban-orchestrator`` instructions."""
    discovered = _discover_skills(FRAMEWORK_SKILLS_DIR, skipped=[])
    [skill] = [item for item in discovered if item.name == SKILL_NAME]

    tool = LoadSkillTool([], agent_root=tmp_path, skills_filter="none", fallback_skills=[skill])
    schema = tool.get_schema()
    assert SKILL_NAME in schema["function"]["description"]

    result = tool.invoke(
        json.dumps({"name": SKILL_NAME}),
        ToolContext(task_id="test-task", agent_id="test-agent"),
    )
    assert "# Kanban Multi-Harness Orchestrator" in result
    assert "sys_session_create" in result


def test_kanban_orchestrator_skill_covers_required_orchestration_rules() -> None:
    """The skill documents standalone spawns, CLI prohibition, and cross-vendor review."""
    text = SKILL_FILE.read_text(encoding="utf-8")

    # Keep the skill concise enough to load comfortably in any harness.
    assert len(SKILL_FILE.read_bytes()) < 12_000

    # Required Omnigent session/agent tools.
    for tool_name in (
        "sys_session_create",
        "sys_session_list",
        "sys_session_get_info",
        "sys_session_get_history",
        "sys_session_message",
        "sys_agent_list",
    ):
        assert tool_name in text, f"missing tool reference: {tool_name}"

    # Standalone Kanban card contract and column lifecycle.
    assert "standalone" in text
    assert 'role="coder"' in text or '"coder"' in text
    assert 'role="reviewer"' in text or '"reviewer"' in text
    for column in ("Working", "Needs attention", "Unread", "Done"):
        assert column in text, f"missing Kanban column: {column}"

    # Prohibition on raw CLI shell-outs and guidance on cross-vendor review.
    assert "Never" in text and "codex" in text and "claude" in text
    assert "different-vendor" in text
