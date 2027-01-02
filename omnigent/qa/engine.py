"""Orchestrate isolated QA runs: checks, review, evidence and staleness."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from omnigent.db import compression
from omnigent.db.db_models import QA_MAX_STORED_BYTES
from omnigent.entities.qa import (
    InvalidQaConfigError,
    InvalidQaFindingError,
    QaCheckConfig,
    QaConfig,
    QaFindingInput,
    parse_qa_config,
    parse_qa_findings,
    qa_config_digest,
    qa_paths_match_any,
)
from omnigent.qa.checkout import CheckoutError, CheckoutPreparer, GitCheckoutPreparer, QaCheckout
from omnigent.qa.checks import CommandRunner, SubprocessCommandRunner
from omnigent.qa.environment import (
    CommandExecutor,
    WrappedIsolatedExecutor,
    isolated_env,
)
from omnigent.qa.evidence import (
    CaptureContext,
    CommandEvidenceCapturer,
    EvidenceCapturer,
    EvidenceMasker,
)
from omnigent.qa.redaction import redact_private_text, sanitize_evidence_bytes
from omnigent.qa.review import Reviewer, ReviewOutcome, ReviewRequest, SubprocessReviewer
from omnigent.qa.trust import QaTrustPolicy
from omnigent.stores.artifact_store import ArtifactStore
from omnigent.stores.qa_store import QaStore

_logger = logging.getLogger(__name__)

_MAX_CONFIG_FILE_BYTES = 64 * 1024
_MAX_LOG_TAIL_CHARS = 1500


class _QaSetupError(Exception):
    """Checkout, configuration or internal setup failed before code checks."""


@dataclass(frozen=True)
class QaExecutionResult:
    """Internal verdict and report returned by the QA worker."""

    verdict: str
    approved: bool
    report: dict[str, Any]


class QaService:
    """Run isolated QA reports and manage their background tasks."""

    def __init__(
        self,
        *,
        store: QaStore,
        artifact_store: ArtifactStore,
        reviewer: Reviewer | None = None,
        capturer: EvidenceCapturer | None = None,
        checkout: CheckoutPreparer | None = None,
        command_runner: CommandRunner | None = None,
        trust_policy: QaTrustPolicy | None = None,
        isolated_executor: CommandExecutor | None = None,
        evidence_masker: EvidenceMasker | None = None,
        webhook_secret: str | None = None,
        webhook_owner: str | None = None,
        work_root: Path | None = None,
    ) -> None:
        self.store = store
        self.artifact_store = artifact_store
        self.reviewer = reviewer
        self.capturer = capturer
        self.checkout = checkout or GitCheckoutPreparer(work_root=work_root)
        self.command_runner = command_runner or SubprocessCommandRunner()
        self.trust_policy = trust_policy or QaTrustPolicy()
        self.isolated_executor = isolated_executor
        self.evidence_masker = evidence_masker
        self._webhook_secret = webhook_secret
        self.webhook_owner = webhook_owner
        self._tasks: set[asyncio.Task[None]] = set()

    @classmethod
    def from_environment(cls, storage_location: str, artifact_store: ArtifactStore) -> QaService:
        """Build the default local service from admin environment configuration."""
        work_root_raw = os.environ.get("OMNIGENT_QA_WORK_ROOT", "").strip()
        return cls(
            store=QaStore(storage_location),
            artifact_store=artifact_store,
            reviewer=SubprocessReviewer.from_env(os.environ.get("OMNIGENT_QA_REVIEW_COMMAND")),
            capturer=CommandEvidenceCapturer.from_env(
                os.environ.get("OMNIGENT_QA_CAPTURE_COMMAND")
            ),
            trust_policy=QaTrustPolicy.from_env(
                os.environ.get("OMNIGENT_QA_TRUSTED_REPOSITORIES")
            ),
            isolated_executor=WrappedIsolatedExecutor.from_env(
                os.environ.get("OMNIGENT_QA_ISOLATED_EXECUTOR_COMMAND")
            ),
            webhook_secret=os.environ.get("OMNIGENT_QA_GITHUB_WEBHOOK_SECRET") or None,
            webhook_owner=os.environ.get("OMNIGENT_QA_EVENT_OWNER") or None,
            work_root=Path(work_root_raw) if work_root_raw else None,
        )

    @property
    def webhook_secret(self) -> str | None:
        """The GitHub webhook signing secret, read live when not injected."""
        if self._webhook_secret is not None:
            return self._webhook_secret
        return os.environ.get("OMNIGENT_QA_GITHUB_WEBHOOK_SECRET") or None

    async def submit_run(
        self,
        *,
        user_id: str | None,
        repository: str,
        pull_request_number: int | None,
        base_sha: str,
        head_sha: str,
        trigger: str,
        event_id: str | None,
        trusted: bool,
        fork_repository: str | None,
        pr_updated_at: int | None = None,
    ) -> tuple[Any, bool]:
        """Create or deduplicate one owner's run and schedule it when new."""
        run, created, _previous = await asyncio.to_thread(
            self.store.create_or_get,
            user_id=user_id,
            repository=repository,
            pull_request_number=pull_request_number,
            base_sha=base_sha,
            head_sha=head_sha,
            trigger=trigger,
            event_id=event_id,
            trusted=trusted,
            fork_repository=fork_repository,
            pr_updated_at=pr_updated_at,
        )
        if created:
            self._schedule(run.id, run.user_id)
        return run, created

    def _schedule(self, run_id: str, user_id: str) -> None:
        task = asyncio.create_task(self._execute_async(run_id, user_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _execute_async(self, run_id: str, user_id: str) -> None:
        try:
            await asyncio.to_thread(self.execute_run, run_id, user_id)
        except Exception:
            _logger.exception("QA run %s worker failed", run_id)

    def execute_run(self, run_id: str, user_id: str) -> None:
        """Execute one owner-scoped queued run and publish its report."""
        run = self.store.get_internal(run_id, user_id=user_id)
        if run is None:
            return

        def finish(report: dict[str, Any], verdict: str, approved: bool) -> None:
            fitted, fits = _fit_report(report)
            if not fits:
                verdict = "infrastructure_error"
                approved = False
                fitted["blocked_reason"] = "report_too_large"
            self.store.complete(
                run_id,
                user_id=user_id,
                report=fitted,
                verdict=verdict,
                approved=approved,
            )

        if run.stale:
            finish(
                _empty_report(blocked_reason="stale", error="superseded before execution"),
                "stale",
                False,
            )
            return
        if not run.trusted and self.isolated_executor is None:
            finish(
                _empty_report(
                    blocked_reason="isolated_executor_unavailable",
                    error="untrusted code requires an isolated executor",
                ),
                "infrastructure_error",
                False,
            )
            return
        running = self.store.mark_running(run_id, user_id=user_id)
        if running is None:
            return
        if running.stale:
            finish(
                _empty_report(blocked_reason="stale", error="superseded before execution"),
                "stale",
                False,
            )
            return
        checkout: QaCheckout | None = None
        try:
            checkout = self.checkout.prepare(
                run.repository, run.base_sha, run.head_sha, trusted=run.trusted
            )
            config = self._load_config(checkout)
            config_dict = config.to_dict()
            config_digest = qa_config_digest(config)
            self.store.set_check_config(
                run_id,
                config_dict,
                config_digest,
                user_id=user_id,
            )
            previous = (
                self.store.get_internal(run.previous_run_id, user_id=user_id)
                if run.previous_run_id is not None
                else None
            )
            previous_report = (
                previous.report
                if previous is not None
                and previous.status == "completed"
                and previous.report is not None
                else None
            )
            can_reuse = (
                previous is not None
                and previous_report is not None
                and previous.base_sha == run.base_sha
                and previous.config_digest == config_digest
                and previous.trusted == run.trusted
            )
            changed_between = (
                checkout.changed_files_between(previous.head_sha, run.head_sha)
                if can_reuse and previous is not None
                else None
            )
            checks = self._run_checks(
                run,
                config,
                checkout,
                previous if can_reuse else None,
                previous_report if can_reuse else None,
                changed_between,
            )
            findings, review = self._run_review(
                run,
                checkout,
                previous if can_reuse else None,
                previous_report if can_reuse else None,
            )
            evidence, evidence_error, ui_changed = self._capture_evidence(run, config, checkout)
            verdict, approved, blocked_reason = _verdict(
                run, checks, findings, review, evidence_error
            )
            report = {
                "base_sha": run.base_sha,
                "head_sha": run.head_sha,
                "trusted": run.trusted,
                "config_digest": config_digest,
                "changed_files": list(checkout.changed_files),
                "ui_changed": ui_changed,
                "evidence_available": evidence_error is None,
                "checks": checks,
                "findings": findings,
                "review": review,
                "evidence": evidence,
                "blocked_reason": blocked_reason,
                "error": None,
            }
            finish(report, verdict, approved)
        except (CheckoutError, InvalidQaConfigError, _QaSetupError) as exc:
            message = redact_private_text(str(exc))[:1000]
            finish(
                _empty_report(blocked_reason="setup_failed", error=message),
                "infrastructure_error",
                False,
            )
        except Exception as exc:
            _logger.exception("QA run %s failed", run_id)
            message = redact_private_text(f"{type(exc).__name__}: {exc}")[:1000]
            finish(
                _empty_report(blocked_reason="internal_error", error=message),
                "infrastructure_error",
                False,
            )
        finally:
            if checkout is not None:
                checkout.cleanup()

    def _load_config(self, checkout: QaCheckout) -> QaConfig:
        config_path = checkout.base_root / ".omnigent" / "qa.json"
        resolved = config_path.resolve()
        root = checkout.base_root.resolve()
        if not resolved.is_relative_to(root):
            raise _QaSetupError("project QA configuration escapes the base checkout")
        if not resolved.is_file():
            raise _QaSetupError("trusted base configuration .omnigent/qa.json is missing")
        if resolved.stat().st_size > _MAX_CONFIG_FILE_BYTES:
            raise _QaSetupError("project QA configuration is too large")
        try:
            raw = json.loads(resolved.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _QaSetupError(f"invalid .omnigent/qa.json: {exc}") from exc
        try:
            return parse_qa_config(raw)
        except InvalidQaConfigError as exc:
            raise _QaSetupError(f"invalid QA configuration: {exc}") from exc

    def _run_checks(
        self,
        run: Any,
        config: QaConfig,
        checkout: QaCheckout,
        previous: Any | None,
        previous_report: dict[str, Any] | None,
        changed_between: list[str] | None,
    ) -> list[dict[str, Any]]:
        previous_checks = {
            check.get("id"): check
            for check in ((previous_report or {}).get("checks") or [])
            if isinstance(check, dict) and isinstance(check.get("id"), str)
        }
        previous_configs = (
            {
                check.get("id"): check
                for check in ((previous.check_config or {}).get("checks") or [])
                if isinstance(check, dict) and isinstance(check.get("id"), str)
            }
            if previous is not None
            else {}
        )
        results: list[dict[str, Any]] = []
        for check in config.checks:
            if not run.trusted and check.requires_trust:
                results.append(
                    {
                        "id": check.id,
                        "name": check.name,
                        "outcome": "skipped",
                        "skipped_reason": "untrusted_fork",
                        "required": check.required,
                        "requires_trust": check.requires_trust,
                        "exit_code": None,
                        "duration_ms": 0,
                        "timed_out": False,
                        "log_tail": "",
                        "error": None,
                        "reused": False,
                        "reused_from_run_id": None,
                    }
                )
                continue
            if (
                previous is not None
                and previous_report is not None
                and changed_between is not None
                and previous.trusted == run.trusted
                and previous.base_sha == run.base_sha
                and previous_configs.get(check.id) == check.to_dict()
                and not qa_paths_match_any(check.paths, changed_between)
            ):
                previous_result = previous_checks.get(check.id)
                if previous_result is not None and previous_result.get("outcome") in (
                    "passed",
                    "failed",
                    "skipped",
                ):
                    reused = dict(previous_result)
                    reused.update(
                        {
                            "reused": True,
                            "reused_from_run_id": previous.id,
                            "required": check.required,
                            "requires_trust": check.requires_trust,
                            "name": check.name,
                        }
                    )
                    results.append(reused)
                    continue
            results.append(self._execute_check(run, check, checkout))
        return results

    def _execute_check(
        self, run: Any, check: QaCheckConfig, checkout: QaCheckout
    ) -> dict[str, Any]:
        scratch = (
            checkout.scratch_dir / f"{check.id}-{hashlib.sha256(run.id.encode()).hexdigest()[:8]}"
        )
        env = isolated_env(scratch / "home", scratch / "tmp", trusted=run.trusted)
        if not run.trusted:
            assert self.isolated_executor is not None
            result = self.isolated_executor.run(
                check.command,
                cwd=checkout.root,
                env=env,
                timeout_seconds=check.timeout_seconds,
            )
        else:
            result = self.command_runner.run(
                check.command,
                cwd=checkout.root,
                env=env,
                timeout_seconds=check.timeout_seconds,
            )
        raw_log = "\n".join(part for part in (result.stdout, result.stderr) if part)
        log_tail = redact_private_text(raw_log)[-_MAX_LOG_TAIL_CHARS:]
        error: str | None = None
        if result.spawn_error:
            outcome = "infrastructure_error"
            error = redact_private_text(result.spawn_error)[:1000]
        elif result.timed_out:
            outcome = "infrastructure_error"
            error = f"timed out after {check.timeout_seconds}s"
        elif result.exit_code == 0:
            outcome = "passed"
        elif result.exit_code is None:
            outcome = "infrastructure_error"
            error = "command produced no exit code"
        else:
            outcome = "failed"
        return {
            "id": check.id,
            "name": check.name,
            "outcome": outcome,
            "required": check.required,
            "requires_trust": check.requires_trust,
            "exit_code": result.exit_code,
            "duration_ms": result.duration_ms,
            "timed_out": result.timed_out,
            "log_tail": log_tail,
            "error": error,
            "reused": False,
            "reused_from_run_id": None,
        }

    def _run_review(
        self,
        run: Any,
        checkout: QaCheckout,
        previous: Any | None,
        previous_report: dict[str, Any] | None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        findings = _carry_findings(previous, previous_report)
        if self.reviewer is None:
            return findings, {
                "status": "not_configured",
                "duration_ms": None,
                "error": None,
            }
        reviewer = self.reviewer
        if not run.trusted and isinstance(reviewer, SubprocessReviewer):
            assert self.isolated_executor is not None
            reviewer = reviewer.with_executor(self.isolated_executor)
        request = ReviewRequest(
            repository=run.repository,
            base_sha=run.base_sha,
            head_sha=run.head_sha,
            diff=checkout.diff,
            changed_files=checkout.changed_files,
            trusted=run.trusted,
        )
        try:
            outcome = reviewer.review(request)
        except Exception as exc:  # noqa: BLE001 - injected reviewer failure becomes infra evidence
            outcome = ReviewOutcome(
                status="infrastructure_error",
                error=redact_private_text(f"reviewer failed: {exc}")[:1000],
            )
        if outcome.status != "completed":
            return findings, {
                "status": "infrastructure_error",
                "duration_ms": outcome.duration_ms,
                "error": redact_private_text(outcome.error or "reviewer failed")[:1000],
            }
        try:
            raw_findings = [
                {
                    "file": finding.file,
                    "line": finding.line,
                    "severity": finding.severity,
                    "reproduction": finding.reproduction,
                    "summary": finding.summary,
                }
                for finding in outcome.findings
            ]
            new_findings = parse_qa_findings(raw_findings)
        except (InvalidQaFindingError, AttributeError, TypeError) as exc:
            return findings, {
                "status": "infrastructure_error",
                "duration_ms": outcome.duration_ms,
                "error": redact_private_text(f"invalid review findings: {exc}")[:1000],
            }
        matched_indices: set[int] = set()
        for finding in new_findings:
            fingerprint = finding.fingerprint()
            match_index = next(
                (
                    index
                    for index, record in enumerate(findings)
                    if index not in matched_indices
                    and record.get("status") == "pending_verification"
                    and (
                        str(record.get("file", "")).lower(),
                        int(record.get("line", 0)),
                    )
                    == fingerprint
                ),
                None,
            )
            if match_index is None:
                findings.append(_finding_record(finding, run.id))
            else:
                matched_indices.add(match_index)
                record = findings[match_index]
                record.update(
                    {
                        "file": finding.file,
                        "line": finding.line,
                        "severity": finding.severity,
                        "reproduction": finding.reproduction,
                        "summary": finding.summary,
                        "status": "open",
                        "last_seen_run_id": run.id,
                    }
                )
        for record in findings:
            if record.get("status") == "pending_verification":
                record["status"] = "resolved"
                record["verified_head_sha"] = run.head_sha
                record["resolved_in_run_id"] = run.id
        return findings, {
            "status": "completed",
            "duration_ms": outcome.duration_ms,
            "error": None,
        }

    def _capture_evidence(
        self, run: Any, config: QaConfig, checkout: QaCheckout
    ) -> tuple[list[dict[str, Any]], str | None, bool]:
        ui_changed = qa_paths_match_any(config.ui.paths, checkout.changed_files)
        if not ui_changed:
            return [], None, False
        if self.capturer is None:
            return [], "UI evidence capturer is not configured", True
        capturer = self.capturer
        if not run.trusted and isinstance(capturer, CommandEvidenceCapturer):
            assert self.isolated_executor is not None
            capturer = capturer.with_executor(self.isolated_executor)
        entries: list[dict[str, Any]] = []
        error: str | None = None
        for side, checkout_root in (("before", checkout.base_root), ("after", checkout.root)):
            for viewport in config.ui.viewports:
                context = CaptureContext(
                    run_id=run.id,
                    repository=run.repository,
                    base_sha=run.base_sha,
                    head_sha=run.head_sha,
                    side=side,
                    viewport=viewport,
                    checkout_root=checkout_root,
                )
                artifact_id = f"{side}-{viewport.name}"
                base_entry = {
                    "id": artifact_id,
                    "side": side,
                    "viewport": viewport.name,
                    "width": viewport.width,
                    "height": viewport.height,
                }
                try:
                    captured = capturer.capture(context)
                    data = captured.data
                    media_type = captured.media_type
                    if not isinstance(data, bytes) or not data or not media_type:
                        raise RuntimeError("capturer returned empty evidence")
                    if self.evidence_masker is not None:
                        masked_data = self.evidence_masker.mask(data, media_type)
                        if not isinstance(masked_data, bytes) or not masked_data:
                            raise RuntimeError("evidence masker returned empty evidence")
                        data = masked_data
                        masked = True
                    elif getattr(captured, "masked", False) is True:
                        masked = True
                    else:
                        message = (
                            f"capture {side} {viewport.name} withheld: evidence was not "
                            "visibly masked by a trusted masker"
                        )
                        error = error or message
                        entries.append(
                            {
                                **base_entry,
                                "status": "unavailable",
                                "masked": False,
                                "redacted": False,
                                "error": message,
                            }
                        )
                        continue
                    sanitized, sanitize_changed = sanitize_evidence_bytes(data, media_type)
                    storage_key = f"qa/{run.id}/{artifact_id}"
                    self.artifact_store.put(storage_key, sanitized)
                    entry = {
                        **base_entry,
                        "media_type": media_type,
                        "byte_size": len(sanitized),
                        "sha256": hashlib.sha256(sanitized).hexdigest(),
                        "storage_key": storage_key,
                        "redacted": True,
                        "masked": masked,
                        "defense_in_depth_sanitized": bool(sanitize_changed),
                        "label": getattr(captured, "label", None),
                        "status": "captured",
                        "error": None,
                    }
                except Exception as exc:  # noqa: BLE001 - capture failures become infra evidence
                    message = redact_private_text(f"capture {side} {viewport.name} failed: {exc}")[
                        :1000
                    ]
                    error = error or message
                    entry = {
                        **base_entry,
                        "status": "unavailable",
                        "masked": False,
                        "redacted": False,
                        "error": message,
                    }
                entries.append(entry)
        return entries, error, True


def _finding_record(finding: QaFindingInput, run_id: str) -> dict[str, Any]:
    return {
        "file": finding.file,
        "line": finding.line,
        "severity": finding.severity,
        "reproduction": finding.reproduction,
        "summary": finding.summary,
        "status": "open",
        "first_seen_run_id": run_id,
        "last_seen_run_id": run_id,
        "carried_from_run_id": None,
        "verified_head_sha": None,
        "resolved_in_run_id": None,
    }


def _carry_findings(
    previous: Any | None, previous_report: dict[str, Any] | None
) -> list[dict[str, Any]]:
    if previous is None or previous_report is None:
        return []
    carried: list[dict[str, Any]] = []
    for raw in previous_report.get("findings") or []:
        if not isinstance(raw, dict):
            continue
        if raw.get("status") == "resolved":
            continue
        if not isinstance(raw.get("file"), str) or not isinstance(raw.get("line"), int):
            continue
        record = dict(raw)
        record.update(
            {
                "status": "pending_verification",
                "carried_from_run_id": previous.id,
                "verified_head_sha": None,
                "resolved_in_run_id": None,
            }
        )
        carried.append(record)
    return carried


def _verdict(
    run: Any,
    checks: list[dict[str, Any]],
    findings: list[dict[str, Any]],
    review: dict[str, Any],
    evidence_error: str | None,
) -> tuple[str, bool, str | None]:
    if any(check.get("outcome") == "failed" for check in checks):
        return "failed", False, "checks_failed"
    if any(check.get("outcome") == "infrastructure_error" for check in checks):
        return "infrastructure_error", False, "check_infrastructure_error"
    if evidence_error:
        return "infrastructure_error", False, "ui_evidence_unavailable"
    if review.get("status") == "infrastructure_error":
        return "infrastructure_error", False, "review_infrastructure_error"
    if any(finding.get("status") in ("open", "pending_verification") for finding in findings):
        return "failed", False, "review_findings"
    if not run.trusted:
        return "passed", False, "untrusted_source"
    if review.get("status") != "completed":
        return "passed", False, "review_unavailable"
    return "passed", True, None


def _empty_report(*, blocked_reason: str, error: str) -> dict[str, Any]:
    return {
        "changed_files": [],
        "ui_changed": False,
        "evidence_available": False,
        "checks": [],
        "findings": [],
        "review": {"status": "not_run", "duration_ms": None, "error": None},
        "evidence": [],
        "blocked_reason": blocked_reason,
        "error": error,
    }


def _report_size(report: dict[str, Any]) -> int:
    text = json.dumps(report, separators=(",", ":"), ensure_ascii=False)
    framed = compression.encode(text)
    assert framed is not None
    return len(framed) + 4


def _fit_report(report: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    limit = QA_MAX_STORED_BYTES - 16
    candidate = dict(report)
    for log_limit in (_MAX_LOG_TAIL_CHARS, 400, 120, 0):
        trimmed = dict(candidate)
        trimmed["checks"] = [
            {
                **check,
                "log_tail": str(check.get("log_tail", ""))[-log_limit:] if log_limit else "",
            }
            for check in candidate.get("checks", [])
        ]
        if _report_size(trimmed) <= limit:
            return trimmed, True
        candidate = trimmed
    compact = dict(candidate)
    compact["findings"] = [
        {
            **finding,
            "reproduction": str(finding.get("reproduction", ""))[:200],
            "summary": None,
        }
        for finding in candidate.get("findings", [])
    ]
    if _report_size(compact) <= limit:
        return compact, True
    return (
        {
            "changed_files": list(candidate.get("changed_files", []))[:100],
            "ui_changed": bool(candidate.get("ui_changed", False)),
            "evidence_available": False,
            "checks": [],
            "findings": [],
            "review": candidate.get("review"),
            "evidence": [],
            "blocked_reason": "report_too_large",
            "error": "QA report exceeded storage limits; logs and details were omitted.",
        },
        False,
    )
