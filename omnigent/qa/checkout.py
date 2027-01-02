"""Prepare isolated base and head checkouts for a QA run."""

from __future__ import annotations

import logging
import shutil
import subprocess
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from omnigent.qa.environment import isolated_env

_logger = logging.getLogger(__name__)

_MAX_DIFF_CHARS = 200_000
_GIT_TIMEOUT_SECONDS = 120


class CheckoutError(Exception):
    """The repository or requested commit could not be checked out."""


@dataclass
class QaCheckout:
    """An isolated head checkout, its base checkout, and the PR diff."""

    root: Path
    base_root: Path
    run_dir: Path
    git_dir: Path
    git_env: Mapping[str, str]
    diff: str
    changed_files: tuple[str, ...]

    @property
    def scratch_dir(self) -> Path:
        """Private scratch space outside both checkouts."""
        path = self.run_dir / "scratch"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def changed_files_between(self, old_sha: str, new_sha: str) -> list[str] | None:
        """Return files changed from *old_sha* to *new_sha*, or None if unknown."""
        result = _run_git(
            ["diff", "--name-only", old_sha, new_sha],
            cwd=self.git_dir,
            env=self.git_env,
        )
        if result.returncode != 0:
            return None
        return list(_parse_paths(result.stdout))

    def cleanup(self) -> None:
        """Remove both checkouts and all scratch files."""
        shutil.rmtree(self.run_dir, ignore_errors=True)


class CheckoutPreparer(Protocol):
    """Prepares an isolated checkout for one QA run."""

    def prepare(
        self, repository: str, base_sha: str, head_sha: str, *, trusted: bool
    ) -> QaCheckout:
        """Return an isolated checkout; raise :class:`CheckoutError` on failure."""


def _parse_paths(raw: bytes | str) -> tuple[str, ...]:
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    return tuple(dict.fromkeys(line.strip() for line in text.splitlines() if line.strip()))


def _run_git(
    args: list[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=dict(env),
            capture_output=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CheckoutError(f"git {args[0]} failed: {exc}") from exc


class GitCheckoutPreparer:
    """Clone a local or remote repository into an isolated temporary directory.

    :param sources: Optional mapping of repository names (or URLs) to local git
        repositories. A source match clones locally, which tests and local
        read-only deployments use instead of network access.
    :param work_root: Parent directory for temporary checkouts; system temp by
        default.
    """

    def __init__(
        self,
        *,
        sources: Mapping[str, str | Path] | None = None,
        work_root: Path | None = None,
    ) -> None:
        self._sources = {
            key.strip().lower().removesuffix(".git"): str(value)
            for key, value in (sources or {}).items()
        }
        self._work_root = work_root

    def _source_url(self, repository: str) -> str:
        normalized = repository.strip().lower().removesuffix(".git")
        if normalized in self._sources:
            source = Path(self._sources[normalized]).expanduser()
            if not source.exists():
                raise CheckoutError(f"configured repository source does not exist: {source}")
            return str(source.resolve())
        repository = repository.strip()
        if "://" in repository or repository.startswith("git@"):
            return repository
        return f"https://github.com/{repository}.git"

    def _git(self, args: list[str], *, cwd: Path, env: Mapping[str, str]) -> bytes:
        result = _run_git(args, cwd=cwd, env=env)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).decode("utf-8", errors="replace").strip()
            raise CheckoutError(f"git {args[0]} failed: {detail[:500]}")
        return result.stdout

    def _rev_parse(self, cwd: Path, env: Mapping[str, str]) -> str:
        return self._git(["rev-parse", "HEAD"], cwd=cwd, env=env).decode().strip()

    def prepare(
        self, repository: str, base_sha: str, head_sha: str, *, trusted: bool
    ) -> QaCheckout:
        source = self._source_url(repository)
        if self._work_root is not None:
            self._work_root.mkdir(parents=True, exist_ok=True)
        run_dir = Path(
            tempfile.mkdtemp(
                prefix="omnigent-qa-",
                dir=str(self._work_root) if self._work_root is not None else None,
            )
        )
        head_dir = run_dir / "head"
        base_dir = run_dir / "base"
        home = run_dir / "git-home"
        tmp = run_dir / "git-tmp"
        env = isolated_env(home, tmp, trusted=trusted)
        try:
            clone_args = ["clone", "--quiet", "--no-checkout"]
            if Path(source).exists():
                clone_args.extend(["--no-hardlinks"])
            clone_args.extend([source, str(head_dir)])
            self._git(clone_args, cwd=run_dir, env=env)
            for sha in (base_sha, head_sha):
                check = _run_git(["cat-file", "-e", f"{sha}^{{commit}}"], cwd=head_dir, env=env)
                if check.returncode != 0:
                    fetch = _run_git(["fetch", "--quiet", "origin", sha], cwd=head_dir, env=env)
                    if fetch.returncode != 0:
                        raise CheckoutError(f"commit {sha} is not available in {repository}")
            self._git(
                ["checkout", "--quiet", "--detach", "--force", head_sha], cwd=head_dir, env=env
            )
            if self._rev_parse(head_dir, env) != head_sha:
                raise CheckoutError(f"head checkout did not land on {head_sha}")
            self._git(
                ["worktree", "add", "--quiet", "--detach", str(base_dir), base_sha],
                cwd=head_dir,
                env=env,
            )
            if self._rev_parse(base_dir, env) != base_sha:
                raise CheckoutError(f"base checkout did not land on {base_sha}")
            changed = _parse_paths(
                self._git(["diff", "--name-only", base_sha, head_sha], cwd=head_dir, env=env)
            )
            diff_bytes = self._git(
                ["diff", "--unified=3", "--no-color", base_sha, head_sha],
                cwd=head_dir,
                env=env,
            )
            diff = diff_bytes.decode("utf-8", errors="replace")
            if len(diff) > _MAX_DIFF_CHARS:
                diff = diff[:_MAX_DIFF_CHARS] + "\n[QA diff truncated]\n"
            return QaCheckout(
                root=head_dir,
                base_root=base_dir,
                run_dir=run_dir,
                git_dir=head_dir,
                git_env=env,
                diff=diff,
                changed_files=changed,
            )
        except Exception:
            shutil.rmtree(run_dir, ignore_errors=True)
            raise
