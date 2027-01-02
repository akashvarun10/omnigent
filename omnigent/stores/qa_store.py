"""Persistent store of isolated engineering QA runs and reports."""

from __future__ import annotations

import uuid
from typing import Any, cast

from sqlalchemy import CursorResult, and_, delete, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlQaRun, current_workspace_id
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)
from omnigent.entities.qa import (
    QaRun,
    qa_dedupe_key,
)
from omnigent.server.auth import RESERVED_USER_LOCAL

QA_PAGE_MAX = 100


class InvalidQaCursorError(Exception):
    """The caller supplied a cursor that does not name one of their QA runs."""


def _owner(user_id: str | None) -> str:
    return RESERVED_USER_LOCAL if user_id is None else user_id


def _to_run(row: SqlQaRun) -> QaRun:
    return QaRun(
        id=row.id,
        user_id=row.user_id,
        repository=row.repository,
        pull_request_number=row.pull_request_number,
        base_sha=row.base_sha,
        head_sha=row.head_sha,
        trigger=row.trigger,
        event_id=row.event_id,
        dedupe_key=row.dedupe_key,
        trusted=row.trusted,
        fork_repository=row.fork_repository,
        status=row.status,
        verdict=row.verdict,
        approved=row.approved,
        stale=row.stale,
        stale_reason=row.stale_reason,
        previous_run_id=row.previous_run_id,
        check_config=row.check_config,
        report=row.report,
        created_at=row.created_at,
        updated_at=row.updated_at,
        started_at=row.started_at,
        completed_at=row.completed_at,
    )


def _repository_pr_filter(repository: str, pull_request_number: int | None) -> tuple[Any, ...]:
    filters: list[Any] = [SqlQaRun.repository == repository]
    if pull_request_number is None:
        filters.append(SqlQaRun.pull_request_number.is_(None))
    else:
        filters.append(SqlQaRun.pull_request_number == pull_request_number)
    return tuple(filters)


class QaStore:
    """SQLAlchemy-backed store of QA runs, scoped to workspace and owner."""

    def __init__(self, storage_location: str) -> None:
        """Open the store at *storage_location*, e.g. ``sqlite:///omnigent.db``."""
        self.storage_location = storage_location
        engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(engine, query_name_prefix="omnigent.qa")
        self._session_immediate = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.qa", immediate=True
        )

    def create_or_get(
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
        check_config: dict[str, Any] | None = None,
    ) -> tuple[QaRun, bool, QaRun | None]:
        """Create a run, or return the existing run for this event or tested SHA.

        A new head for the same repository and PR marks earlier reports stale
        and cannot approve the new commit. Returns ``(run, created, previous)``.
        """
        owner = _owner(user_id)
        dedupe_key = qa_dedupe_key(repository, pull_request_number, head_sha)
        now = now_epoch()

        def write(session: Session) -> tuple[QaRun, bool, QaRun | None]:
            existing = None
            if event_id is not None:
                existing = session.execute(
                    select(SqlQaRun).where(
                        SqlQaRun.workspace_id == current_workspace_id(),
                        SqlQaRun.event_id == event_id,
                    )
                ).scalar_one_or_none()
            if existing is None:
                existing = session.execute(
                    select(SqlQaRun).where(
                        SqlQaRun.workspace_id == current_workspace_id(),
                        SqlQaRun.dedupe_key == dedupe_key,
                    )
                ).scalar_one_or_none()
            if existing is not None:
                return _to_run(existing), False, None

            previous_row = session.execute(
                select(SqlQaRun)
                .where(
                    SqlQaRun.workspace_id == current_workspace_id(),
                    *_repository_pr_filter(repository, pull_request_number),
                    SqlQaRun.stale.is_(False),
                )
                .order_by(SqlQaRun.created_at.desc(), SqlQaRun.id.desc())
                .limit(1)
            ).scalar_one_or_none()
            previous = _to_run(previous_row) if previous_row is not None else None
            session.execute(
                update(SqlQaRun)
                .where(
                    SqlQaRun.workspace_id == current_workspace_id(),
                    *_repository_pr_filter(repository, pull_request_number),
                    SqlQaRun.stale.is_(False),
                )
                .values(
                    stale=True,
                    approved=False,
                    verdict="stale",
                    stale_reason=f"superseded_by:{head_sha}",
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            run = SqlQaRun(
                workspace_id=current_workspace_id(),
                id=uuid.uuid4().hex,
                user_id=owner,
                repository=repository,
                pull_request_number=pull_request_number,
                base_sha=base_sha,
                head_sha=head_sha,
                trigger=trigger,
                event_id=event_id,
                dedupe_key=dedupe_key,
                trusted=trusted,
                fork_repository=fork_repository,
                status="queued",
                verdict=None,
                approved=False,
                stale=False,
                stale_reason=None,
                previous_run_id=previous.id if previous is not None else None,
                check_config=check_config,
                report=None,
                created_at=now,
                updated_at=now,
                started_at=None,
                completed_at=None,
            )
            session.add(run)
            return _to_run(run), True, previous

        try:
            return run_write_transaction(self._session_immediate, "create_qa_run", write)
        except IntegrityError:
            with self._session("get_duplicate_qa_run") as session:
                existing = None
                if event_id is not None:
                    existing = session.execute(
                        select(SqlQaRun).where(
                            SqlQaRun.workspace_id == current_workspace_id(),
                            SqlQaRun.event_id == event_id,
                        )
                    ).scalar_one_or_none()
                if existing is None:
                    existing = session.execute(
                        select(SqlQaRun).where(
                            SqlQaRun.workspace_id == current_workspace_id(),
                            SqlQaRun.dedupe_key == dedupe_key,
                        )
                    ).scalar_one_or_none()
                if existing is not None:
                    return _to_run(existing), False, None
            raise

    def mark_running(self, run_id: str) -> QaRun | None:
        """Mark a run as running, keeping its original started_at if already set."""

        def write(session: Session) -> QaRun | None:
            row = session.execute(
                select(SqlQaRun).where(
                    SqlQaRun.workspace_id == current_workspace_id(),
                    SqlQaRun.id == run_id,
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            now = now_epoch()
            row.status = "running"
            if row.started_at is None:
                row.started_at = now
            row.updated_at = now
            return _to_run(row)

        return run_write_transaction(self._session_immediate, "mark_qa_run_running", write)

    def set_check_config(self, run_id: str, config: dict[str, Any]) -> QaRun | None:
        """Store the resolved check configuration once the checkout provides it."""

        def write(session: Session) -> QaRun | None:
            row = session.execute(
                select(SqlQaRun).where(
                    SqlQaRun.workspace_id == current_workspace_id(),
                    SqlQaRun.id == run_id,
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            row.check_config = config
            row.updated_at = now_epoch()
            return _to_run(row)

        return run_write_transaction(self._session_immediate, "set_qa_run_config", write)

    def complete(
        self,
        run_id: str,
        *,
        report: dict[str, Any],
        verdict: str,
        approved: bool,
    ) -> QaRun | None:
        """Publish a completed report, keeping stale runs unapproved."""

        def write(session: Session) -> QaRun | None:
            row = session.execute(
                select(SqlQaRun).where(
                    SqlQaRun.workspace_id == current_workspace_id(),
                    SqlQaRun.id == run_id,
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            now = now_epoch()
            stale = bool(row.stale)
            final_report = dict(report)
            final_report["stale"] = stale
            final_report["approved"] = bool(approved and not stale)
            final_report["computed_verdict"] = verdict
            if stale:
                final_report["blocked_reason"] = "stale"
            row.report = final_report
            row.status = "completed"
            row.verdict = "stale" if stale else verdict
            row.approved = bool(approved and not stale)
            row.completed_at = now
            row.updated_at = now
            return _to_run(row)

        return run_write_transaction(self._session_immediate, "complete_qa_run", write)

    def get(self, run_id: str, *, user_id: str | None) -> QaRun | None:
        """Return one owned report, or ``None`` for another owner or missing ID."""
        with self._session("get_qa_run") as session:
            row = session.execute(
                select(SqlQaRun).where(
                    SqlQaRun.workspace_id == current_workspace_id(),
                    SqlQaRun.id == run_id,
                    SqlQaRun.user_id == _owner(user_id),
                )
            ).scalar_one_or_none()
            return None if row is None else _to_run(row)

    def get_internal(self, run_id: str) -> QaRun | None:
        """Return a report by ID regardless of owner, for the worker."""
        with self._session("get_qa_run_internal") as session:
            row = session.execute(
                select(SqlQaRun).where(
                    SqlQaRun.workspace_id == current_workspace_id(),
                    SqlQaRun.id == run_id,
                )
            ).scalar_one_or_none()
            return None if row is None else _to_run(row)

    def list_page(
        self,
        *,
        user_id: str | None,
        repository: str | None = None,
        pull_request_number: int | None = None,
        head_sha: str | None = None,
        limit: int = 50,
        after: str | None = None,
    ) -> tuple[list[QaRun], str | None]:
        """List the owner's reports newest first, with keyset pagination."""
        if not 1 <= limit <= QA_PAGE_MAX:
            raise ValueError(f"limit must be 1 to {QA_PAGE_MAX}")
        with self._session("list_qa_runs") as session:
            filters: list[Any] = [
                SqlQaRun.workspace_id == current_workspace_id(),
                SqlQaRun.user_id == _owner(user_id),
            ]
            if repository is not None:
                filters.append(SqlQaRun.repository == repository)
            if pull_request_number is not None:
                filters.append(SqlQaRun.pull_request_number == pull_request_number)
            if head_sha is not None:
                filters.append(SqlQaRun.head_sha == head_sha.lower())
            if after is not None:
                anchor = session.execute(
                    select(SqlQaRun).where(
                        SqlQaRun.workspace_id == current_workspace_id(),
                        SqlQaRun.id == after,
                        SqlQaRun.user_id == _owner(user_id),
                    )
                ).scalar_one_or_none()
                if anchor is None:
                    raise InvalidQaCursorError("after must name one of your QA runs")
                filters.append(
                    or_(
                        SqlQaRun.created_at < anchor.created_at,
                        and_(
                            SqlQaRun.created_at == anchor.created_at,
                            SqlQaRun.id < anchor.id,
                        ),
                    )
                )
            rows = session.scalars(
                select(SqlQaRun)
                .where(*filters)
                .order_by(SqlQaRun.created_at.desc(), SqlQaRun.id.desc())
                .limit(limit + 1)
            ).all()
            page = [_to_run(row) for row in rows[:limit]]
            cursor = page[-1].id if len(rows) > limit and page else None
            return page, cursor

    def delete(self, run_id: str, *, user_id: str | None) -> bool:
        """Delete one owned report and its stored row."""

        def write(session: Session) -> bool:
            result = cast(
                CursorResult[tuple[object]],
                session.execute(
                    delete(SqlQaRun)
                    .where(
                        SqlQaRun.workspace_id == current_workspace_id(),
                        SqlQaRun.id == run_id,
                        SqlQaRun.user_id == _owner(user_id),
                    )
                    .execution_options(synchronize_session=False)
                ),
            )
            return result.rowcount > 0

        return run_write_transaction(self._session_immediate, "delete_qa_run", write)
