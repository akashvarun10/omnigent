"""Clean process environments and bounded command execution for QA work."""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

# Only non-secret process essentials reach untrusted checkouts. Never inherit
# the server environment, which can hold provider, database, or GitHub secrets.
_ENV_ALLOWLIST = (
    "LANG",
    "LC_ALL",
    "TZ",
)
_WINDOWS_ENV_ALLOWLIST = ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT")
_OUTPUT_TAIL_BYTES = 16_384


def isolated_env(
    home: Path, tmp: Path, *, trusted: bool, extra: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Build a minimal environment with no inherited credentials.

    :param home: Private HOME directory for the child.
    :param tmp: Private temporary directory for the child.
    :param trusted: Whether the run is from a trusted source.
    :param extra: Optional non-secret values added for the child only.
    :returns: Environment mapping safe to pass to a subprocess.
    """
    home.mkdir(parents=True, exist_ok=True)
    tmp.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH") or os.defpath,
        "HOME": str(home),
        "TMPDIR": str(tmp),
        "TMP": str(tmp),
        "TEMP": str(tmp),
        "PYTHONUTF8": "1",
        "PYTHONUNBUFFERED": "1",
        "CI": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "OMNIGENT_QA_ISOLATED": "1",
        "OMNIGENT_QA_TRUSTED": "1" if trusted else "0",
    }
    for name in _ENV_ALLOWLIST:
        if value := os.environ.get(name):
            env[name] = value
    if os.name == "nt":
        for name in _WINDOWS_ENV_ALLOWLIST:
            if value := os.environ.get(name):
                env[name] = value
    if extra:
        env.update(extra)
    return env


@dataclass(frozen=True)
class CommandResult:
    """One bounded subprocess result for a check or reviewer."""

    exit_code: int | None
    duration_ms: int
    timed_out: bool
    stdout: str
    stderr: str
    spawn_error: str | None = None


def _read_tail(stream: object) -> str:
    """Read at most the last :data:`_OUTPUT_TAIL_BYTES` from a binary temp file."""
    handle = stream
    try:
        handle.seek(0, os.SEEK_END)  # type: ignore[attr-defined]
        size = handle.tell()  # type: ignore[attr-defined]
        handle.seek(max(0, size - _OUTPUT_TAIL_BYTES))  # type: ignore[attr-defined]
        data = handle.read()  # type: ignore[attr-defined]
    except (AttributeError, OSError, ValueError):
        return ""
    return bytes(data).decode("utf-8", errors="replace")


def run_isolated_command(
    command: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout_seconds: int,
    stdin_bytes: bytes = b"",
) -> CommandResult:
    """Run *command* with a timeout, capturing only bounded output tails.

    Output goes to temporary files rather than memory so a noisy or untrusted
    command cannot grow the server process without bound.
    """
    started = time.monotonic()
    with (
        tempfile.TemporaryFile() as stdin_file,
        tempfile.TemporaryFile() as stdout_file,
        tempfile.TemporaryFile() as stderr_file,
    ):
        stdin_file.write(stdin_bytes)
        stdin_file.seek(0)
        try:
            if os.name == "nt":
                process = subprocess.Popen(
                    list(command),
                    cwd=str(cwd),
                    env=dict(env),
                    stdin=stdin_file,
                    stdout=stdout_file,
                    stderr=stderr_file,
                    creationflags=int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)),
                )
            else:
                process = subprocess.Popen(
                    list(command),
                    cwd=str(cwd),
                    env=dict(env),
                    stdin=stdin_file,
                    stdout=stdout_file,
                    stderr=stderr_file,
                    start_new_session=True,
                )
        except (OSError, ValueError) as exc:
            return CommandResult(
                exit_code=None,
                duration_ms=int((time.monotonic() - started) * 1000),
                timed_out=False,
                stdout="",
                stderr="",
                spawn_error=str(exc),
            )
        timed_out = False
        try:
            process.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            if os.name == "nt":
                process.kill()
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    process.kill()
            process.wait()
        duration_ms = int((time.monotonic() - started) * 1000)
        return CommandResult(
            exit_code=None if timed_out else process.returncode,
            duration_ms=duration_ms,
            timed_out=timed_out,
            stdout=_read_tail(stdout_file),
            stderr=_read_tail(stderr_file),
        )


class CommandExecutor(Protocol):
    """Executes a command for a QA check, reviewer or evidence capturer."""

    def run(
        self,
        command: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        timeout_seconds: int,
        stdin_bytes: bytes = b"",
    ) -> CommandResult:
        """Run *command* and return its bounded result."""


class LocalCommandExecutor:
    """Trusted in-process executor for configured server commands."""

    def run(
        self,
        command: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        timeout_seconds: int,
        stdin_bytes: bytes = b"",
    ) -> CommandResult:
        return run_isolated_command(
            command,
            cwd=cwd,
            env=env,
            timeout_seconds=timeout_seconds,
            stdin_bytes=stdin_bytes,
        )


class WrappedIsolatedExecutor:
    """Runs commands inside an operator-configured isolation wrapper.

    The wrapper prefix, e.g. a container or OS-sandbox launcher, must itself
    enforce the isolation boundary; the QA engine fails closed without one
    for untrusted runs.
    """

    def __init__(self, prefix: Sequence[str]) -> None:
        if not prefix:
            raise ValueError("isolation wrapper prefix must not be empty")
        self.prefix = tuple(prefix)
        self._delegate = LocalCommandExecutor()

    @classmethod
    def from_env(cls, raw: str | None) -> WrappedIsolatedExecutor | None:
        """Build an executor from a server-owned wrapper command, if set."""
        command_text = (raw or "").strip()
        if not command_text:
            return None
        return cls(shlex.split(command_text))

    def run(
        self,
        command: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        timeout_seconds: int,
        stdin_bytes: bytes = b"",
    ) -> CommandResult:
        return self._delegate.run(
            [*self.prefix, *command],
            cwd=cwd,
            env=env,
            timeout_seconds=timeout_seconds,
            stdin_bytes=stdin_bytes,
        )
