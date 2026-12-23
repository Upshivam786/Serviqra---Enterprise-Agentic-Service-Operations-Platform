"""Case queries. Who may see what is decided by the service and case_policy.

As with orders, unrestricted and restricted reads are separate functions, and a
restricted read with no criteria matches nothing rather than everything.
"""

from collections.abc import Collection, Sequence
from uuid import UUID

from sqlalchemy import ColumnElement, and_, false, func, or_, select
from sqlalchemy.orm import Session

from app.models import Case, CaseEvent, CaseEventContent, CaseVisibility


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


def list_all(session: Session, limit: int, offset: int) -> tuple[Sequence[Case], int]:
    return _page(session, limit, offset)


def list_matching(
    session: Session,
    limit: int,
    offset: int,
    *,
    customer_id: UUID | None,
    assignee_id: UUID | None,
    queue_team_ids: Collection[UUID],
) -> tuple[Sequence[Case], int]:
    """Cases of the customer, assigned to the assignee, or unassigned in a team's queue."""
    matches: list[ColumnElement[bool]] = []
    if customer_id is not None:
        matches.append(Case.customer_id == customer_id)
    if assignee_id is not None:
        matches.append(Case.assigned_to_user_id == assignee_id)
    if queue_team_ids:
        matches.append(and_(Case.assigned_to_user_id.is_(None), Case.team_id.in_(queue_team_ids)))
    return _page(session, limit, offset, or_(false(), *matches))


def get_any(session: Session, case_id: UUID) -> Case | None:
    return session.get(Case, case_id)


def list_events(
    session: Session, case_id: UUID, visibilities: Collection[CaseVisibility]
) -> Sequence[CaseEvent]:
    """The case's history, oldest first, limited to the given visibilities."""
    return session.scalars(
        select(CaseEvent)
        .where(CaseEvent.case_id == case_id, CaseEvent.visibility.in_(visibilities))
        .order_by(CaseEvent.occurred_at, CaseEvent.seq)
    ).all()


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
