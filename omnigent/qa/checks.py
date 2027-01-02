"""Project-defined check execution in an isolated checkout."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Protocol

from omnigent.qa.environment import CommandResult, run_isolated_command


class CommandRunner(Protocol):
    """Runs one isolated check command."""

    def run(
        self,
        command: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        timeout_seconds: int,
    ) -> CommandResult:
        """Run *command* and return its bounded result."""


class SubprocessCommandRunner:
    """Default command runner backed by :func:`run_isolated_command`."""

    def run(
        self,
        command: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        timeout_seconds: int,
    ) -> CommandResult:
        return run_isolated_command(
            command,
            cwd=cwd,
            env=env,
            timeout_seconds=timeout_seconds,
        )
