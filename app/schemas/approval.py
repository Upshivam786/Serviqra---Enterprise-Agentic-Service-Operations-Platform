"""Approval requests, for staff only: customers have no response shape here at all."""

from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models import ApprovalAction, ApprovalRequest, ApprovalStatus, RefundReason
from app.models.case import MAX_REASON_LENGTH
from app.schemas.case import CaseVersion
from app.services import approval_policy
from app.services.approvals import ApprovalPage, ApprovalView


class ApprovalCreateRequest(BaseModel):
    """The refund is always the case's order, in full. An amount or order is refused."""

    model_config = ConfigDict(extra="forbid")

    action: ApprovalAction
    reason_code: RefundReason
    reason: str = Field(max_length=MAX_REASON_LENGTH, description="Only staff can read it.")
    version: CaseVersion


class ApprovalResponse(BaseModel):
    id: UUID
    action: ApprovalAction
    simulated: Literal[True] = Field(description="No real money ever moves.")
    case_id: UUID
    order_id: UUID
    amount: Decimal
    currency: str
    reason_code: RefundReason
    reason: str
    outside_window: bool = Field(
        description="Returned or reported later than the policy allows: approving needs a note."
    )
    status: ApprovalStatus
    overdue: bool
    requested_by_user_id: UUID
    created_at: datetime
    overdue_after: datetime
    expires_at: datetime
    cancelled_by_user_id: UUID | None
    finished_at: datetime | None


class ApprovalListResponse(BaseModel):
    items: list[ApprovalResponse]
    total: int


def _response(request: ApprovalRequest, now: datetime) -> ApprovalResponse:
    return ApprovalResponse(
        id=request.id,
        action=request.action_type,
        simulated=True,
        case_id=request.case_id,
        order_id=request.order_id,
        amount=request.amount,
        currency=request.currency,
        reason_code=request.action_payload["reason_code"],
        reason=request.reason,
        outside_window=request.outside_window,
        status=request.status,
        overdue=approval_policy.is_overdue(request.status, request.overdue_after, now),
        requested_by_user_id=request.requested_by_user_id,
        created_at=request.created_at,
        overdue_after=request.overdue_after,
        expires_at=request.expires_at,
        cancelled_by_user_id=request.cancelled_by_user_id,
        finished_at=request.finished_at,
    )


def approval_response(view: ApprovalView) -> ApprovalResponse:
    return _response(view.request, view.now)


def approval_list_response(page: ApprovalPage) -> ApprovalListResponse:
    return ApprovalListResponse(
        items=[_response(request, page.now) for request in page.requests], total=page.total
    )
