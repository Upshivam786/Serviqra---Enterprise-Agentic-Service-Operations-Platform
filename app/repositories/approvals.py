"""Approval request queries. Who may see what is decided by the service and approval_policy."""

from collections.abc import Collection, Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import ColumnElement, exists, func, or_, select
from sqlalchemy.orm import Session

from app.models import ApprovalRequest, ApprovalStatus, Case

# Partial unique indexes from migration 0004.
OPEN_REQUEST_INDEXES = frozenset(
    {"uq_approval_requests_order_id_open_or_executed", "uq_approval_requests_case_id_open"}
)


def _page(
    session: Session,
    limit: int,
    offset: int,
    now: datetime,
    status: ApprovalStatus | None,
    case_id: UUID | None,
    *where: ColumnElement[bool],
) -> tuple[Sequence[ApprovalRequest], int]:
    """One page, overdue requests first and then newest first, and the number of matches."""
    if status is not None:
        where += (ApprovalRequest.status == status,)
    if case_id is not None:
        where += (ApprovalRequest.case_id == case_id,)
    overdue = (ApprovalRequest.status == ApprovalStatus.PENDING) & (
        ApprovalRequest.overdue_after <= now
    )
    query = (
        select(ApprovalRequest)
        .where(*where)
        .order_by(overdue.desc(), ApprovalRequest.created_at.desc(), ApprovalRequest.id)
        .limit(limit)
        .offset(offset)
    )
    total = session.scalar(select(func.count()).select_from(ApprovalRequest).where(*where))
    return session.scalars(query).all(), total or 0


def list_all(
    session: Session,
    limit: int,
    offset: int,
    *,
    now: datetime,
    status: ApprovalStatus | None,
    case_id: UUID | None,
) -> tuple[Sequence[ApprovalRequest], int]:
    return _page(session, limit, offset, now, status, case_id)


def list_for_assignee(
    session: Session,
    user_id: UUID,
    limit: int,
    offset: int,
    *,
    now: datetime,
    status: ApprovalStatus | None,
    case_id: UUID | None,
) -> tuple[Sequence[ApprovalRequest], int]:
    """Requests on cases assigned to the user."""
    assigned = exists().where(
        Case.id == ApprovalRequest.case_id, Case.assigned_to_user_id == user_id
    )
    return _page(session, limit, offset, now, status, case_id, assigned)


def get_any(session: Session, request_id: UUID) -> ApprovalRequest | None:
    return session.get(ApprovalRequest, request_id)


def lock(session: Session, request_id: UUID) -> ApprovalRequest | None:
    """Wait for the request's row, lock it until the transaction ends, and reload it."""
    query = select(ApprovalRequest).where(ApprovalRequest.id == request_id).with_for_update()
    return session.scalar(query.execution_options(populate_existing=True))


def has_request(
    session: Session,
    statuses: Collection[ApprovalStatus],
    *,
    case_id: UUID,
    order_id: UUID | None = None,
) -> bool:
    """Whether the case, or the order when given, has a request in one of the statuses."""
    about: list[ColumnElement[bool]] = [ApprovalRequest.case_id == case_id]
    if order_id is not None:
        about.append(ApprovalRequest.order_id == order_id)
    query = select(exists().where(or_(*about), ApprovalRequest.status.in_(statuses)))
    return bool(session.scalar(query))
