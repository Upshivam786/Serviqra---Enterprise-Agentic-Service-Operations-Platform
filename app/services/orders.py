"""Order reads with customer ownership enforced and auditor access recorded."""

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy.orm import Session

from app.models import Order, RoleName, User
from app.repositories import customers as customer_repository
from app.repositories import orders as order_repository
from app.services import audit

# Roles that may read any customer's orders. Support agents are left out until
# case management can limit them to orders on their assigned cases.
READ_ALL_ROLES = frozenset({RoleName.MANAGER, RoleName.ADMINISTRATOR, RoleName.AUDITOR})


class OrderNotFoundError(Exception):
    """The order does not exist, or the user may not know that it does."""


def list_orders(session: Session, user: User, limit: int, offset: int) -> Sequence[Order]:
    if user.role_names & READ_ALL_ROLES:
        orders = order_repository.list_all(session, limit, offset)
        if RoleName.AUDITOR in user.role_names:
            # Committed before returning: if this fails, no order data is released.
            audit.record(
                session,
                action="order.listed",
                entity_type="order",
                actor_user_id=user.id,
                details={
                    "limit": limit,
                    "offset": offset,
                    "order_ids": [str(order.id) for order in orders],
                },
            )
            session.commit()
        return orders
    customer = customer_repository.get_by_user_id(session, user.id)
    if customer is None:
        return []
    return order_repository.list_for_customer(session, customer.id, limit, offset)


def get_order(session: Session, user: User, order_id: UUID) -> Order:
    if user.role_names & READ_ALL_ROLES:
        order = order_repository.get_any(session, order_id)
        if RoleName.AUDITOR in user.role_names:
            # Committed before returning: if this fails, no order data is released.
            audit.record(
                session,
                action="order.viewed",
                entity_type="order",
                entity_id=order_id,
                actor_user_id=user.id,
                details={"found": order is not None},
            )
            session.commit()
    else:
        customer = customer_repository.get_by_user_id(session, user.id)
        order = customer and order_repository.get_for_customer(session, customer.id, order_id)
    if order is None:
        raise OrderNotFoundError
    return order
