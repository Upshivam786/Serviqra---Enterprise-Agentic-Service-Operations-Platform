"""Read-only order access: the reference pattern for roles plus ownership."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.api.v1.pagination import PageOffset
from app.models import RoleName, User
from app.schemas.order import OrderResponse
from app.security.dependencies import SessionDep, require_roles
from app.services import orders as order_service

router = APIRouter(prefix="/orders", tags=["orders"])

OrderReader = Annotated[
    User, Depends(require_roles(RoleName.CUSTOMER, *order_service.READ_ALL_ROLES))
]


@router.get("")
def list_orders(
    user: OrderReader,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: PageOffset = 0,
) -> list[OrderResponse]:
    orders = order_service.list_orders(session, user, limit, offset)
    return [OrderResponse.model_validate(order) for order in orders]


@router.get("/{order_id}")
def get_order(order_id: UUID, user: OrderReader, session: SessionDep) -> OrderResponse:
    try:
        order = order_service.get_order(session, user, order_id)
    except order_service.OrderNotFoundError:
        # Same answer for "missing" and "not yours", so IDs cannot be probed.
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Order not found") from None
    return OrderResponse.model_validate(order)
