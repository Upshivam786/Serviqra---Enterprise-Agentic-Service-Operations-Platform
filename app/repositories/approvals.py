"""Approval request queries. Who may see what is decided by the service and approval_policy."""

from collections.abc import Collection, Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import ColumnElement, exists, func, or_, select
from sqlalchemy.orm import InstrumentedAttribute, Session

from app.models import ApprovalRequest, ApprovalStatus, AuditEvent, Case

# Partial unique indexes from migration 0004.
OPEN_REQUEST_INDEXES = frozenset(
    {"uq_approval_requests_order_id_open_or_executed", "uq_approval_requests_case_id_open"}
)


def _page(
    session: Session,
    limit: int,
    offset: int,
    now: datetime,
    max_attempts: int,
    status: ApprovalStatus | None,
    case_id: UUID | None,
    *where: ColumnElement[bool],
) -> tuple[Sequence[ApprovalRequest], int]:
    """One page and the number of matches.

    Refunds that need attention come first, then overdue requests, then the newest.
    """
    if status is not None:
        where += (ApprovalRequest.status == status,)
    if case_id is not None:
        where += (ApprovalRequest.case_id == case_id,)
    overdue = (ApprovalRequest.status == ApprovalStatus.PENDING) & (
        ApprovalRequest.overdue_after <= now
    )
    # As approval_policy.needs_attention.
    needs_attention = (
        (ApprovalRequest.status == ApprovalStatus.EXECUTING)
        & (ApprovalRequest.attempts >= max_attempts)
        & ApprovalRequest.claimed_until.is_(None)
    )
    query = (
        select(ApprovalRequest)
        .where(*where)
        .order_by(
            needs_attention.desc(),
            overdue.desc(),
            ApprovalRequest.created_at.desc(),
            ApprovalRequest.id,
        )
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
    max_attempts: int,
    status: ApprovalStatus | None,
    case_id: UUID | None,
) -> tuple[Sequence[ApprovalRequest], int]:
    return _page(session, limit, offset, now, max_attempts, status, case_id)


def list_for_assignee(
    session: Session,
    user_id: UUID,
    limit: int,
    offset: int,
    *,
    now: datetime,
    max_attempts: int,
    status: ApprovalStatus | None,
    case_id: UUID | None,
) -> tuple[Sequence[ApprovalRequest], int]:
    """Requests on cases assigned to the user."""
    assigned = exists().where(
        Case.id == ApprovalRequest.case_id, Case.assigned_to_user_id == user_id
    )
    return _page(session, limit, offset, now, max_attempts, status, case_id, assigned)


def get_any(session: Session, request_id: UUID) -> ApprovalRequest | None:
    return session.get(ApprovalRequest, request_id)


def lock(session: Session, request_id: UUID) -> ApprovalRequest | None:
    """Wait for the request's row, lock it until the transaction ends, and reload it."""
    query = select(ApprovalRequest).where(ApprovalRequest.id == request_id).with_for_update()
    return session.scalar(query.execution_options(populate_existing=True))


# --- For the background worker: IDs of requests that look due. Whoever acts on one
# locks it and checks again. `skip` holds requests that failed a moment ago, so
# that they cannot fill every batch.


def _due(
    session: Session,
    limit: int,
    skip: Collection[UUID],
    oldest: InstrumentedAttribute,
    *where: ColumnElement[bool],
) -> Sequence[UUID]:
    query = (
        select(ApprovalRequest.id)
        .where(*where, ApprovalRequest.id.not_in(skip))
        .order_by(oldest, ApprovalRequest.id)
        .limit(limit)
    )
    return session.scalars(query).all()


def expired(session: Session, now: datetime, limit: int, skip: Collection[UUID]) -> Sequence[UUID]:
    due = ApprovalRequest.expires_at
    pending = ApprovalRequest.status == ApprovalStatus.PENDING
    return _due(session, limit, skip, due, pending, due <= now)


def newly_overdue(
    session: Session, now: datetime, limit: int, skip: Collection[UUID]
) -> Sequence[UUID]:
    due = ApprovalRequest.overdue_after
    return _due(
        session,
        limit,
        skip,
        due,
        ApprovalRequest.status == ApprovalStatus.PENDING,
        ApprovalRequest.overdue_recorded_at.is_(None),
        due <= now,
        ApprovalRequest.expires_at > now,
    )


def not_started(
    session: Session, now: datetime, limit: int, skip: Collection[UUID]
) -> Sequence[UUID]:
    approved = ApprovalRequest.status == ApprovalStatus.APPROVED
    return _due(session, limit, skip, ApprovalRequest.decided_at, approved)


def unresolved(
    session: Session, now: datetime, limit: int, skip: Collection[UUID]
) -> Sequence[UUID]:
    """Executing, and neither claimed by an attempt nor waiting for the next one."""
    due = func.coalesce(ApprovalRequest.claimed_until, ApprovalRequest.next_attempt_at)
    executing = ApprovalRequest.status == ApprovalStatus.EXECUTING
    return _due(
        session, limit, skip, ApprovalRequest.decided_at, executing, or_(due.is_(None), due <= now)
    )


def has_audit(session: Session, request_id: UUID, action: str) -> bool:
    query = select(exists().where(AuditEvent.entity_id == request_id, AuditEvent.action == action))
    return bool(session.scalar(query))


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
