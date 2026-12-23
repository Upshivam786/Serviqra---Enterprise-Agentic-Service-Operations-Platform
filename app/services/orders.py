"""Order reads. case_policy decides the scope and which reads are recorded."""

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.orm import Session

from app.models import Order
from app.repositories import orders as order_repository
from app.services import audit, case_policy
from app.services.case_policy import ORDER_ACCESS_STATUSES, CallerContext


class OrderNotFoundError(Exception):
    """The order does not exist, or the user may not know that it does."""


@dataclass(frozen=True)
class OrderPage:
    orders: Sequence[Order]
    total: int  # of the orders this caller may read, never of all orders


def list_orders(session: Session, caller: CallerContext, limit: int, offset: int) -> OrderPage:
    scope = case_policy.order_scope(caller)
    orders: Sequence[Order] = []
    total = 0
    if scope.every_order:
        orders, total = order_repository.list_all(session, limit, offset)
    elif scope.assignee_id is not None:
        orders, total = order_repository.list_for_assignee(
            session, scope.assignee_id, ORDER_ACCESS_STATUSES, limit, offset
        )
    elif scope.customer_id is not None:
        orders, total = order_repository.list_for_customer(
            session, scope.customer_id, limit, offset
        )
    _record_read(
        session,
        caller,
        "order.listed",
        [order.id for order in orders],
        {"limit": limit, "offset": offset, "order_ids": [str(order.id) for order in orders]},
    )
    return OrderPage(orders=orders, total=total)


def get_order(session: Session, caller: CallerContext, order_id: UUID) -> Order:
    scope = case_policy.order_scope(caller)
    order = None
    if scope.every_order:
        order = order_repository.get_any(session, order_id)
    elif scope.assignee_id is not None:
        order = order_repository.get_for_assignee(
            session, scope.assignee_id, ORDER_ACCESS_STATUSES, order_id
        )
    elif scope.customer_id is not None:
        order = order_repository.get_for_customer(session, scope.customer_id, order_id)
    _record_read(
        session,
        caller,
        "order.viewed",
        [order.id] if order else [],
        {"found": order is not None},
        entity_id=order_id,
    )
    if order is None:
        raise OrderNotFoundError
    return order


def _record_read(
    session: Session,
    caller: CallerContext,
    action: str,
    order_ids: Sequence[UUID],
    details: dict,
    entity_id: UUID | None = None,
) -> None:
    if not case_policy.order_read_requires_audit(caller):
        return
    assignee_id = case_policy.order_scope(caller).assignee_id
    if assignee_id is not None:
        # An agent reads an order only because of a case: record which.
        case_ids = order_repository.assigned_case_ids(
            session, assignee_id, ORDER_ACCESS_STATUSES, order_ids
        )
        details["case_ids"] = [str(case_id) for case_id in case_ids]
    # Committed before returning: if this fails, no order data is released.
    audit.record(
        session,
        action=action,
        entity_type="order",
        entity_id=entity_id,
        actor_user_id=caller.user_id,
        details=details,
    )
    session.commit()
