"""Order queries.

Scoped and unscoped reads are separate functions, so a missing customer ID can
never silently widen a query to every customer.
"""

from collections.abc import Collection, Sequence
from uuid import UUID

from sqlalchemy import ColumnElement, exists, func, select
from sqlalchemy.orm import Session

from app.models import Case, CaseStatus, Order


def _page(
    session: Session, limit: int, offset: int, *where: ColumnElement[bool]
) -> tuple[Sequence[Order], int]:
    """One page, and the number of orders matching the same filter."""
    query = select(Order).where(*where).order_by(Order.order_number).limit(limit).offset(offset)
    total = session.scalar(select(func.count()).select_from(Order).where(*where))
    return session.scalars(query).all(), total or 0


def _on_assigned_case(user_id: UUID, statuses: Collection[CaseStatus]) -> ColumnElement[bool]:
    # EXISTS, not a join: an order on two of the agent's cases is still one order.
    return exists().where(
        Case.order_id == Order.id,
        Case.assigned_to_user_id == user_id,
        Case.status.in_(statuses),
    )


def list_all(session: Session, limit: int, offset: int) -> tuple[Sequence[Order], int]:
    return _page(session, limit, offset)


def list_for_customer(
    session: Session, customer_id: UUID, limit: int, offset: int
) -> tuple[Sequence[Order], int]:
    return _page(session, limit, offset, Order.customer_id == customer_id)


def list_for_assignee(
    session: Session, user_id: UUID, statuses: Collection[CaseStatus], limit: int, offset: int
) -> tuple[Sequence[Order], int]:
    """Orders on cases assigned to the user that are in one of the statuses."""
    return _page(session, limit, offset, _on_assigned_case(user_id, statuses))


def get_any(session: Session, order_id: UUID) -> Order | None:
    return session.get(Order, order_id)


def lock(session: Session, order_id: UUID) -> Order | None:
    """Wait for the order's row, lock it until the transaction ends, and reload it.

    New requests that refer to the order are not held up.
    """
    query = select(Order).where(Order.id == order_id).with_for_update(key_share=True)
    return session.scalar(query.execution_options(populate_existing=True))


def get_for_customer(session: Session, customer_id: UUID, order_id: UUID) -> Order | None:
    return session.scalar(
        select(Order).where(Order.id == order_id, Order.customer_id == customer_id)
    )


def get_for_assignee(
    session: Session, user_id: UUID, statuses: Collection[CaseStatus], order_id: UUID
) -> Order | None:
    return session.scalar(
        select(Order).where(Order.id == order_id, _on_assigned_case(user_id, statuses))
    )


def assigned_case_ids(
    session: Session, user_id: UUID, statuses: Collection[CaseStatus], order_ids: Collection[UUID]
) -> Sequence[UUID]:
    """The cases through which the user can read these orders."""
    return session.scalars(
        select(Case.id)
        .where(
            Case.order_id.in_(order_ids),
            Case.assigned_to_user_id == user_id,
            Case.status.in_(statuses),
        )
        .order_by(Case.case_number)
    ).all()
