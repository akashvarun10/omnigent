"""Hidden-ref Git worktree checkpoints.

Snapshots and restores a session workspace using hidden Git refs under
``refs/omnigent/checkpoints/<safe_session_id>/<timestamp_ms>-<short_id>``
without touching user branches, ``HEAD``, ``git stash``, or the real Git index.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

CHECKPOINT_REF_PREFIX = "refs/omnigent/checkpoints"
_CHECKPOINT_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_SAFE_SESSION_RE = re.compile(r"[^A-Za-z0-9_-]")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_MAX_LABEL_LENGTH = 200
_DEFAULT_LABEL = "Checkpoint"


class CheckpointError(Exception):
    """Base error for worktree checkpoint operations."""


class CheckpointValidationError(CheckpointError):
    """Raised when a session id or checkpoint id is invalid."""


class NotAGitRepoError(CheckpointError):
    """Raised when a workspace directory is missing or not inside a Git repository."""


class CheckpointNotFoundError(CheckpointError):
    """Raised when a requested checkpoint ref does not exist for the session."""


@dataclass(frozen=True)
class CheckpointInfo:
    """Metadata describing a single hidden-ref worktree checkpoint.

    :param id: Leaf checkpoint identifier (``<timestamp_ms>-<short_id>``).
    :param session_id: Owning session identifier.
    :param sha: Full Git commit SHA of the snapshot.
    :param short_sha: Abbreviated 7-character commit SHA.
    :param label: Human-readable checkpoint label.
    :param created_at_ms: Creation timestamp in Unix milliseconds.
    :param ref: Full hidden Git ref path.
    """

    id: str
    session_id: str
    sha: str
    short_sha: str
    label: str
    created_at_ms: int
    ref: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize this checkpoint record to a JSON-compatible dictionary."""
        return asdict(self)


def validate_checkpoint_id(checkpoint_id: str) -> str:
    """Validate *checkpoint_id* against strict ref-safe characters.

    :param checkpoint_id: Candidate checkpoint identifier.
    :returns: The validated identifier unchanged.
    :raises CheckpointValidationError: If *checkpoint_id* is empty or contains
        disallowed characters (preventing ref injection and path traversal).
    """
    if not checkpoint_id or not _CHECKPOINT_ID_RE.fullmatch(checkpoint_id):
        raise CheckpointValidationError(
            "Invalid checkpoint id: only letters, digits, '_' and '-' are allowed"
        )
    return checkpoint_id


def _safe_session_id(session_id: str) -> str:
    """Convert *session_id* into a single safe Git ref path component.

    Appends a short SHA-256 digest of the raw *session_id* so distinct IDs
    that sanitize to the same prefix (e.g. ``sess/1`` vs ``sess_1``) never
    share a checkpoint namespace.

    :param session_id: Raw session identifier.
    :returns: Sanitized ref segment containing only ``[A-Za-z0-9_-]``.
    :raises CheckpointValidationError: If *session_id* has no usable characters.
    """
    safe = _SAFE_SESSION_RE.sub("_", session_id).strip("_")
    if not safe:
        raise CheckpointValidationError("Invalid session id for checkpoint namespace")
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:8]
    return f"{safe}-{digest}"


def _session_ref_prefix(session_id: str) -> str:
    """Return the hidden ref namespace prefix for *session_id*."""
    return f"{CHECKPOINT_REF_PREFIX}/{_safe_session_id(session_id)}"


def _run_git(
    cwd: Path,
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Execute a Git command in *cwd* without invoking a shell."""
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"exit code {proc.returncode}"
        raise CheckpointError(f"git {' '.join(args)} failed: {detail}")
    return proc


def _require_git_repo(workspace: Path) -> Path:
    """Verify *workspace* exists inside a Git working tree and return its root."""
    if not workspace.exists() or not workspace.is_dir():
        raise NotAGitRepoError(f"Workspace directory does not exist: {workspace}")
    proc = _run_git(workspace, ["rev-parse", "--show-toplevel"], check=False)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise NotAGitRepoError(f"Workspace is not a git repository: {workspace}")
    return Path(proc.stdout.strip())


def _normalize_label(label: str | None) -> str:
    """Normalize a checkpoint label to a clean, bounded single line."""
    if label is None:
        return _DEFAULT_LABEL
    cleaned = _CONTROL_CHARS_RE.sub(" ", label)
    collapsed = " ".join(cleaned.split()).strip()[:_MAX_LABEL_LENGTH].strip()
    return collapsed or _DEFAULT_LABEL


def _parse_created_at_ms(checkpoint_id: str, fallback_unix_s: str) -> int:
    """Extract millisecond timestamp from *checkpoint_id* or fall back to commit time."""
    head, sep, _ = checkpoint_id.partition("-")
    if sep and head.isdigit():
        return int(head)
    if fallback_unix_s.isdigit():
        return int(fallback_unix_s) * 1000
    return 0


def _commit_env(base_env: dict[str, str]) -> dict[str, str]:
    """Ensure fallback Git author/committer identity is present for ``commit-tree``."""
    env = dict(base_env)
    env.setdefault("GIT_AUTHOR_NAME", "Omnigent")
    env.setdefault("GIT_AUTHOR_EMAIL", "omnigent@localhost")
    env.setdefault("GIT_COMMITTER_NAME", "Omnigent")
    env.setdefault("GIT_COMMITTER_EMAIL", "omnigent@localhost")
    return env


def create_checkpoint(
    workspace: Path,
    session_id: str,
    label: str | None = None,
) -> CheckpointInfo:
    """Snapshot *workspace* into a hidden Git ref without touching ``HEAD`` or the index.

    Uses a temporary ``GIT_INDEX_FILE`` so staged and unstaged changes in the
    user's real Git index remain untouched.

    :param workspace: Path inside the target Git working tree.
    :param session_id: Session identifier scoping the hidden ref namespace.
    :param label: Optional human-readable label stored as the commit subject.
    :returns: Metadata describing the newly created checkpoint.
    :raises NotAGitRepoError: If *workspace* is not inside a Git repository.
    :raises CheckpointValidationError: If *session_id* is invalid.
    :raises CheckpointError: If a Git command fails.
    """
    repo_root = _require_git_repo(workspace)
    namespace = _session_ref_prefix(session_id)
    clean_label = _normalize_label(label)

    with tempfile.TemporaryDirectory(prefix="omnigent-ckpt-") as tmpdir:
        temp_index = os.path.join(tmpdir, "index")
        index_env = {**os.environ, "GIT_INDEX_FILE": temp_index}

        _run_git(repo_root, ["add", "-A", "--", "."], env=index_env)
        tree_sha = _run_git(repo_root, ["write-tree"], env=index_env).stdout.strip()

        head_proc = _run_git(repo_root, ["rev-parse", "--verify", "--quiet", "HEAD"], check=False)
        commit_args = ["commit-tree", tree_sha]
        if head_proc.returncode == 0 and head_proc.stdout.strip():
            commit_args.extend(["-p", head_proc.stdout.strip()])
        commit_args.extend(["-m", clean_label])

        commit_sha = _run_git(
            repo_root, commit_args, env=_commit_env(dict(os.environ))
        ).stdout.strip()

    timestamp_ms = int(time.time() * 1000)
    short_id = secrets.token_hex(4)
    checkpoint_id = f"{timestamp_ms}-{short_id}"
    ref = f"{namespace}/{checkpoint_id}"
    _run_git(repo_root, ["update-ref", ref, commit_sha])

    return CheckpointInfo(
        id=checkpoint_id,
        session_id=session_id,
        sha=commit_sha,
        short_sha=commit_sha[:7],
        label=clean_label,
        created_at_ms=timestamp_ms,
        ref=ref,
    )


def list_checkpoints(workspace: Path, session_id: str) -> list[CheckpointInfo]:
    """List hidden-ref checkpoints for *session_id*, newest first.

    :param workspace: Path inside the target Git working tree.
    :param session_id: Session identifier scoping the hidden ref namespace.
    :returns: Checkpoints ordered from newest to oldest.
    :raises NotAGitRepoError: If *workspace* is not inside a Git repository.
    :raises CheckpointValidationError: If *session_id* is invalid.
    """
    repo_root = _require_git_repo(workspace)
    prefix = f"{_session_ref_prefix(session_id)}/"

    fmt = "%(refname)%00%(objectname)%00%(contents:subject)%00%(committerdate:unix)"
    proc = _run_git(repo_root, ["for-each-ref", f"--format={fmt}", prefix])

    items: list[CheckpointInfo] = []
    for line in proc.stdout.splitlines():
        if not line:
            continue
        parts = line.split("\x00", 3)
        if len(parts) != 4:
            continue
        refname, sha, subject, committer_unix = parts
        if not refname.startswith(prefix):
            continue
        checkpoint_id = refname[len(prefix) :]
        if not _CHECKPOINT_ID_RE.fullmatch(checkpoint_id):
            continue
        items.append(
            CheckpointInfo(
                id=checkpoint_id,
                session_id=session_id,
                sha=sha,
                short_sha=sha[:7],
                label=subject or _DEFAULT_LABEL,
                created_at_ms=_parse_created_at_ms(checkpoint_id, committer_unix),
                ref=refname,
            )
        )

    items.sort(key=lambda item: (item.created_at_ms, item.id), reverse=True)
    return items


def restore_checkpoint(
    workspace: Path,
    session_id: str,
    checkpoint_id: str,
) -> CheckpointInfo:
    """Restore working-tree files from a hidden-ref checkpoint.

    Validates *checkpoint_id* and ensures the ref lives inside *session_id*'s
    hidden namespace. Uses a temporary ``GIT_INDEX_FILE`` with
    ``git checkout <sha> -- .`` so ``HEAD`` and the user's real staged index
    are left untouched. Modified and deleted files present in the snapshot are
    restored; newly created/untracked files added after the checkpoint are left
    untouched.

    :param workspace: Path inside the target Git working tree.
    :param session_id: Session identifier scoping the hidden ref namespace.
    :param checkpoint_id: Leaf checkpoint identifier to restore.
    :returns: Metadata describing the restored checkpoint.
    :raises CheckpointValidationError: If *checkpoint_id* or *session_id* is invalid.
    :raises NotAGitRepoError: If *workspace* is not inside a Git repository.
    :raises CheckpointNotFoundError: If the checkpoint ref does not exist for *session_id*.
    :raises CheckpointError: If restoring fails.
    """
    repo_root = _require_git_repo(workspace)
    valid_id = validate_checkpoint_id(checkpoint_id)
    ref = f"{_session_ref_prefix(session_id)}/{valid_id}"

    verify = _run_git(repo_root, ["rev-parse", "--verify", "--quiet", ref], check=False)
    sha = verify.stdout.strip()
    if verify.returncode != 0 or not sha:
        raise CheckpointNotFoundError(f"Checkpoint '{valid_id}' not found for session")

    meta_proc = _run_git(
        repo_root,
        ["show", "-s", "--format=%s%x00%ct", sha],
    )
    meta_parts = meta_proc.stdout.strip().split("\x00", 1)
    subject = meta_parts[0] if meta_parts else _DEFAULT_LABEL
    committer_unix = meta_parts[1] if len(meta_parts) > 1 else ""

    with tempfile.TemporaryDirectory(prefix="omnigent-ckpt-restore-") as tmpdir:
        temp_index = os.path.join(tmpdir, "index")
        index_env = {**os.environ, "GIT_INDEX_FILE": temp_index}
        _run_git(repo_root, ["checkout", sha, "--", "."], env=index_env)

    return CheckpointInfo(
        id=valid_id,
        session_id=session_id,
        sha=sha,
        short_sha=sha[:7],
        label=subject or _DEFAULT_LABEL,
        created_at_ms=_parse_created_at_ms(valid_id, committer_unix),
        ref=ref,
    )
