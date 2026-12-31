"""What is remembered of closed cases. Who may read an entry is decided by the service."""

from collections.abc import Collection, Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.models import ApprovalRequest, ApprovalStatus, Case, CaseMemory, CaseStatus, RefundOutcome
from app.repositories.cases import in_scope


def refund_outcome(session: Session, case_id: UUID) -> RefundOutcome | None:
    """How the requests of this case ended. A refund that was made counts most."""
    query = select(ApprovalRequest.status).where(ApprovalRequest.case_id == case_id)
    ended = set(session.scalars(query))
    if ApprovalStatus.EXECUTED in ended:
        return RefundOutcome.MADE
    return RefundOutcome.REJECTED if ApprovalStatus.REJECTED in ended else None


def forget(session: Session, case_id: UUID) -> None:
    session.execute(delete(CaseMemory).where(CaseMemory.case_id == case_id))


def delete_old(session: Session, before: datetime) -> int:
    return session.execute(delete(CaseMemory).where(CaseMemory.closed_at <= before)).rowcount


def newest(
    session: Session,
    case: Case,
    since: datetime,
    limit: int,
    *,
    every_case: bool,
    customer_id: UUID | None,
    assignee_id: UUID | None,
    queue_team_ids: Collection[UUID],
) -> Sequence[tuple[CaseMemory, Case]]:
    """Of the customer of `case`, and only of cases that match the scope of the reader."""
    query = (
        select(CaseMemory, Case)
        .join(Case, Case.id == CaseMemory.case_id)
        .where(
            CaseMemory.customer_id == case.customer_id,
            Case.customer_id == case.customer_id,
            Case.id != case.id,
            Case.status == CaseStatus.CLOSED,
            CaseMemory.closed_at > since,
        )
        .order_by(CaseMemory.closed_at.desc(), CaseMemory.id)
        .limit(limit)
    )
    if not every_case:
        scope = {
            "customer_id": customer_id,
            "assignee_id": assignee_id,
            "queue_team_ids": queue_team_ids,
        }
        query = query.where(in_scope(**scope))
    found = session.execute(query.execution_options(populate_existing=True))
    return [(entry, earlier) for entry, earlier in found]
