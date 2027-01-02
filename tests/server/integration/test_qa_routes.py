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

from omnigent.qa.checkout import GitCheckoutPreparer
from omnigent.qa.engine import QaService
from omnigent.qa.evidence import CapturedEvidence
from omnigent.qa.review import ReviewOutcome, ReviewRequest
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


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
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


class _FakeReviewer:
    def __init__(
        self,
        findings_by_head: dict[str, list[dict[str, Any]]] | None = None,
        *,
        default: list[dict[str, Any]] | None = None,
    ) -> None:
        self.findings_by_head = findings_by_head or {}
        self.default = default or []
        self.calls: list[ReviewRequest] = []

    def review(self, request: ReviewRequest) -> ReviewOutcome:
        self.calls.append(request)
        findings = self.findings_by_head.get(request.head_sha, self.default)
        return ReviewOutcome(
            status="completed",
            findings=tuple(
                # QaFindingInput-compatible attribute objects.
                type(
                    "Finding",
                    (),
                    {
                        "file": entry["file"],
                        "line": entry["line"],
                        "severity": entry["severity"],
                        "reproduction": entry["reproduction"],
                        "summary": entry.get("summary"),
                    },
                )()
                for entry in findings
            ),
            duration_ms=7,
        )


class _FakeCapturer:
    def __init__(self, factory: Callable[[Any], bytes] | None = None) -> None:
        self.factory = factory or _png_with_text
        self.calls: list[tuple[str, str, int, int]] = []

    def capture(self, context: Any) -> CapturedEvidence:
        self.calls.append(
            (context.side, context.viewport.name, context.viewport.width, context.viewport.height)
        )
        return CapturedEvidence(
            media_type="image/png",
            data=self.factory(context),
            label=f"{context.side}-{context.viewport.name}",
        )


def _png_with_text(context: Any) -> bytes:
    def chunk(chunk_type: bytes, data: bytes) -> bytes:
        body = chunk_type + data
        return (
            struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
        )

    secret = f"token=ghp_{'a' * 20} email={ALICE} side={context.side}"
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"tEXt", b"Comment\x00" + secret.encode())
        + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00"))
        + chunk(b"IEND", b"")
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
    webhook_secret: str | None = None,
    webhook_owner: str | None = ALICE,
) -> QaService:
    return QaService(
        store=QaStore(db_uri),
        artifact_store=LocalArtifactStore(str(tmp_path / "qa-artifacts")),
        reviewer=reviewer if reviewer is not None else _FakeReviewer(),
        capturer=capturer,
        checkout=GitCheckoutPreparer(
            sources={REPOSITORY: repo},
            work_root=tmp_path / "qa-work",
        ),
        webhook_secret=webhook_secret,
        webhook_owner=webhook_owner,
    )


async def _post_manual(
    client: httpx.AsyncClient,
    *,
    base_sha: str,
    head_sha: str,
    is_fork: bool = False,
    fork_repository: str | None = None,
    pr_number: int = 7,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "repository": REPOSITORY,
        "pull_request_number": pr_number,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "is_fork": is_fork,
    }
    if fork_repository is not None:
        body["fork_repository"] = fork_repository
    response = await client.post("/v1/qa/runs", json=body, headers=headers or _headers())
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
    base = _commit(
        repo,
        {".omnigent/qa.json": config, "src/app.txt": "v1\n"},
        "base",
    )
    head = _commit(repo, {"src/app.txt": "v2\n"}, "head")
    reviewer = _FakeReviewer()
    app.state.qa_service = _service(db_uri, tmp_path, repo, reviewer=reviewer)

    async with _serve(app) as client:
        created = await _post_manual(client, base_sha=base, head_sha=head)
        run_id = created["id"]
        run = await _wait_run(client, run_id)

        assert run["status"] == "completed"
        assert run["verdict"] == "passed"
        assert run["approved"] is True
        assert run["approved_head_sha"] == head
        assert run["stale"] is False
        assert run["trusted"] is True
        assert run["repository"] == REPOSITORY
        assert run["base_sha"] == base and run["head_sha"] == head
        assert run["check_config"]["checks"][0]["id"] == "unit"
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
        stored = QaStore(db_uri).get_internal(run_id)
        assert stored is not None
        assert (stored.repository, stored.base_sha, stored.head_sha) == (REPOSITORY, base, head)
        assert stored.check_config is not None
        assert stored.check_config["checks"][0]["id"] == "unit"

        # Repeated manual request for the same SHA returns the same report.
        repeated = await _post_manual(client, base_sha=base, head_sha=head)
        assert repeated["id"] == run_id
        assert len(reviewer.calls) == 1

        listed = await client.get("/v1/qa/runs", headers=_headers())
        assert listed.status_code == 200
        assert [item["id"] for item in listed.json()["data"]] == [run_id]
        assert listed.json()["has_more"] is False
        other = await client.get(f"/v1/qa/runs/{run_id}", headers=_headers(BOB))
        assert other.status_code == 404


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
            (await _post_manual(client, base_sha=base, head_sha=head))["id"],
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
            (await _post_manual(client, base_sha=base, head_sha=head))["id"],
        )
        assert run["verdict"] == "infrastructure_error"
        assert run["approved"] is False
        assert run["blocked_reason"] == "check_infrastructure_error"
        assert run["checks"][0]["outcome"] == "infrastructure_error"
        assert run["checks"][0]["exit_code"] is None


async def test_ui_regression_captures_redacted_before_after_evidence_at_both_sizes(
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
            (await _post_manual(client, base_sha=base, head_sha=head))["id"],
        )
        assert run["ui_changed"] is True
        assert run["verdict"] == "failed"
        assert run["approved"] is False
        assert run["checks"][0]["outcome"] == "failed"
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
        assert all(entry["status"] == "captured" and entry["redacted"] for entry in evidence)
        assert all("ghp_" not in json.dumps(entry) for entry in evidence)
        artifact = await client.get(
            f"/v1/qa/runs/{run['id']}/artifacts/after-desktop", headers=_headers()
        )
        assert artifact.status_code == 200
        assert artifact.headers["content-type"] == "image/png"
        assert artifact.content.startswith(b"\x89PNG\r\n\x1a\n")
        assert b"ghp_" not in artifact.content
        assert ALICE.encode() not in artifact.content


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
    app.state.qa_service = _service(db_uri, tmp_path, repo)

    async with _serve(app) as client:
        run = await _wait_run(
            client,
            (
                await _post_manual(
                    client,
                    base_sha=base,
                    head_sha=head,
                    is_fork=True,
                    fork_repository="attacker/fork",
                )
            )["id"],
        )
        assert run["trusted"] is False
        assert run["fork_repository"] == "attacker/fork"
        assert run["verdict"] == "passed"
        assert run["approved"] is False
        assert run["approved_head_sha"] is None
        assert run["blocked_reason"] == "untrusted_source"
        checks = {check["id"]: check for check in run["checks"]}
        assert checks["safe"]["outcome"] == "passed"
        assert checks["privileged"]["outcome"] == "skipped"
        assert checks["privileged"]["skipped_reason"] == "untrusted_fork"
        assert not marker.exists()
        rendered = json.dumps(run)
        for value in secrets.values():
            assert value not in rendered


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
            (await _post_manual(client, base_sha=base, head_sha=head1))["id"],
        )
        assert first["verdict"] == "failed"
        assert first["approved"] is False
        assert first["findings"][0]["status"] == "open"
        assert first["findings"][0]["first_seen_run_id"] == first["id"]

        second = await _wait_run(
            client,
            (await _post_manual(client, base_sha=base, head_sha=head2))["id"],
        )
        stale_first = await _wait_run(client, first["id"])
        assert stale_first["stale"] is True
        assert stale_first["verdict"] == "stale"
        assert stale_first["approved"] is False
        assert stale_first["approved_head_sha"] is None
        assert stale_first["stale_reason"] == f"superseded_by:{head2}"

        assert second["previous_run_id"] == first["id"]
        assert second["verdict"] == "passed"
        assert second["approved"] is True
        assert second["approved_head_sha"] == head2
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
        first_id = (await _post_manual(client, base_sha=base, head_sha=head1))["id"]
        deadline = time.monotonic() + 15
        while not marker.exists():
            assert time.monotonic() < deadline, "first check never started"
            await asyncio.sleep(0.02)
        second_id = (await _post_manual(client, base_sha=base, head_sha=head2))["id"]
        second = await _wait_run(client, second_id)
        assert second["verdict"] == "passed"
        assert second["approved_head_sha"] == head2

        gate.write_text("go")
        first = await _wait_run(client, first_id)
        assert first["stale"] is True
        assert first["verdict"] == "stale"
        assert first["approved"] is False
        assert first["approved_head_sha"] is None
        assert first["stale_reason"] == f"superseded_by:{head2}"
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
    payload = {
        "action": "synchronize",
        "number": 11,
        "repository": {"full_name": REPOSITORY},
        "pull_request": {
            "base": {"sha": base},
            "head": {
                "sha": head,
                "repo": {"full_name": REPOSITORY, "fork": False},
            },
        },
    }
    body = json.dumps(payload).encode("utf-8")
    signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "X-GitHub-Event": "pull_request",
        "X-GitHub-Delivery": "delivery-1",
        "X-Hub-Signature-256": signature,
    }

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
        assert run["approved"] is True
        assert run["approved_head_sha"] == head

        repeated = await client.post("/v1/qa/events/github", content=body, headers=headers)
        assert repeated.status_code == 202
        assert repeated.json()["id"] == run_id
        assert len(reviewer.calls) == 1

        fork_head = _commit(repo, {"src/app.txt": "fork\n"}, "fork head")
        fork_payload = {
            "action": "opened",
            "number": 12,
            "repository": {"full_name": REPOSITORY},
            "pull_request": {
                "base": {"sha": base},
                "head": {
                    "sha": fork_head,
                    "repo": {"full_name": "attacker/fork", "fork": True},
                },
            },
        }
        fork_body = json.dumps(fork_payload).encode("utf-8")
        fork_headers = {
            "Content-Type": "application/json",
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "delivery-2",
            "X-Hub-Signature-256": "sha256="
            + hmac.new(secret.encode(), fork_body, hashlib.sha256).hexdigest(),
        }
        fork_response = await client.post(
            "/v1/qa/events/github", content=fork_body, headers=fork_headers
        )
        assert fork_response.status_code == 202, fork_response.text
        fork_run = await _wait_run(client, fork_response.json()["id"])
        assert fork_run["trusted"] is False
        assert fork_run["fork_repository"] == "attacker/fork"
        assert fork_run["approved"] is False
        assert fork_run["blocked_reason"] == "untrusted_source"

        # An earlier build without live flag checks returns 404 when QA is off.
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
