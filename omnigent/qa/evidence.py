"""Capture before/after UI evidence for QA reports."""

from __future__ import annotations

import os
import shlex
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from omnigent.entities.qa import QaViewport
from omnigent.qa.environment import (
    CommandExecutor,
    LocalCommandExecutor,
    isolated_env,
)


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
    """Bytes a capturer produced for one viewport and side.

    ``masked`` attests that a trusted masking step already removed private
    visible content; unmasked evidence is withheld before storage.
    """

    media_type: str
    data: bytes
    label: str | None = None
    masked: bool = False


class EvidenceCapturer(Protocol):
    """Captures UI evidence without production credentials."""

    def capture(self, context: CaptureContext) -> CapturedEvidence:
        """Return evidence bytes for *context*."""


class EvidenceMasker(Protocol):
    """Trusted server-side step that removes private visible content."""

    def mask(self, data: bytes, media_type: str) -> bytes:
        """Return visibly masked bytes for *data*."""


class CommandEvidenceCapturer:
    """Run a trusted server command to capture one piece of evidence.

    The command receives ``<side> <viewport> <width> <height> <output.png>``
    as arguments, runs in the checkout root with a clean environment, and
    writes PNG bytes to ``<output.png>``. The operator must configure the
    command as a trusted masking pipeline (``trusted_masking=True`` or
    ``OMNIGENT_QA_CAPTURE_TRUSTED_MASKING=1``); otherwise evidence is withheld.
    """

    def __init__(
        self,
        command: Sequence[str],
        *,
        timeout_seconds: int = 120,
        trusted_masking: bool = False,
        executor: CommandExecutor | None = None,
    ) -> None:
        if not command:
            raise ValueError("capture command must not be empty")
        self.command = tuple(command)
        self.timeout_seconds = timeout_seconds
        self.trusted_masking = trusted_masking
        self._executor = executor or LocalCommandExecutor()

    def with_executor(self, executor: CommandExecutor) -> CommandEvidenceCapturer:
        """Return a capturer running its command through *executor*."""
        return CommandEvidenceCapturer(
            self.command,
            timeout_seconds=self.timeout_seconds,
            trusted_masking=self.trusted_masking,
            executor=executor,
        )

    @classmethod
    def from_env(cls, raw: str | None) -> CommandEvidenceCapturer | None:
        """Build a capturer from server-owned capture and masking settings."""
        command_text = (raw or "").strip()
        if not command_text:
            return None
        trusted_masking = os.environ.get("OMNIGENT_QA_CAPTURE_TRUSTED_MASKING", "").strip().lower()
        return cls(
            shlex.split(command_text),
            trusted_masking=trusted_masking in {"1", "true", "yes", "on"},
        )

    def capture(self, context: CaptureContext) -> CapturedEvidence:
        with tempfile.TemporaryDirectory(prefix="omnigent-qa-capture-") as temporary:
            scratch = Path(temporary)
            output = scratch / "evidence.png"
            env = isolated_env(scratch / "home", scratch / "tmp", trusted=True)
            result = self._executor.run(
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
            return CapturedEvidence(
                media_type="image/png",
                data=output.read_bytes(),
                masked=self.trusted_masking,
            )
