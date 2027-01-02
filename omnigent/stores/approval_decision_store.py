"""Durable Approval Center decision ledger.

A decision is bound to one exact pending payload digest. The unique constraint
on ``(workspace_id, session_id, elicitation_id, payload_digest)`` is the atomic
claim: concurrent or replayed decisions return the existing row instead of
executing twice, while a changed payload has a different digest and needs a
fresh decision.
"""

from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlApprovalDecision, current_workspace_id
from omnigent.db.utils import (
    SchemaPolicy,
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
    schema_options,
)

DECISION_APPROVE = "approve"
DECISION_DENY = "deny"
DECISION_REQUEST_CHANGES = "request_changes"
DECISION_CANCEL = "cancel"
VALID_DECISIONS = frozenset(
    {DECISION_APPROVE, DECISION_DENY, DECISION_REQUEST_CHANGES, DECISION_CANCEL}
)
VALID_EXECUTION_STATUSES = frozenset({"pending", "succeeded", "failed", "disconnected"})


@dataclass(frozen=True)
class NewApprovalDecision:
    """Fields for claiming a decision on one pending action payload."""

    session_id: str
    elicitation_id: str
    payload_digest: str
    decision: str
    actor: str
    comment: str | None
    required_approver: str
    risk: str
    target: dict[str, Any]
    created_at: int | None = None


@dataclass(frozen=True)
class ApprovalDecisionRecord:
    """A persisted decision and its execution outcome."""

    id: str
    session_id: str
    elicitation_id: str
    payload_digest: str
    decision: str
    actor: str
    comment: str | None
    required_approver: str
    risk: str
    target: dict[str, Any]
    execution_status: str
    execution_result: dict[str, Any] | None
    created_at: int
    updated_at: int

    def to_json(self) -> dict[str, Any]:
        """Serialize to the wire shape used by the approval API."""
        return {
            "id": self.id,
            "session_id": self.session_id,
            "elicitation_id": self.elicitation_id,
            "payload_digest": self.payload_digest,
            "decision": self.decision,
            "actor": self.actor,
            "comment": self.comment,
            "required_approver": self.required_approver,
            "risk": self.risk,
            "target": self.target,
            "execution_status": self.execution_status,
            "execution_result": self.execution_result,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _to_record(row: SqlApprovalDecision) -> ApprovalDecisionRecord:
    return ApprovalDecisionRecord(
        id=row.id,
        session_id=row.session_id,
        elicitation_id=row.elicitation_id,
        payload_digest=row.payload_digest,
        decision=row.decision,
        actor=row.actor,
        comment=row.comment,
        required_approver=row.required_approver,
        risk=row.risk,
        target=row.target,
        execution_status=row.execution_status,
        execution_result=row.execution_result,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


class ApprovalDecisionStore(ABC):
    """Storage boundary for approval decisions."""

    @abstractmethod
    def claim(self, decision: NewApprovalDecision) -> tuple[ApprovalDecisionRecord, bool]:
        """Atomically insert a decision, or return the existing claim.

        :returns: ``(record, created)``. ``created`` is ``False`` when the
            exact payload digest already has a decision (a concurrent or
            replayed request).
        """

    @abstractmethod
    def get_for_payload(
        self, session_id: str, elicitation_id: str, payload_digest: str
    ) -> ApprovalDecisionRecord | None:
        """Return the decision bound to this exact payload, if any."""

    @abstractmethod
    def get_latest(self, session_id: str, elicitation_id: str) -> ApprovalDecisionRecord | None:
        """Return the newest decision for a session/elicitation id, if any."""

    @abstractmethod
    def update_execution(
        self,
        decision_id: str,
        *,
        status: str,
        result: dict[str, Any] | None,
        now: int | None = None,
    ) -> ApprovalDecisionRecord | None:
        """Record the execution outcome for a claimed decision."""


class SqlAlchemyApprovalDecisionStore(ApprovalDecisionStore):
    """SQLAlchemy-backed approval decision ledger."""

    def __init__(self, storage_location: str, *, schema_policy: SchemaPolicy = "create") -> None:
        self.storage_location = storage_location
        self._engine = get_or_create_engine(storage_location, **schema_options(schema_policy))
        self._session = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.approval_decision_store"
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.approval_decision_store",
            immediate=True,
        )

    def get_for_payload(
        self, session_id: str, elicitation_id: str, payload_digest: str
    ) -> ApprovalDecisionRecord | None:
        stmt = select(SqlApprovalDecision).where(
            SqlApprovalDecision.workspace_id == current_workspace_id(),
            SqlApprovalDecision.session_id == session_id,
            SqlApprovalDecision.elicitation_id == elicitation_id,
            SqlApprovalDecision.payload_digest == payload_digest,
        )
        with self._session("select_approval_decision_for_payload") as session:
            row = session.execute(stmt).scalars().first()
            return _to_record(row) if row is not None else None

    def get_latest(self, session_id: str, elicitation_id: str) -> ApprovalDecisionRecord | None:
        stmt = (
            select(SqlApprovalDecision)
            .where(
                SqlApprovalDecision.workspace_id == current_workspace_id(),
                SqlApprovalDecision.session_id == session_id,
                SqlApprovalDecision.elicitation_id == elicitation_id,
            )
            .order_by(SqlApprovalDecision.created_at.desc(), SqlApprovalDecision.id.desc())
            .limit(1)
        )
        with self._session("select_latest_approval_decision") as session:
            row = session.execute(stmt).scalars().first()
            return _to_record(row) if row is not None else None

    def claim(self, decision: NewApprovalDecision) -> tuple[ApprovalDecisionRecord, bool]:
        if decision.decision not in VALID_DECISIONS:
            raise ValueError(f"Unknown approval decision: {decision.decision!r}")
        decision_id = uuid.uuid4().hex
        now = decision.created_at if decision.created_at is not None else now_epoch()

        def write(session: Session) -> ApprovalDecisionRecord:
            row = SqlApprovalDecision(
                id=decision_id,
                session_id=decision.session_id,
                elicitation_id=decision.elicitation_id,
                payload_digest=decision.payload_digest,
                decision=decision.decision,
                actor=decision.actor,
                comment=decision.comment,
                required_approver=decision.required_approver,
                risk=decision.risk,
                target=decision.target,
                execution_status="pending",
                execution_result=None,
                created_at=now,
                updated_at=now,
            )
            session.add(row)
            session.flush()
            return _to_record(row)

        try:
            record = run_write_transaction(
                self._session_immediate, "claim_approval_decision", write
            )
            return record, True
        except IntegrityError:
            existing = self.get_for_payload(
                decision.session_id, decision.elicitation_id, decision.payload_digest
            )
            if existing is not None:
                return existing, False
            # Another transaction committed the same claim but was not visible
            # yet on this replica; read once more before surfacing the conflict.
            existing = self.get_for_payload(
                decision.session_id, decision.elicitation_id, decision.payload_digest
            )
            if existing is not None:
                return existing, False
            raise

    def update_execution(
        self,
        decision_id: str,
        *,
        status: str,
        result: dict[str, Any] | None,
        now: int | None = None,
    ) -> ApprovalDecisionRecord | None:
        if status not in VALID_EXECUTION_STATUSES:
            raise ValueError(f"Unknown approval execution status: {status!r}")
        updated_at = now if now is not None else now_epoch()

        def write(session: Session) -> ApprovalDecisionRecord | None:
            row = session.get(
                SqlApprovalDecision, (current_workspace_id(), decision_id), with_for_update=True
            )
            if row is None:
                return None
            row.execution_status = status
            row.execution_result = result
            row.updated_at = updated_at
            session.flush()
            return _to_record(row)

        return run_write_transaction(
            self._session_immediate, "update_approval_decision_execution", write
        )
