"""Read-only order access. The service decides whose orders through case_policy."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from app.api.v1.pagination import PageOffset
from app.models import RoleName
from app.schemas.error import error_responses
from app.schemas.order import OrderResponse
from app.security.dependencies import CurrentCaller, SessionDep, require_roles
from app.services import orders as order_service
from app.services.errors import RoleConflictError

# Every role may ask; an account without any role may not.
router = APIRouter(
    prefix="/orders",
    tags=["orders"],
    dependencies=[Depends(require_roles(*RoleName))],
    responses=error_responses(RoleConflictError),
)

TOTAL_HEADER = "X-Total-Count"


@router.get(
    "",
    responses={
        200: {
            "headers": {
                TOTAL_HEADER: {
                    "description": "Number of orders you may read, on all pages",
                    "schema": {"type": "integer"},
                }
            }
        }
    },
)
def list_orders(
    caller: CurrentCaller,
    session: SessionDep,
    response: Response,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: PageOffset = 0,
) -> list[OrderResponse]:
    page = order_service.list_orders(session, caller, limit, offset)
    response.headers[TOTAL_HEADER] = str(page.total)
    return [OrderResponse.model_validate(order) for order in page.orders]


@router.get("/{order_id}")
def get_order(order_id: UUID, caller: CurrentCaller, session: SessionDep) -> OrderResponse:
    try:
        order = order_service.get_order(session, caller, order_id)
    except order_service.OrderNotFoundError:
        # Same answer for "missing" and "not yours", so IDs cannot be probed.
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Order not found") from None
    return OrderResponse.model_validate(order)
