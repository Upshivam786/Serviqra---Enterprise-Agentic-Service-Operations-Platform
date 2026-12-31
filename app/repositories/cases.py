"""Case queries. Who may see what is decided by the service and case_policy.

As with orders, unrestricted and restricted reads are separate functions, and a
restricted read with no criteria matches nothing rather than everything.
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import ColumnElement, and_, false, func, or_, select
from sqlalchemy.orm import Session

from app.models import (
    ApprovalRequest,
    Case,
    CaseEvent,
    CaseEventContent,
    CaseEventType,
    CaseNote,
    CaseStatus,
    CaseVisibility,
    Customer,
)


@dataclass(frozen=True)
class CaseFilter:
    """What to leave out of the cases someone may see. It can never add one."""

    status: CaseStatus | None = None
    assignee_id: UUID | None = None
    unassigned: bool = False

    def conditions(self) -> list[ColumnElement[bool]]:
        found: list[ColumnElement[bool]] = []
        if self.status is not None:
            found.append(Case.status == self.status)
        if self.assignee_id is not None:
            found.append(Case.assigned_to_user_id == self.assignee_id)
        if self.unassigned:
            found.append(Case.assigned_to_user_id.is_(None))
        return found


NO_FILTER = CaseFilter()


def _page(
    session: Session, limit: int, offset: int, *where: ColumnElement[bool]
) -> tuple[Sequence[Case], int]:
    """One page, newest first, and the number of cases matching the same filter."""
    query = (
        select(Case)
        .where(*where)
        # Case numbers are unique, so pages stay stable when timestamps are equal.
        .order_by(Case.created_at.desc(), Case.case_number.desc())
        .limit(limit)
        .offset(offset)
    )
    total = session.scalar(select(func.count()).select_from(Case).where(*where))
    return session.scalars(query).all(), total or 0


def list_all(
    session: Session, limit: int, offset: int, only: CaseFilter = NO_FILTER
) -> tuple[Sequence[Case], int]:
    return _page(session, limit, offset, *only.conditions())


def list_matching(
    session: Session,
    limit: int,
    offset: int,
    only: CaseFilter = NO_FILTER,
    *,
    customer_id: UUID | None,
    assignee_id: UUID | None,
    queue_team_ids: Collection[UUID],
) -> tuple[Sequence[Case], int]:
    """Cases of the customer, assigned to the assignee, or unassigned in a team's queue."""
    scope = in_scope(
        customer_id=customer_id, assignee_id=assignee_id, queue_team_ids=queue_team_ids
    )
    return _page(session, limit, offset, scope, *only.conditions())


def in_scope(
    *, customer_id: UUID | None, assignee_id: UUID | None, queue_team_ids: Collection[UUID]
) -> ColumnElement[bool]:
    """Matches nothing if no criterion is set."""
    matches: list[ColumnElement[bool]] = []
    if customer_id is not None:
        matches.append(Case.customer_id == customer_id)
    if assignee_id is not None:
        matches.append(Case.assigned_to_user_id == assignee_id)
    if queue_team_ids:
        matches.append(and_(Case.assigned_to_user_id.is_(None), Case.team_id.in_(queue_team_ids)))
    return or_(false(), *matches)


def get_any(session: Session, case_id: UUID) -> Case | None:
    return session.get(Case, case_id)


def lock(session: Session, case_id: UUID) -> Case | None:
    """Wait for the case's row, lock it until the transaction ends, and reload it."""
    # Not session.get(): with a lock it refuses a case whose version moved on during the wait.
    query = select(Case).where(Case.id == case_id).with_for_update()
    return session.scalar(query.execution_options(populate_existing=True))


def clock(session: Session) -> datetime:
    """The time now. The database's now() is the time the transaction started."""
    return session.scalars(select(func.clock_timestamp())).one()


def list_events(
    session: Session, case_id: UUID, visibilities: Collection[CaseVisibility]
) -> Sequence[CaseEvent]:
    """The case's history, oldest first, limited to the given visibilities."""
    return session.scalars(
        select(CaseEvent)
        .where(CaseEvent.case_id == case_id, CaseEvent.visibility.in_(visibilities))
        .order_by(CaseEvent.occurred_at, CaseEvent.seq)
    ).all()


def events_since_requests(
    session: Session, request_ids: Collection[UUID]
) -> Sequence[tuple[UUID, CaseEvent, UUID | None]]:
    """The request, an event of its case after it was made, and the login of the customer.

    Oldest first. By `seq`: every event is saved while its case is locked.
    """
    if not request_ids:
        return []
    approval_id = CaseEvent.details["approval_id"].astext
    asked = (
        select(CaseEvent.case_id, CaseEvent.seq, approval_id.label("approval_id"))
        .where(
            CaseEvent.event_type == CaseEventType.APPROVAL_REQUESTED,
            CaseEvent.case_id.in_(
                select(ApprovalRequest.case_id).where(ApprovalRequest.id.in_(request_ids))
            ),
            approval_id.in_([str(id_) for id_ in request_ids]),
        )
        .subquery()
    )
    rows = session.execute(
        select(asked.c.approval_id, CaseEvent, Customer.user_id)
        .join(asked, and_(asked.c.case_id == CaseEvent.case_id, asked.c.seq < CaseEvent.seq))
        .join(Case, Case.id == CaseEvent.case_id)
        .join(Customer, Customer.id == Case.customer_id)
        .order_by(CaseEvent.seq)
    ).all()
    return [(UUID(request_id), event, user_id) for request_id, event, user_id in rows]


def event_content(
    session: Session, case_id: UUID, visibilities: Collection[CaseVisibility]
) -> dict[UUID, CaseEventContent]:
    """The case's reasons and resolution summaries of the given visibilities, by event ID.

    Each has its own visibility: a customer-visible event can carry an internal reason.
    """
    rows = session.scalars(
        select(CaseEventContent).where(
            CaseEventContent.case_id == case_id, CaseEventContent.visibility.in_(visibilities)
        )
    )
    return {content.event_id: content for content in rows}


def list_notes(
    session: Session,
    case_id: UUID,
    visibilities: Collection[CaseVisibility],
    limit: int,
    offset: int,
) -> tuple[Sequence[CaseNote], int]:
    """One page of the case's notes, oldest first, and the total, of the given visibilities."""
    where = (CaseNote.case_id == case_id, CaseNote.visibility.in_(visibilities))
    notes = session.scalars(
        select(CaseNote)
        .where(*where)
        .order_by(CaseNote.created_at, CaseNote.seq)
        .limit(limit)
        .offset(offset)
    ).all()
    total = session.scalar(select(func.count()).select_from(CaseNote).where(*where))
    return notes, total or 0


def newest_note_seq(session: Session, case_id: UUID) -> int:
    """The number of the newest note, or 0. Every later note has a higher one."""
    return session.scalar(select(func.max(CaseNote.seq)).where(CaseNote.case_id == case_id)) or 0


def latest_notes(
    session: Session, case_id: UUID, visibility: CaseVisibility, limit: int, up_to_seq: int
) -> tuple[Sequence[CaseNote], int]:
    """The newest notes up to this one, oldest first, and how many there are."""
    where = (
        CaseNote.case_id == case_id,
        CaseNote.visibility == visibility,
        CaseNote.seq <= up_to_seq,
    )
    query = select(CaseNote).where(*where).order_by(CaseNote.seq.desc()).limit(limit)
    total = session.scalar(select(func.count()).select_from(CaseNote).where(*where))
    return session.scalars(query).all()[::-1], total or 0
