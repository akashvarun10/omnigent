"""Tests for hidden-ref worktree checkpoints and their REST routes."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from omnigent.errors import OmnigentError
from omnigent.server.routes.checkpoints import create_checkpoints_router
from omnigent.server.worktree_checkpoints import (
    CHECKPOINT_REF_PREFIX,
    CheckpointNotFoundError,
    CheckpointValidationError,
    NotAGitRepoError,
    create_checkpoint,
    list_checkpoints,
    restore_checkpoint,
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "app.txt").write_text("v1\n", encoding="utf-8")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-m", "initial commit")


def _make_app(workspace: str | None) -> tuple[TestClient, MagicMock]:
    store = MagicMock()
    if workspace is None:
        store.get_conversation.return_value = SimpleNamespace(workspace=None)
    else:
        store.get_conversation.return_value = SimpleNamespace(workspace=workspace)
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _handle_omnigent_error(_request: object, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": str(exc.code), "message": str(exc)}},
        )

    app.include_router(create_checkpoints_router(store), prefix="/v1")
    return TestClient(app), store


def test_create_list_restore_without_touching_head_or_index(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    head_before = _git(repo, "rev-parse", "HEAD")

    # Stage a distinct change in the real Git index.
    (repo / "staged.txt").write_text("staged-content\n", encoding="utf-8")
    _git(repo, "add", "staged.txt")
    index_before = _git(repo, "ls-files", "--stage")

    # Make an unstaged working-tree edit and an untracked file.
    (repo / "app.txt").write_text("before-turbo\n", encoding="utf-8")
    (repo / "note.txt").write_text("draft-note\n", encoding="utf-8")

    created = create_checkpoint(repo, "sess-123", label="Before Turbo")

    assert created.ref.startswith(f"{CHECKPOINT_REF_PREFIX}/sess-123-")
    assert created.label == "Before Turbo"
    assert created.short_sha == created.sha[:7]
    assert _git(repo, "rev-parse", "HEAD") == head_before
    assert _git(repo, "ls-files", "--stage") == index_before
    assert _git(repo, "stash", "list") == ""

    # Mutate files after the checkpoint.
    (repo / "app.txt").write_text("turbo-broke-it\n", encoding="utf-8")
    (repo / "note.txt").unlink()

    checkpoints = list_checkpoints(repo, "sess-123")
    assert len(checkpoints) == 1
    assert checkpoints[0].id == created.id

    restored = restore_checkpoint(repo, "sess-123", created.id)
    assert restored.id == created.id
    assert (repo / "app.txt").read_text(encoding="utf-8") == "before-turbo\n"
    assert (repo / "note.txt").read_text(encoding="utf-8") == "draft-note\n"
    assert _git(repo, "rev-parse", "HEAD") == head_before
    assert _git(repo, "ls-files", "--stage") == index_before


def test_list_checkpoints_is_newest_first(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    first = create_checkpoint(repo, "sess-order", label="first")
    (repo / "app.txt").write_text("v2\n", encoding="utf-8")
    second = create_checkpoint(repo, "sess-order", label="second")

    listed = list_checkpoints(repo, "sess-order")
    assert [item.id for item in listed] == [second.id, first.id]


@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        "../other",
        "a/b",
        "bad id",
        "bad..id",
        "refs/heads/main",
        "id;rm",
    ],
)
def test_restore_rejects_invalid_checkpoint_id(tmp_path: Path, bad_id: str) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    with pytest.raises(CheckpointValidationError):
        restore_checkpoint(repo, "sess-123", bad_id)


def test_restore_rejects_checkpoint_from_other_session(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    other = create_checkpoint(repo, "sess-other", label="other")
    with pytest.raises(CheckpointNotFoundError):
        restore_checkpoint(repo, "sess-mine", other.id)


def test_session_namespace_isolates_similar_ids(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    c_slash = create_checkpoint(repo, "sess/1", label="slash")
    c_under = create_checkpoint(repo, "sess_1", label="underscore")

    assert c_slash.ref != c_under.ref
    assert [item.id for item in list_checkpoints(repo, "sess/1")] == [c_slash.id]
    assert [item.id for item in list_checkpoints(repo, "sess_1")] == [c_under.id]
    with pytest.raises(CheckpointNotFoundError):
        restore_checkpoint(repo, "sess_1", c_slash.id)


def test_create_checkpoint_sanitizes_null_bytes_and_control_chars(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    raw_label = "Before\x00Turbo\x07\n" + ("x" * 250)
    created = create_checkpoint(repo, "sess-label", label=raw_label)
    assert "\x00" not in created.label
    assert "\x07" not in created.label
    assert "\n" not in created.label
    assert len(created.label) == 200
    assert created.label.startswith("Before Turbo")


def test_non_git_workspace_raises(tmp_path: Path) -> None:
    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()

    with pytest.raises(NotAGitRepoError):
        list_checkpoints(plain_dir, "sess-1")


def test_routes_happy_path_and_errors(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    client, store = _make_app(str(repo))

    # Empty list initially
    res = client.get("/v1/sessions/sess-1/checkpoints")
    assert res.status_code == 200
    assert res.json() == {"checkpoints": []}

    # Create
    res = client.post("/v1/sessions/sess-1/checkpoints", json={"label": "Pre-run"})
    assert res.status_code == 201
    created = res.json()
    assert created["label"] == "Pre-run"

    # Over-length label rejected by validation -> 422
    res = client.post("/v1/sessions/sess-1/checkpoints", json={"label": "a" * 201})
    assert res.status_code == 422

    # Null-byte label handled cleanly without 500
    res = client.post("/v1/sessions/sess-1/checkpoints", json={"label": "Safe\x00Label"})
    assert res.status_code == 201
    assert res.json()["label"] == "Safe Label"

    # Modify and restore
    (repo / "app.txt").write_text("changed\n", encoding="utf-8")
    res = client.post(f"/v1/sessions/sess-1/checkpoints/{created['id']}/restore")
    assert res.status_code == 200
    assert (repo / "app.txt").read_text(encoding="utf-8") == "v1\n"

    # Invalid checkpoint_id -> 400
    res = client.post("/v1/sessions/sess-1/checkpoints/bad..id/restore")
    assert res.status_code == 400

    # Missing workspace -> 404
    store.get_conversation.return_value = SimpleNamespace(workspace=None)
    res = client.get("/v1/sessions/sess-1/checkpoints")
    assert res.status_code == 404

    # Missing session -> 404
    store.get_conversation.return_value = None
    res = client.get("/v1/sessions/missing/checkpoints")
    assert res.status_code == 404

    # Not a git repo -> 400
    plain = tmp_path / "not-git"
    plain.mkdir()
    store.get_conversation.return_value = SimpleNamespace(workspace=str(plain))
    res = client.get("/v1/sessions/sess-1/checkpoints")
    assert res.status_code == 400


def test_routes_with_real_auth_and_permission_store(tmp_path: Path) -> None:
    from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    repo = tmp_path / "repo"
    _init_repo(repo)
    db_uri = f"sqlite:///{tmp_path / 'checkpoints.db'}"

    conversation_store = SqlAlchemyConversationStore(db_uri)
    permission_store = SqlAlchemyPermissionStore(db_uri)
    auth_provider = UnifiedAuthProvider(source="header", local_single_user=False)

    conv = conversation_store.create_conversation(workspace=str(repo), title="Auth test")
    permission_store.grant("alice@example.com", conv.id, LEVEL_OWNER)

    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _handle_omnigent_error(_request: object, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": str(exc.code), "message": str(exc)}},
        )

    app.include_router(
        create_checkpoints_router(
            conversation_store,
            auth_provider=auth_provider,
            permission_store=permission_store,
        ),
        prefix="/v1",
    )
    client = TestClient(app)

    # Unauthenticated -> 401
    res = client.get(f"/v1/sessions/{conv.id}/checkpoints")
    assert res.status_code == 401

    # Unauthorized stranger -> 404
    res = client.get(
        f"/v1/sessions/{conv.id}/checkpoints",
        headers={"X-Forwarded-Email": "eve@example.com"},
    )
    assert res.status_code == 404

    # Authenticated owner -> 200 / 201
    owner_headers = {"X-Forwarded-Email": "alice@example.com"}
    res = client.get(f"/v1/sessions/{conv.id}/checkpoints", headers=owner_headers)
    assert res.status_code == 200
    assert res.json() == {"checkpoints": []}

    res = client.post(
        f"/v1/sessions/{conv.id}/checkpoints",
        json={"label": "Owner checkpoint"},
        headers=owner_headers,
    )
    assert res.status_code == 201
    created = res.json()
    assert created["label"] == "Owner checkpoint"

    res = client.post(
        f"/v1/sessions/{conv.id}/checkpoints/{created['id']}/restore",
        headers=owner_headers,
    )
    assert res.status_code == 200
    assert res.json()["id"] == created["id"]
