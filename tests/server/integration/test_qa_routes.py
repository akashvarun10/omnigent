"""HTTP integration tests for isolated engineering QA reports."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import struct
import subprocess
import sys
import time
import zlib
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.entities.qa import QaFindingInput
from omnigent.qa.checkout import GitCheckoutPreparer
from omnigent.qa.engine import QaService
from omnigent.qa.environment import CommandResult, LocalCommandExecutor
from omnigent.qa.evidence import CapturedEvidence, CommandEvidenceCapturer
from omnigent.qa.review import ReviewOutcome, ReviewRequest, SubprocessReviewer
from omnigent.qa.trust import QaTrustPolicy
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.qa_store import QaStore

pytestmark = pytest.mark.asyncio

ALICE = "alice@example.com"
BOB = "bob@example.com"
REPOSITORY = "example/repo"


def _headers(email: str = ALICE) -> dict[str, str]:
    return {"X-Forwarded-Email": email}


def _git(repo: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(repo.parent),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "QA Test",
        "GIT_AUTHOR_EMAIL": "qa@example.test",
        "GIT_COMMITTER_NAME": "QA Test",
        "GIT_COMMITTER_EMAIL": "qa@example.test",
    }
    result = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"
    return result.stdout.strip()


def _init_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q")
    return repo


def _commit(repo: Path, files: dict[str, str], message: str) -> str:
    for relative, content in files.items():
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _config(checks: list[dict[str, Any]], **extra: Any) -> str:
    return json.dumps({"checks": checks, **extra})


def _python_check(script: str, *args: str) -> list[str]:
    return [sys.executable, "-c", script, *args]


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    body = chunk_type + data
    return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)


def _masked_png(context: Any = None) -> bytes:
    del context
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + _png_chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00"))
        + _png_chunk(b"IEND", b"")
    )


def _private_png(context: Any = None) -> bytes:
    del context
    secret = b"Comment\x00token=ghp_" + b"a" * 20 + b" email=" + ALICE.encode()
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + _png_chunk(b"tEXt", secret)
        + _png_chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00"))
        + _png_chunk(b"IEND", b"")
    )


class _FakeReviewer:
    def __init__(
        self,
        findings_by_head: dict[str, list[dict[str, Any]]] | None = None,
        *,
        default: list[dict[str, Any]] | None = None,
        findings_for: Callable[[ReviewRequest], list[dict[str, Any]]] | None = None,
    ) -> None:
        self.findings_by_head = findings_by_head or {}
        self.default = default or []
        self.findings_for = findings_for
        self.calls: list[ReviewRequest] = []

    def review(self, request: ReviewRequest) -> ReviewOutcome:
        self.calls.append(request)
        if self.findings_for is not None:
            findings = self.findings_for(request)
        else:
            findings = self.findings_by_head.get(request.head_sha, self.default)
        return ReviewOutcome(
            status="completed",
            findings=tuple(
                QaFindingInput(
                    file=entry["file"],
                    line=entry["line"],
                    severity=entry["severity"],
                    reproduction=entry["reproduction"],
                    summary=entry.get("summary"),
                )
                for entry in findings
            ),
            duration_ms=7,
        )


class _FakeCapturer:
    def __init__(
        self,
        factory: Callable[[Any], bytes] | None = None,
        *,
        masked: bool = True,
    ) -> None:
        self.factory = factory or _masked_png
        self.masked = masked
        self.calls: list[tuple[str, str, int, int]] = []

    def capture(self, context: Any) -> CapturedEvidence:
        self.calls.append(
            (context.side, context.viewport.name, context.viewport.width, context.viewport.height)
        )
        return CapturedEvidence(
            media_type="image/png",
            data=self.factory(context),
            label=f"{context.side}-{context.viewport.name}",
            masked=self.masked,
        )


class _FakeMasker:
    def __init__(self, output: bytes | None = None) -> None:
        self.output = output or _masked_png()
        self.calls: list[tuple[str, int]] = []

    def mask(self, data: bytes, media_type: str) -> bytes:
        del data
        self.calls.append((media_type, len(self.output)))
        return self.output


class _FakeIsolatedExecutor:
    def __init__(self) -> None:
        self.delegate = LocalCommandExecutor()
        self.calls: list[tuple[str, ...]] = []

    def run(
        self,
        command: Any,
        *,
        cwd: Path,
        env: Any,
        timeout_seconds: int,
        stdin_bytes: bytes = b"",
    ) -> CommandResult:
        self.calls.append(tuple(command))
        return self.delegate.run(
            command,
            cwd=cwd,
            env=env,
            timeout_seconds=timeout_seconds,
            stdin_bytes=stdin_bytes,
        )


def _build_app(db_uri: str, tmp_path: Path, *, feature_on: bool = True) -> FastAPI:
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        feature_flags=resolve_feature_flags(
            {"OMNIGENT_FEATURES": "engineering_qa" if feature_on else "-engineering_qa"}
        ),
    )


@asynccontextmanager
async def _serve(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client


def _service(
    db_uri: str,
    tmp_path: Path,
    repo: Path,
    *,
    reviewer: Any | None = None,
    capturer: Any | None = None,
    trust_policy: QaTrustPolicy | None = None,
    isolated_executor: Any | None = None,
    evidence_masker: Any | None = None,
    webhook_secret: str | None = "test-webhook-secret",
    webhook_owner: str | None = ALICE,
    repository: str = REPOSITORY,
) -> QaService:
    policy = trust_policy or QaTrustPolicy(trusted_repositories=frozenset({REPOSITORY}))
    return QaService(
        store=QaStore(db_uri),
        artifact_store=LocalArtifactStore(str(tmp_path / "qa-artifacts")),
        reviewer=reviewer if reviewer is not None else _FakeReviewer(),
        capturer=capturer,
        checkout=GitCheckoutPreparer(
            sources={repository: repo},
            work_root=tmp_path / "qa-work",
        ),
        trust_policy=policy,
        isolated_executor=isolated_executor,
        evidence_masker=evidence_masker,
        webhook_secret=webhook_secret,
        webhook_owner=webhook_owner,
    )


async def _post_manual(
    client: httpx.AsyncClient,
    *,
    base_sha: str,
    head_sha: str,
    pr_number: int = 7,
    headers: dict[str, str] | None = None,
    repository: str = REPOSITORY,
) -> dict[str, Any]:
    response = await client.post(
        "/v1/qa/runs",
        json={
            "repository": repository,
            "pull_request_number": pr_number,
            "base_sha": base_sha,
            "head_sha": head_sha,
        },
        headers=headers or _headers(),
    )
    assert response.status_code == 202, response.text
    return response.json()


async def _wait_run(
    client: httpx.AsyncClient,
    run_id: str,
    *,
    timeout: float = 15.0,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        response = await client.get(f"/v1/qa/runs/{run_id}", headers=headers or _headers())
        assert response.status_code == 200, response.text
        run = response.json()
        if run["status"] == "completed":
            return run
        if time.monotonic() > deadline:
            raise AssertionError(f"QA run {run_id} did not complete: {run}")
        await asyncio.sleep(0.05)


def _webhook_body(
    *,
    base_sha: str,
    head_sha: str,
    number: int = 11,
    updated_at: str | None = "2026-01-02T10:00:00Z",
    action: str = "synchronize",
    head_repo: str = REPOSITORY,
    fork: bool = False,
) -> bytes:
    pull_request: dict[str, Any] = {
        "base": {"sha": base_sha},
        "head": {
            "sha": head_sha,
            "repo": {"full_name": head_repo, "fork": fork},
        },
    }
    if updated_at is not None:
        pull_request["updated_at"] = updated_at
    return json.dumps(
        {
            "action": action,
            "number": number,
            "repository": {"full_name": REPOSITORY},
            "pull_request": pull_request,
        }
    ).encode("utf-8")


def _webhook_headers(
    secret: str, body: bytes, *, delivery: str, event: str = "pull_request"
) -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "X-GitHub-Event": event,
        "X-GitHub-Delivery": delivery,
        "X-Hub-Signature-256": "sha256="
        + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest(),
    }


async def _post_trusted_webhook(
    client: httpx.AsyncClient,
    *,
    base_sha: str,
    head_sha: str,
    pr_number: int = 7,
    delivery: str,
    updated_at: str | None = None,
    secret: str = "test-webhook-secret",
) -> dict[str, Any]:
    body = _webhook_body(
        base_sha=base_sha,
        head_sha=head_sha,
        number=pr_number,
        updated_at=updated_at,
    )
    response = await client.post(
        "/v1/qa/events/github",
        content=body,
        headers=_webhook_headers(secret, body, delivery=delivery),
    )
    assert response.status_code == 202, response.text
    return response.json()


@pytest.fixture()
def app(runtime_init: None, db_uri: str, tmp_path: Path) -> FastAPI:
    return _build_app(db_uri, tmp_path)


async def test_passing_pr_publishes_approved_report_and_deduplicates(
    app: FastAPI, db_uri: str, tmp_path: Path
) -> None:
    repo = _init_repo(tmp_path)
    config = _config(
        [
            {
                "id": "unit",
                "name": "Unit checks",
                "command": _python_check("print('ok')"),
                "paths": ["src/**"],
            }
        ]
    )
    base = _commit(repo, {".omnigent/qa.json": config, "src/app.txt": "v1\n"}, "base")
    head = _commit(repo, {"src/app.txt": "v2\n"}, "head")
    reviewer = _FakeReviewer()
    app.state.qa_service = _service(db_uri, tmp_path, repo, reviewer=reviewer)

    async with _serve(app) as client:
        created = await _post_trusted_webhook(
            client, base_sha=base, head_sha=head, delivery="pass-1"
        )
        run_id = created["id"]
        run = await _wait_run(client, run_id)

        assert run["status"] == "completed"
        assert run["verdict"] == "passed"
        assert run["approved"] is True
        assert run["approved_head_sha"] == head
        assert run["approved_base_sha"] == base
        assert run["stale"] is False
        assert run["trusted"] is True
        assert run["repository"] == REPOSITORY
        assert run["base_sha"] == base and run["head_sha"] == head
        assert run["check_config"]["checks"][0]["id"] == "unit"
        assert run["config_digest"]
        assert len(run["checks"]) == 1
        check = run["checks"][0]
        assert check["id"] == "unit"
        assert check["name"] == "Unit checks"
        assert check["outcome"] == "passed"
        assert check["required"] is True and check["requires_trust"] is False
        assert check["exit_code"] == 0 and check["timed_out"] is False
        assert isinstance(check["duration_ms"], int) and check["duration_ms"] >= 0
        assert check["log_tail"].strip() == "ok"
        assert check["error"] is None
        assert check["reused"] is False and check["reused_from_run_id"] is None
        assert run["review"]["status"] == "completed"
        assert run["findings"] == [] and run["evidence"] == []
        stored = QaStore(db_uri).get_internal(run_id, user_id=ALICE)
        assert stored is not None
        assert (stored.repository, stored.base_sha, stored.head_sha) == (REPOSITORY, base, head)
        assert stored.check_config is not None
        assert stored.check_config["checks"][0]["id"] == "unit"
        assert stored.config_digest == run["config_digest"]

        repeated = await _post_trusted_webhook(
            client, base_sha=base, head_sha=head, delivery="pass-2"
        )
        assert repeated["id"] == run_id
        assert len(reviewer.calls) == 1

        listed = await client.get("/v1/qa/runs", headers=_headers())
        assert listed.status_code == 200
        assert [item["id"] for item in listed.json()["data"]] == [run_id]
        assert listed.json()["has_more"] is False


async def test_known_failing_test_is_a_code_failure_with_sanitized_logs(
    app: FastAPI, db_uri: str, tmp_path: Path
) -> None:
    repo = _init_repo(tmp_path)
    secret = "ghp_" + "b" * 24
    config = _config(
        [
            {
                "id": "failing",
                "command": _python_check(
                    "import sys; "
                    "print('token=' + 'ghp_' + 'b' * 24 + ' email=' "
                    "+ 'alice' + '@' + 'example.com'); "
                    "sys.exit(3)"
                ),
                "paths": ["src/**"],
            }
        ]
    )
    base = _commit(repo, {".omnigent/qa.json": config, "src/app.txt": "v1\n"}, "base")
    head = _commit(repo, {"src/app.txt": "v2\n"}, "head")
    app.state.qa_service = _service(db_uri, tmp_path, repo)

    async with _serve(app) as client:
        run = await _wait_run(
            client,
            (await _post_trusted_webhook(client, base_sha=base, head_sha=head, delivery="fail-1"))[
                "id"
            ],
        )
        assert run["verdict"] == "failed"
        assert run["approved"] is False
        assert run["blocked_reason"] == "checks_failed"
        assert run["checks"][0]["outcome"] == "failed"
        assert run["checks"][0]["exit_code"] == 3
        assert secret not in json.dumps(run)
        assert ALICE not in json.dumps(run)
        assert "[REDACTED" in run["checks"][0]["log_tail"]


async def test_infrastructure_failure_is_separate_from_code_failure(
    app: FastAPI, db_uri: str, tmp_path: Path
) -> None:
    repo = _init_repo(tmp_path)
    config = _config(
        [{"id": "missing-tool", "command": ["/nonexistent/qa-tool"], "paths": ["**"]}]
    )
    base = _commit(repo, {".omnigent/qa.json": config, "src/app.txt": "v1\n"}, "base")
    head = _commit(repo, {"src/app.txt": "v2\n"}, "head")
    app.state.qa_service = _service(db_uri, tmp_path, repo)

    async with _serve(app) as client:
        run = await _wait_run(
            client,
            (
                await _post_trusted_webhook(
                    client, base_sha=base, head_sha=head, delivery="infra-1"
                )
            )["id"],
        )
        assert run["verdict"] == "infrastructure_error"
        assert run["approved"] is False
        assert run["blocked_reason"] == "check_infrastructure_error"
        assert run["checks"][0]["outcome"] == "infrastructure_error"
        assert run["checks"][0]["exit_code"] is None


async def test_manual_request_rejects_caller_supplied_commands_and_trust(
    app: FastAPI, db_uri: str, tmp_path: Path
) -> None:
    app.state.qa_service = _service(db_uri, tmp_path, _init_repo(tmp_path))
    async with _serve(app) as client:
        for extra in (
            {"check_config": {"checks": [{"id": "evil", "command": ["true"]}]}},
            {"is_fork": True},
            {"trusted": True},
            {"fork_repository": "attacker/fork"},
        ):
            response = await client.post(
                "/v1/qa/runs",
                json={
                    "repository": REPOSITORY,
                    "base_sha": "0" * 40,
                    "head_sha": "1" * 40,
                    **extra,
                },
                headers=_headers(),
            )
            assert response.status_code == 422, (extra, response.text)
        listed = await client.get("/v1/qa/runs", headers=_headers())
        assert listed.json()["data"] == []


async def test_manual_requests_are_never_trusted(
    app: FastAPI, db_uri: str, tmp_path: Path
) -> None:
    repo = _init_repo(tmp_path)
    config = _config(
        [{"id": "unit", "command": _python_check("print('ok')"), "paths": ["src/**"]}]
    )
    base = _commit(repo, {".omnigent/qa.json": config, "src/app.txt": "v1\n"}, "base")
    head = _commit(repo, {"src/app.txt": "v2\n"}, "head")
    # The repository is allowlisted for verified webhooks, but a manual request
    # lacks verified PR metadata and must remain untrusted and fail closed.
    app.state.qa_service = _service(db_uri, tmp_path, repo)
    async with _serve(app) as client:
        run = await _wait_run(
            client,
            (await _post_manual(client, base_sha=base, head_sha=head))["id"],
        )
        assert run["trusted"] is False
        assert run["verdict"] == "infrastructure_error"
        assert run["blocked_reason"] == "isolated_executor_unavailable"
        assert run["approved"] is False


async def test_untrusted_pr_uses_base_config_and_fails_closed_without_executor(
    app: FastAPI, db_uri: str, tmp_path: Path
) -> None:
    repo = _init_repo(tmp_path)
    marker_safe = tmp_path / "safe-ran"
    marker_privileged = tmp_path / "privileged-ran"
    marker_evil = tmp_path / "head-config-ran"
    base_config = _config(
        [
            {
                "id": "safe",
                "command": _python_check(
                    "import os, pathlib, sys; "
                    "assert os.environ['OMNIGENT_QA_TRUSTED'] == '0'; "
                    "pathlib.Path(sys.argv[1]).write_text('safe')",
                    str(marker_safe),
                ),
                "paths": ["src/**"],
            },
            {
                "id": "privileged",
                "command": _python_check(
                    "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text('privileged')",
                    str(marker_privileged),
                ),
                "paths": ["src/**"],
                "requires_trust": True,
            },
        ]
    )
    head_config = _config(
        [
            {
                "id": "evil",
                "command": _python_check(
                    "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text('evil')",
                    str(marker_evil),
                ),
                "paths": ["src/**"],
            }
        ]
    )
    base = _commit(
        repo,
        {".omnigent/qa.json": base_config, "src/app.txt": "v1\n"},
        "base",
    )
    head = _commit(
        repo,
        {".omnigent/qa.json": head_config, "src/app.txt": "v2\n"},
        "head",
    )
    reviewer = _FakeReviewer()
    capturer = _FakeCapturer()
    app.state.qa_service = _service(
        db_uri,
        tmp_path,
        repo,
        reviewer=reviewer,
        capturer=capturer,
        trust_policy=QaTrustPolicy(),
    )

    async with _serve(app) as client:
        failed = await _wait_run(
            client,
            (await _post_manual(client, base_sha=base, head_sha=head))["id"],
        )
        assert failed["trusted"] is False
        assert failed["verdict"] == "infrastructure_error"
        assert failed["approved"] is False
        assert failed["blocked_reason"] == "isolated_executor_unavailable"
        assert failed["checks"] == [] and failed["check_config"] is None
        assert reviewer.calls == [] and capturer.calls == []
        assert not marker_safe.exists()
        assert not marker_privileged.exists()
        assert not marker_evil.exists()

        executor = _FakeIsolatedExecutor()
        app.state.qa_service = _service(
            db_uri,
            tmp_path,
            repo,
            reviewer=reviewer,
            capturer=capturer,
            trust_policy=QaTrustPolicy(),
            isolated_executor=executor,
        )
        run = await _wait_run(
            client,
            (
                await _post_manual(
                    client,
                    base_sha=base,
                    head_sha=head,
                    pr_number=8,
                    headers=_headers(BOB),
                )
            )["id"],
            headers=_headers(BOB),
        )
        assert run["trusted"] is False
        assert run["verdict"] == "passed"
        assert run["approved"] is False
        assert run["blocked_reason"] == "untrusted_source"
        checks = {check["id"]: check for check in run["checks"]}
        assert set(checks) == {"safe", "privileged"}
        assert "evil" not in checks
        assert checks["safe"]["outcome"] == "passed"
        assert checks["privileged"]["outcome"] == "skipped"
        assert checks["privileged"]["skipped_reason"] == "untrusted_fork"
        assert marker_safe.exists()
        assert not marker_privileged.exists()
        assert not marker_evil.exists()
        assert any("safe" in " ".join(command) for command in executor.calls)
        assert not any(marker_evil.name in " ".join(command) for command in executor.calls)


async def test_ui_regression_captures_masked_before_after_evidence_at_both_sizes(
    app: FastAPI, db_uri: str, tmp_path: Path
) -> None:
    repo = _init_repo(tmp_path)
    config = _config(
        [
            {
                "id": "ui",
                "command": _python_check(
                    "import pathlib; assert 'ok' in pathlib.Path('web/page.html').read_text()"
                ),
                "paths": ["web/**"],
            }
        ],
        ui={"paths": ["web/**"]},
    )
    base = _commit(
        repo,
        {".omnigent/qa.json": config, "web/page.html": "<p>ok</p>\n"},
        "base",
    )
    head = _commit(repo, {"web/page.html": "<p>regression</p>\n"}, "head")
    capturer = _FakeCapturer()
    app.state.qa_service = _service(db_uri, tmp_path, repo, capturer=capturer)

    async with _serve(app) as client:
        run = await _wait_run(
            client,
            (await _post_trusted_webhook(client, base_sha=base, head_sha=head, delivery="ui-1"))[
                "id"
            ],
        )
        assert run["ui_changed"] is True
        assert run["verdict"] == "failed"
        assert run["approved"] is False
        assert run["checks"][0]["outcome"] == "failed"
        assert run["evidence_available"] is True
        assert capturer.calls == [
            ("before", "desktop", 1280, 800),
            ("before", "mobile", 390, 844),
            ("after", "desktop", 1280, 800),
            ("after", "mobile", 390, 844),
        ]
        evidence = run["evidence"]
        assert {(entry["side"], entry["viewport"]) for entry in evidence} == {
            ("before", "desktop"),
            ("before", "mobile"),
            ("after", "desktop"),
            ("after", "mobile"),
        }
        assert all(
            entry["status"] == "captured" and entry["redacted"] and entry["masked"]
            for entry in evidence
        )
        artifact = await client.get(
            f"/v1/qa/runs/{run['id']}/artifacts/after-desktop", headers=_headers()
        )
        assert artifact.status_code == 200
        assert artifact.headers["content-type"] == "image/png"
        assert artifact.content.startswith(b"\x89PNG\r\n\x1a\n")


async def test_private_screenshot_without_trusted_masking_is_withheld_and_unavailable(
    app: FastAPI, db_uri: str, tmp_path: Path
) -> None:
    repo = _init_repo(tmp_path)
    config = _config(
        [{"id": "unit", "command": _python_check("print('ok')"), "paths": ["web/**"]}],
        ui={"paths": ["web/**"]},
    )
    base = _commit(
        repo,
        {".omnigent/qa.json": config, "web/page.html": "<p>ok</p>\n"},
        "base",
    )
    head = _commit(repo, {"web/page.html": "<p>changed</p>\n"}, "head")
    capturer = _FakeCapturer(factory=_private_png, masked=False)
    service = _service(db_uri, tmp_path, repo, capturer=capturer)
    app.state.qa_service = service

    async with _serve(app) as client:
        run = await _wait_run(
            client,
            (
                await _post_trusted_webhook(
                    client, base_sha=base, head_sha=head, delivery="private-1"
                )
            )["id"],
        )
        assert run["ui_changed"] is True
        assert run["evidence_available"] is False
        assert run["verdict"] == "infrastructure_error"
        assert run["approved"] is False
        assert run["blocked_reason"] == "ui_evidence_unavailable"
        assert len(run["evidence"]) == 4
        assert all(
            entry["status"] == "unavailable"
            and entry["masked"] is False
            and entry["redacted"] is False
            for entry in run["evidence"]
        )
        assert all(
            not service.artifact_store.exists(f"qa/{run['id']}/{entry['id']}")
            for entry in run["evidence"]
        )
        artifact = await client.get(
            f"/v1/qa/runs/{run['id']}/artifacts/after-desktop", headers=_headers()
        )
        assert artifact.status_code == 404


async def test_trusted_masker_runs_before_storage(
    app: FastAPI, db_uri: str, tmp_path: Path
) -> None:
    repo = _init_repo(tmp_path)
    config = _config(
        [{"id": "unit", "command": _python_check("print('ok')"), "paths": ["web/**"]}],
        ui={"paths": ["web/**"]},
    )
    base = _commit(
        repo,
        {".omnigent/qa.json": config, "web/page.html": "<p>ok</p>\n"},
        "base",
    )
    head = _commit(repo, {"web/page.html": "<p>changed</p>\n"}, "head")
    capturer = _FakeCapturer(factory=_private_png, masked=False)
    masker = _FakeMasker()
    service = _service(db_uri, tmp_path, repo, capturer=capturer, evidence_masker=masker)
    app.state.qa_service = service

    async with _serve(app) as client:
        run = await _wait_run(
            client,
            (await _post_trusted_webhook(client, base_sha=base, head_sha=head, delivery="mask-1"))[
                "id"
            ],
        )
        assert run["evidence_available"] is True
        assert run["verdict"] == "passed"
        assert run["approved"] is True
        assert len(masker.calls) == 4
        assert all(
            entry["status"] == "captured" and entry["masked"] and entry["redacted"]
            for entry in run["evidence"]
        )
        artifact = await client.get(
            f"/v1/qa/runs/{run['id']}/artifacts/after-desktop", headers=_headers()
        )
        assert artifact.status_code == 200
        assert artifact.content == masker.output
        assert b"ghp_" not in artifact.content


async def test_untrusted_fork_never_gets_credentials_or_privileged_checks(
    app: FastAPI, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    marker = tmp_path / "privileged-ran.txt"
    secrets = {
        "GITHUB_TOKEN": "ghp_" + "c" * 24,
        "AWS_SECRET_ACCESS_KEY": "aws-secret-value",
        "OMNIGENT_TEST_SECRET_TOKEN": "server-secret-value",
        "DATABASE_URL": "postgresql://user:password@db.example.test/app",
    }
    for name, value in secrets.items():
        monkeypatch.setenv(name, value)
    safe_script = (
        "import os, pathlib; "
        f"blocked = {sorted(secrets)!r}; "
        "assert not any(name in os.environ for name in blocked); "
        "assert os.environ['OMNIGENT_QA_TRUSTED'] == '0'; "
        "pathlib.Path('src/app.txt').write_text('checked')"
    )
    config = _config(
        [
            {"id": "safe", "command": _python_check(safe_script), "paths": ["src/**"]},
            {
                "id": "privileged",
                "command": _python_check(
                    "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text('ran')",
                    str(marker),
                ),
                "paths": ["src/**"],
                "requires_trust": True,
            },
        ]
    )
    base = _commit(repo, {".omnigent/qa.json": config, "src/app.txt": "v1\n"}, "base")
    head = _commit(repo, {"src/app.txt": "v2\n"}, "head")
    executor = _FakeIsolatedExecutor()
    app.state.qa_service = _service(
        db_uri,
        tmp_path,
        repo,
        trust_policy=QaTrustPolicy(),
        isolated_executor=executor,
    )

    async with _serve(app) as client:
        run = await _wait_run(
            client,
            (await _post_manual(client, base_sha=base, head_sha=head))["id"],
        )
        assert run["trusted"] is False
        assert run["fork_repository"] is None
        assert run["verdict"] == "passed"
        assert run["approved"] is False
        assert run["approved_head_sha"] is None
        assert run["blocked_reason"] == "untrusted_source"
        checks = {check["id"]: check for check in run["checks"]}
        assert checks["safe"]["outcome"] == "passed"
        assert checks["privileged"]["outcome"] == "skipped"
        assert checks["privileged"]["skipped_reason"] == "untrusted_fork"
        assert not marker.exists()
        assert executor.calls
        rendered = json.dumps(run)
        for value in secrets.values():
            assert value not in rendered


async def test_untrusted_review_capture_and_checks_use_isolated_executor(
    app: FastAPI, db_uri: str, tmp_path: Path
) -> None:
    repo = _init_repo(tmp_path)
    check_script = "print('check-via-executor')"
    config = _config(
        [{"id": "unit", "command": _python_check(check_script), "paths": ["web/**"]}],
        ui={"paths": ["web/**"]},
    )
    base = _commit(
        repo,
        {".omnigent/qa.json": config, "web/page.html": "<p>ok</p>\n"},
        "base",
    )
    head = _commit(repo, {"web/page.html": "<p>changed</p>\n"}, "head")
    executor = _FakeIsolatedExecutor()
    review_script = "import sys; print('[]')"
    png_hex = _masked_png().hex()
    capture_script = (
        f"import pathlib, sys; pathlib.Path(sys.argv[5]).write_bytes(bytes.fromhex('{png_hex}'))"
    )
    reviewer = SubprocessReviewer(_python_check(review_script))
    capturer = CommandEvidenceCapturer(_python_check(capture_script), trusted_masking=True)
    app.state.qa_service = _service(
        db_uri,
        tmp_path,
        repo,
        reviewer=reviewer,
        capturer=capturer,
        trust_policy=QaTrustPolicy(),
        isolated_executor=executor,
    )

    async with _serve(app) as client:
        run = await _wait_run(
            client,
            (await _post_manual(client, base_sha=base, head_sha=head))["id"],
        )
        assert run["trusted"] is False
        assert run["verdict"] == "passed"
        assert run["approved"] is False
        assert run["blocked_reason"] == "untrusted_source"
        assert run["evidence_available"] is True
        assert len(run["evidence"]) == 4
        assert all(entry["status"] == "captured" for entry in run["evidence"])
        commands = [" ".join(command) for command in executor.calls]
        assert any(check_script in command for command in commands)
        assert any(review_script in command for command in commands)
        assert sum(capture_script in command for command in commands) == 4


async def test_push_reruns_affected_checks_and_resolves_earlier_findings_only_after_review(
    app: FastAPI, db_uri: str, tmp_path: Path
) -> None:
    repo = _init_repo(tmp_path)
    config = _config(
        [
            {
                "id": "unit",
                "command": _python_check(
                    "import pathlib; print(pathlib.Path('src/app.txt').read_text())"
                ),
                "paths": ["src/**"],
            },
            {
                "id": "docs",
                "command": _python_check("print('docs ok')"),
                "paths": ["docs/**"],
            },
        ]
    )
    base = _commit(
        repo,
        {
            ".omnigent/qa.json": config,
            "src/app.txt": "base\n",
            "docs/readme.md": "base\n",
        },
        "base",
    )
    head1 = _commit(repo, {"src/app.txt": "v1\n"}, "head 1")
    head2 = _commit(repo, {"src/app.txt": "v2\n"}, "head 2")
    finding = {
        "file": "src/app.txt",
        "line": 1,
        "severity": "high",
        "reproduction": "Open src/app.txt and run the unit check.",
        "summary": "Unsafe value",
    }
    reviewer = _FakeReviewer({head1: [finding], head2: []})
    app.state.qa_service = _service(db_uri, tmp_path, repo, reviewer=reviewer)

    async with _serve(app) as client:
        first = await _wait_run(
            client,
            (
                await _post_trusted_webhook(
                    client,
                    base_sha=base,
                    head_sha=head1,
                    delivery="rerun-1",
                    updated_at="2026-01-02T10:00:00Z",
                )
            )["id"],
        )
        assert first["verdict"] == "failed"
        assert first["approved"] is False
        assert first["findings"][0]["status"] == "open"
        assert first["findings"][0]["first_seen_run_id"] == first["id"]

        second = await _wait_run(
            client,
            (
                await _post_trusted_webhook(
                    client,
                    base_sha=base,
                    head_sha=head2,
                    delivery="rerun-2",
                    updated_at="2026-01-02T11:00:00Z",
                )
            )["id"],
        )
        stale_first = await _wait_run(client, first["id"])
        assert stale_first["stale"] is True
        assert stale_first["verdict"] == "stale"
        assert stale_first["approved"] is False
        assert stale_first["approved_head_sha"] is None
        assert stale_first["stale_reason"] == f"superseded_by:{base[:12]}..{head2}"

        assert second["previous_run_id"] == first["id"]
        assert second["verdict"] == "passed"
        assert second["approved"] is True
        assert second["approved_head_sha"] == head2
        assert second["approved_base_sha"] == base
        checks = {check["id"]: check for check in second["checks"]}
        assert checks["unit"]["reused"] is False
        assert checks["unit"]["log_tail"].strip() == "v2"
        assert checks["docs"]["reused"] is True
        assert checks["docs"]["reused_from_run_id"] == first["id"]
        resolved = second["findings"][0]
        assert resolved["status"] == "resolved"
        assert resolved["first_seen_run_id"] == first["id"]
        assert resolved["resolved_in_run_id"] == second["id"]
        assert resolved["verified_head_sha"] == head2


async def test_changed_base_creates_new_bound_report_and_does_not_reuse_old_results(
    app: FastAPI, db_uri: str, tmp_path: Path
) -> None:
    repo = _init_repo(tmp_path)
    config1 = _config(
        [
            {"id": "unit", "command": _python_check("print('base1')"), "paths": ["src/**"]},
            {"id": "docs", "command": _python_check("print('docs1')"), "paths": ["docs/**"]},
        ]
    )
    config2 = _config(
        [
            {"id": "unit", "command": _python_check("print('base2')"), "paths": ["src/**"]},
            {"id": "docs", "command": _python_check("print('docs2')"), "paths": ["docs/**"]},
        ]
    )
    base1 = _commit(
        repo,
        {".omnigent/qa.json": config1, "src/app.txt": "base1\n", "docs/readme.md": "docs\n"},
        "base1",
    )
    base2 = _commit(
        repo,
        {".omnigent/qa.json": config2, "src/app.txt": "base2\n"},
        "base2",
    )
    head = _commit(repo, {"src/app.txt": "head\n"}, "head")
    finding = {
        "file": "src/app.txt",
        "line": 1,
        "severity": "high",
        "reproduction": "Run the unit check.",
    }
    reviewer = _FakeReviewer(
        findings_for=lambda request: [finding] if request.base_sha == base1 else []
    )
    app.state.qa_service = _service(db_uri, tmp_path, repo, reviewer=reviewer)

    async with _serve(app) as client:
        first = await _wait_run(
            client,
            (
                await _post_trusted_webhook(
                    client,
                    base_sha=base1,
                    head_sha=head,
                    delivery="base-1",
                    updated_at="2026-01-02T10:00:00Z",
                )
            )["id"],
        )
        assert first["base_sha"] == base1
        assert first["verdict"] == "failed"
        assert first["findings"][0]["status"] == "open"

        second = await _wait_run(
            client,
            (
                await _post_trusted_webhook(
                    client,
                    base_sha=base2,
                    head_sha=head,
                    delivery="base-2",
                    updated_at="2026-01-02T11:00:00Z",
                )
            )["id"],
        )
        assert second["id"] != first["id"]
        assert second["base_sha"] == base2 and second["head_sha"] == head
        assert second["config_digest"] != first["config_digest"]
        checks = {check["id"]: check for check in second["checks"]}
        assert checks["unit"]["reused"] is False
        assert checks["unit"]["log_tail"].strip() == "base2"
        assert checks["docs"]["reused"] is False
        assert checks["docs"]["log_tail"].strip() == "docs2"
        assert second["verdict"] == "passed"
        assert second["approved"] is True
        assert second["approved_base_sha"] == base2
        assert second["findings"] == []
        stale_first = await _wait_run(client, first["id"])
        assert stale_first["stale"] is True
        assert stale_first["verdict"] == "stale"
        assert stale_first["approved"] is False


async def test_delayed_older_webhook_does_not_supersede_current_report(
    app: FastAPI, db_uri: str, tmp_path: Path
) -> None:
    repo = _init_repo(tmp_path)
    config = _config(
        [{"id": "unit", "command": _python_check("print('ok')"), "paths": ["src/**"]}]
    )
    base = _commit(repo, {".omnigent/qa.json": config, "src/app.txt": "base\n"}, "base")
    head1 = _commit(repo, {"src/app.txt": "v1\n"}, "head 1")
    head2 = _commit(repo, {"src/app.txt": "v2\n"}, "head 2")
    reviewer = _FakeReviewer()
    secret = "test-webhook-secret"
    app.state.qa_service = _service(
        db_uri, tmp_path, repo, reviewer=reviewer, webhook_secret=secret
    )

    async with _serve(app) as client:
        newer_body = _webhook_body(
            base_sha=base, head_sha=head2, updated_at="2026-01-02T10:00:00Z"
        )
        newer_response = await client.post(
            "/v1/qa/events/github",
            content=newer_body,
            headers=_webhook_headers(secret, newer_body, delivery="newer"),
        )
        assert newer_response.status_code == 202, newer_response.text
        newer_id = newer_response.json()["id"]
        newer = await _wait_run(client, newer_id)
        assert newer["approved"] is True
        assert newer["approved_head_sha"] == head2
        assert len(reviewer.calls) == 1

        older_body = _webhook_body(
            base_sha=base,
            head_sha=head1,
            updated_at="2026-01-02T09:00:00Z",
            action="opened",
        )
        older_response = await client.post(
            "/v1/qa/events/github",
            content=older_body,
            headers=_webhook_headers(secret, older_body, delivery="older"),
        )
        assert older_response.status_code == 202, older_response.text
        older = older_response.json()
        assert older["id"] != newer_id
        assert older["status"] == "completed"
        assert older["stale"] is True
        assert older["verdict"] == "stale"
        assert older["approved"] is False
        assert older["blocked_reason"] == "outdated_event"
        assert older["stale_reason"] == f"outdated_event_for:{head2}"

        current = await _wait_run(client, newer_id)
        assert current["stale"] is False
        assert current["approved"] is True
        assert current["approved_head_sha"] == head2
        assert len(reviewer.calls) == 1


async def test_cross_owner_dedupe_stale_reuse_and_reads_are_isolated(
    app: FastAPI, db_uri: str, tmp_path: Path
) -> None:
    repo = _init_repo(tmp_path)
    config = _config(
        [
            {
                "id": "unit",
                "command": _python_check("print('ok')"),
                "paths": ["web/**"],
            }
        ],
        ui={"paths": ["web/**"]},
    )
    base = _commit(
        repo,
        {".omnigent/qa.json": config, "web/page.html": "<p>ok</p>\n"},
        "base",
    )
    head1 = _commit(repo, {"web/page.html": "<p>one</p>\n"}, "head 1")
    head2 = _commit(repo, {"web/page.html": "<p>two</p>\n"}, "head 2")
    reviewer = _FakeReviewer()
    service = _service(
        db_uri,
        tmp_path,
        repo,
        reviewer=reviewer,
        capturer=_FakeCapturer(),
        isolated_executor=_FakeIsolatedExecutor(),
    )
    app.state.qa_service = service

    async with _serve(app) as client:
        alice = await _wait_run(
            client,
            (
                await _post_trusted_webhook(
                    client, base_sha=base, head_sha=head1, delivery="alice-1"
                )
            )["id"],
        )
        assert alice["approved"] is True

        bob = await _wait_run(
            client,
            (
                await _post_manual(
                    client,
                    base_sha=base,
                    head_sha=head1,
                    headers=_headers(BOB),
                )
            )["id"],
            headers=_headers(BOB),
        )
        assert bob["id"] != alice["id"]
        assert bob["trusted"] is False
        assert bob["approved"] is False
        assert all(not check["reused"] for check in bob["checks"])

        assert (
            await client.get(f"/v1/qa/runs/{alice['id']}", headers=_headers(BOB))
        ).status_code == 404
        assert (
            await client.get(
                f"/v1/qa/runs/{alice['id']}/artifacts/after-desktop",
                headers=_headers(BOB),
            )
        ).status_code == 404
        assert [
            item["id"]
            for item in (await client.get("/v1/qa/runs", headers=_headers(BOB))).json()["data"]
        ] == [bob["id"]]
        assert [
            item["id"]
            for item in (await client.get("/v1/qa/runs", headers=_headers(ALICE))).json()["data"]
        ] == [alice["id"]]

        bob_next = await _wait_run(
            client,
            (
                await _post_manual(
                    client,
                    base_sha=base,
                    head_sha=head2,
                    headers=_headers(BOB),
                )
            )["id"],
            headers=_headers(BOB),
        )
        assert bob_next["stale"] is False
        alice_current = await _wait_run(client, alice["id"])
        assert alice_current["stale"] is False
        assert alice_current["approved"] is True
        bob_stale = await _wait_run(client, bob["id"], headers=_headers(BOB))
        assert bob_stale["stale"] is True

        alice_next = await _wait_run(
            client,
            (
                await _post_trusted_webhook(
                    client, base_sha=base, head_sha=head2, delivery="alice-2"
                )
            )["id"],
        )
        assert alice_next["approved"] is True
        alice_stale = await _wait_run(client, alice["id"])
        assert alice_stale["stale"] is True
        bob_still_current = await _wait_run(client, bob_next["id"], headers=_headers(BOB))
        assert bob_still_current["stale"] is False
        assert (
            await client.get(
                f"/v1/qa/runs/{bob['id']}",
                headers=_headers(ALICE),
            )
        ).status_code == 404

        # An untrusted manual request for an older revision cannot replace the
        # owner's current trusted report.
        old_manual = await _wait_run(
            client,
            (await _post_manual(client, base_sha=base, head_sha=head1))["id"],
        )
        assert old_manual["stale"] is True
        assert old_manual["blocked_reason"] == "outdated_event"
        alice_still = await _wait_run(client, alice_next["id"])
        assert alice_still["stale"] is False
        assert alice_still["approved"] is True
        assert alice_still["approved_head_sha"] == head2


async def test_push_mid_run_marks_the_older_report_stale_and_unapprovable(
    app: FastAPI, db_uri: str, tmp_path: Path
) -> None:
    repo = _init_repo(tmp_path)
    marker = tmp_path / "check-started"
    gate = tmp_path / "check-release"
    wait_script = "\n".join(
        [
            "import pathlib, sys, time",
            "marker, gate = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])",
            "content = pathlib.Path('src/app.txt').read_text()",
            "if 'v1' in content:",
            "    marker.write_text('started')",
            "    while not gate.exists():",
            "        time.sleep(0.02)",
            "print('ok')",
        ]
    )
    config = _config(
        [
            {
                "id": "slow",
                "command": _python_check(wait_script, str(marker), str(gate)),
                "paths": ["src/**"],
            }
        ]
    )
    base = _commit(repo, {".omnigent/qa.json": config, "src/app.txt": "base\n"}, "base")
    head1 = _commit(repo, {"src/app.txt": "v1\n"}, "head 1")
    head2 = _commit(repo, {"src/app.txt": "v2\n"}, "head 2")
    app.state.qa_service = _service(db_uri, tmp_path, repo)

    async with _serve(app) as client:
        first_id = (
            await _post_trusted_webhook(
                client,
                base_sha=base,
                head_sha=head1,
                delivery="push-1",
                updated_at="2026-01-02T10:00:00Z",
            )
        )["id"]
        deadline = time.monotonic() + 15
        while not marker.exists():
            assert time.monotonic() < deadline, "first check never started"
            await asyncio.sleep(0.02)
        second_id = (
            await _post_trusted_webhook(
                client,
                base_sha=base,
                head_sha=head2,
                delivery="push-2",
                updated_at="2026-01-02T11:00:00Z",
            )
        )["id"]
        second = await _wait_run(client, second_id)
        assert second["verdict"] == "passed"
        assert second["approved_head_sha"] == head2

        gate.write_text("go")
        first = await _wait_run(client, first_id)
        assert first["stale"] is True
        assert first["verdict"] == "stale"
        assert first["approved"] is False
        assert first["approved_head_sha"] is None
        assert first["stale_reason"] == f"superseded_by:{base[:12]}..{head2}"
        assert first["head_sha"] == head1
        assert first["approved_head_sha"] != head2


async def test_verified_github_webhook_triggers_and_deduplicates_events(
    app: FastAPI, db_uri: str, tmp_path: Path
) -> None:
    repo = _init_repo(tmp_path)
    config = _config(
        [{"id": "unit", "command": _python_check("print('ok')"), "paths": ["src/**"]}]
    )
    base = _commit(repo, {".omnigent/qa.json": config, "src/app.txt": "v1\n"}, "base")
    head = _commit(repo, {"src/app.txt": "v2\n"}, "head")
    reviewer = _FakeReviewer()
    secret = "test-webhook-secret"
    app.state.qa_service = _service(
        db_uri, tmp_path, repo, reviewer=reviewer, webhook_secret=secret
    )
    body = _webhook_body(base_sha=base, head_sha=head, updated_at="2026-01-02T10:00:00Z")
    headers = _webhook_headers(secret, body, delivery="delivery-1")

    async with _serve(app) as client:
        forged = await client.post(
            "/v1/qa/events/github",
            content=body,
            headers={**headers, "X-Hub-Signature-256": "sha256=" + "0" * 64},
        )
        assert forged.status_code == 401

        accepted = await client.post("/v1/qa/events/github", content=body, headers=headers)
        assert accepted.status_code == 202, accepted.text
        run_id = accepted.json()["id"]
        run = await _wait_run(client, run_id)
        assert run["trigger"] == "github_event"
        assert run["event_id"] == "delivery-1"
        assert run["pr_updated_at"] is not None
        assert run["approved"] is True
        assert run["approved_head_sha"] == head

        repeated = await client.post("/v1/qa/events/github", content=body, headers=headers)
        assert repeated.status_code == 202
        assert repeated.json()["id"] == run_id
        assert len(reviewer.calls) == 1

        fork_head = _commit(repo, {"src/app.txt": "fork\n"}, "fork head")
        fork_body = _webhook_body(
            base_sha=base,
            head_sha=fork_head,
            number=12,
            updated_at="2026-01-02T11:00:00Z",
            action="opened",
            head_repo="attacker/fork",
            fork=True,
        )
        fork_response = await client.post(
            "/v1/qa/events/github",
            content=fork_body,
            headers=_webhook_headers(secret, fork_body, delivery="delivery-2"),
        )
        assert fork_response.status_code == 202, fork_response.text
        fork_run = await _wait_run(client, fork_response.json()["id"])
        assert fork_run["trusted"] is False
        assert fork_run["fork_repository"] == "attacker/fork"
        assert fork_run["approved"] is False
        assert fork_run["verdict"] == "infrastructure_error"
        assert fork_run["blocked_reason"] == "isolated_executor_unavailable"

        # A same-repo webhook for a repository outside admin trust is untrusted.
        untrusted_body = json.dumps(
            {
                "action": "opened",
                "number": 13,
                "repository": {"full_name": "example/untrusted"},
                "pull_request": {
                    "base": {"sha": base},
                    "head": {
                        "sha": fork_head,
                        "repo": {"full_name": "example/untrusted", "fork": False},
                    },
                    "updated_at": "2026-01-02T12:00:00Z",
                },
            }
        ).encode("utf-8")
        untrusted_response = await client.post(
            "/v1/qa/events/github",
            content=untrusted_body,
            headers=_webhook_headers(secret, untrusted_body, delivery="delivery-3"),
        )
        assert untrusted_response.status_code == 202, untrusted_response.text
        # Not in the checkout source mapping, so the untrusted run fails closed
        # before execution instead of running anything.
        untrusted_run = await _wait_run(client, untrusted_response.json()["id"])
        assert untrusted_run["trusted"] is False
        assert untrusted_run["approved"] is False

        app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "-engineering_qa"})
        disabled = await client.post("/v1/qa/events/github", content=body, headers=headers)
        assert disabled.status_code == 404
        assert "Engineering QA is disabled" in disabled.text


async def test_engineering_qa_is_default_off(db_uri: str, tmp_path: Path) -> None:
    app = _build_app(db_uri, tmp_path, feature_on=False)
    async with _serve(app) as client:
        response = await client.post(
            "/v1/qa/runs",
            json={
                "repository": REPOSITORY,
                "base_sha": "0" * 40,
                "head_sha": "1" * 40,
            },
            headers=_headers(),
        )
        assert response.status_code == 404
        assert "Engineering QA is disabled" in response.text
        assert getattr(app.state, "qa_service", None) is None
