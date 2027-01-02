"""Capture before/after UI evidence for QA reports."""

from __future__ import annotations

import shlex
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from omnigent.entities.qa import QaViewport
from omnigent.qa.environment import isolated_env, run_isolated_command


@dataclass(frozen=True)
class CaptureContext:
    """One screenshot/evidence capture request."""

    run_id: str
    repository: str
    base_sha: str
    head_sha: str
    side: str
    viewport: QaViewport
    checkout_root: Path


@dataclass(frozen=True)
class CapturedEvidence:
    """Raw bytes a capturer produced for one viewport and side."""

    media_type: str
    data: bytes
    label: str | None = None


class EvidenceCapturer(Protocol):
    """Captures UI evidence without production credentials."""

    def capture(self, context: CaptureContext) -> CapturedEvidence:
        """Return evidence bytes for *context*."""


class CommandEvidenceCapturer:
    """Run a trusted server command to capture one piece of evidence.

    The command receives ``<side> <viewport> <width> <height> <output.png>``
    as arguments, runs in the checkout root with a clean environment, and
    writes PNG bytes to ``<output.png>``.
    """

    def __init__(self, command: Sequence[str], *, timeout_seconds: int = 120) -> None:
        if not command:
            raise ValueError("capture command must not be empty")
        self.command = tuple(command)
        self.timeout_seconds = timeout_seconds

    @classmethod
    def from_env(cls, raw: str | None) -> CommandEvidenceCapturer | None:
        """Build a capturer from a server-owned command string, if set."""
        command_text = (raw or "").strip()
        if not command_text:
            return None
        return cls(shlex.split(command_text))

    def capture(self, context: CaptureContext) -> CapturedEvidence:
        with tempfile.TemporaryDirectory(prefix="omnigent-qa-capture-") as temporary:
            scratch = Path(temporary)
            output = scratch / "evidence.png"
            env = isolated_env(scratch / "home", scratch / "tmp", trusted=True)
            result = run_isolated_command(
                [
                    *self.command,
                    context.side,
                    context.viewport.name,
                    str(context.viewport.width),
                    str(context.viewport.height),
                    str(output),
                ],
                cwd=context.checkout_root,
                env=env,
                timeout_seconds=self.timeout_seconds,
            )
            if result.spawn_error:
                raise RuntimeError(f"capture command could not start: {result.spawn_error}")
            if result.timed_out:
                raise RuntimeError(f"capture command timed out after {self.timeout_seconds}s")
            if result.exit_code != 0:
                raise RuntimeError(f"capture command exited with {result.exit_code}")
            if not output.exists():
                raise RuntimeError("capture command wrote no output file")
            return CapturedEvidence(media_type="image/png", data=output.read_bytes())
