"""Independent diff review with validated findings."""

from __future__ import annotations

import json
import shlex
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from omnigent.entities.qa import (
    InvalidQaFindingError,
    QaFindingInput,
    parse_qa_findings,
)
from omnigent.qa.environment import (
    CommandExecutor,
    LocalCommandExecutor,
    isolated_env,
)
from omnigent.qa.redaction import redact_private_text

_DEFAULT_REVIEW_TIMEOUT_SECONDS = 120


@dataclass(frozen=True)
class ReviewRequest:
    """The diff and metadata handed to an independent reviewer."""

    repository: str
    base_sha: str
    head_sha: str
    diff: str
    changed_files: tuple[str, ...]
    trusted: bool


@dataclass(frozen=True)
class ReviewOutcome:
    """Reviewer output and transport status."""

    status: str
    findings: tuple[QaFindingInput, ...] = ()
    duration_ms: int | None = None
    error: str | None = None


class Reviewer(Protocol):
    """Reviews a PR diff independently of the PR's own checks."""

    def review(self, request: ReviewRequest) -> ReviewOutcome:
        """Return findings for *request* or an infrastructure error outcome."""


class SubprocessReviewer:
    """Run a trusted review command that reads request JSON and writes findings JSON.

    The command runs in a private directory with no production credentials;
    the PR diff arrives on stdin as ``{"repository", "base_sha", "head_sha",
    "diff", "changed_files", "trusted"}``. Stdout must be a JSON list of
    findings or ``{"findings": [...]}``.
    """

    def __init__(
        self,
        command: Sequence[str],
        *,
        timeout_seconds: int = _DEFAULT_REVIEW_TIMEOUT_SECONDS,
        executor: CommandExecutor | None = None,
    ) -> None:
        if not command:
            raise ValueError("review command must not be empty")
        self.command = tuple(command)
        self.timeout_seconds = timeout_seconds
        self._executor = executor or LocalCommandExecutor()

    def with_executor(self, executor: CommandExecutor) -> SubprocessReviewer:
        """Return a reviewer running its command through *executor*."""
        return SubprocessReviewer(
            self.command, timeout_seconds=self.timeout_seconds, executor=executor
        )

    @classmethod
    def from_env(cls, raw: str | None) -> SubprocessReviewer | None:
        """Build a reviewer from a server-owned command string, if set."""
        command_text = (raw or "").strip()
        if not command_text:
            return None
        return cls(shlex.split(command_text))

    def review(self, request: ReviewRequest) -> ReviewOutcome:
        with tempfile.TemporaryDirectory(prefix="omnigent-qa-review-") as temporary:
            root = Path(temporary)
            env = isolated_env(root / "home", root / "tmp", trusted=True)
            payload = json.dumps(
                {
                    "repository": request.repository,
                    "base_sha": request.base_sha,
                    "head_sha": request.head_sha,
                    "diff": request.diff,
                    "changed_files": list(request.changed_files),
                    "trusted": request.trusted,
                },
                separators=(",", ":"),
            ).encode("utf-8")
            result = self._executor.run(
                self.command,
                cwd=root,
                env=env,
                timeout_seconds=self.timeout_seconds,
                stdin_bytes=payload,
            )
        if result.spawn_error:
            return ReviewOutcome(
                status="infrastructure_error",
                duration_ms=result.duration_ms,
                error=redact_private_text(f"review command could not start: {result.spawn_error}"),
            )
        if result.timed_out:
            return ReviewOutcome(
                status="infrastructure_error",
                duration_ms=result.duration_ms,
                error=f"review command timed out after {self.timeout_seconds}s",
            )
        if result.exit_code != 0:
            detail = redact_private_text((result.stderr or result.stdout).strip())
            return ReviewOutcome(
                status="infrastructure_error",
                duration_ms=result.duration_ms,
                error=f"review command exited with {result.exit_code}: {detail[:1000]}",
            )
        try:
            raw = json.loads(result.stdout or "[]")
            findings = parse_qa_findings(raw)
        except (json.JSONDecodeError, InvalidQaFindingError) as exc:
            return ReviewOutcome(
                status="infrastructure_error",
                duration_ms=result.duration_ms,
                error=redact_private_text(f"invalid review output: {exc}"),
            )
        return ReviewOutcome(
            status="completed",
            findings=tuple(findings),
            duration_ms=result.duration_ms,
        )
