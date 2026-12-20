"""Order queries.

Scoped and unscoped reads are separate functions, so a missing customer ID can
never silently widen a query to every customer.
"""

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from app.models import Order


def _page(session: Session, query: Select[tuple[Order]], limit: int, offset: int):
    return session.scalars(query.order_by(Order.order_number).limit(limit).offset(offset)).all()


def list_all(session: Session, limit: int, offset: int) -> Sequence[Order]:
    return _page(session, select(Order), limit, offset)


def list_for_customer(
    session: Session, customer_id: UUID, limit: int, offset: int
) -> Sequence[Order]:
    return _page(session, select(Order).where(Order.customer_id == customer_id), limit, offset)


def get_any(session: Session, order_id: UUID) -> Order | None:
    return session.get(Order, order_id)


def get_for_customer(session: Session, customer_id: UUID, order_id: UUID) -> Order | None:
    return session.scalar(
        select(Order).where(Order.id == order_id, Order.customer_id == customer_id)
    )
