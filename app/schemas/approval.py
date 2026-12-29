"""Approval requests, for staff only: customers have no response shape here at all."""

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models import ApprovalAction, ApprovalRequest, ApprovalStatus, RefundReason
from app.models.case import MAX_REASON_LENGTH
from app.schemas.case import CaseVersion
from app.services import approval_policy
from app.services.approval_policy import ApprovalRules
from app.services.approvals import ApprovalPage, ApprovalView, RequestContext


class ApprovalCreateRequest(BaseModel):
    """The refund is always the case's order, in full. An amount or order is refused."""

    model_config = ConfigDict(extra="forbid")

    action: ApprovalAction
    reason_code: RefundReason
    reason: str = Field(max_length=MAX_REASON_LENGTH, description="Only staff can read it.")
    version: CaseVersion


class ApprovalApproveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str | None = Field(
        default=None,
        max_length=MAX_REASON_LENGTH,
        description="Required when the request is outside the window. Only staff can read it.",
    )


class ApprovalRejectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str = Field(
        max_length=MAX_REASON_LENGTH, description="Why it is rejected. Only staff can read it."
    )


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
    needs_attention: bool = Field(
        description="Every attempt was used and it is still unknown whether the refund was made."
    )
    requested_by_user_id: UUID
    asked_by_ai: bool = Field(
        description="The AI asked for this person, who never saw the request before it was made."
    )
    run_id: UUID | None = Field(description="The run of the AI that asked, if it was one.")
    created_at: datetime
    overdue_after: datetime
    expires_at: datetime
    decided_by_user_id: UUID | None
    decided_at: datetime | None
    decision_note: str | None
    start_by: datetime | None = Field(description="An approved action must start before this.")
    attempts: int
    provider_reference: str | None = Field(
        description="The simulated provider's reference of the refund, once it is made."
    )
    failure_code: str | None = Field(description="Why a failed action certainly had no effect.")
    cancelled_by_user_id: UUID | None
    finished_at: datetime | None


class ApprovalListResponse(BaseModel):
    items: list[ApprovalResponse]
    total: int


def _response(
    request: ApprovalRequest, now: datetime, rules: ApprovalRules, context: RequestContext
) -> ApprovalResponse:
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
        needs_attention=approval_policy.needs_attention(
            request.status, request.attempts, request.claimed_until, rules
        ),
        requested_by_user_id=request.requested_by_user_id,
        asked_by_ai=context.run_id is not None,
        run_id=context.run_id,
        created_at=request.created_at,
        overdue_after=request.overdue_after,
        expires_at=request.expires_at,
        decided_by_user_id=request.decided_by_user_id,
        decided_at=request.decided_at,
        decision_note=request.decision_note,
        start_by=request.start_by,
        attempts=request.attempts,
        provider_reference=request.provider_reference,
        failure_code=request.failure_code,
        cancelled_by_user_id=request.cancelled_by_user_id,
        finished_at=request.finished_at,
    )


Contexts = Mapping[UUID, RequestContext]


def approval_response(
    view: ApprovalView, rules: ApprovalRules, contexts: Contexts
) -> ApprovalResponse:
    return _response(view.request, view.now, rules, contexts[view.request.id])


def approval_list_response(
    page: ApprovalPage, rules: ApprovalRules, contexts: Contexts
) -> ApprovalListResponse:
    return ApprovalListResponse(
        items=[
            _response(request, page.now, rules, contexts[request.id]) for request in page.requests
        ],
        total=page.total,
    )
