"""Approval request routes. Permissions are decided by the service through approval_policy.

Requests are proposed through POST /cases/{case_id}/approvals (cases.py).
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query
from sqlalchemy.orm import Session

from app.api.v1.pagination import PageOffset
from app.models import ApprovalStatus
from app.schemas.approval import (
    ApprovalApproveRequest,
    ApprovalListResponse,
    ApprovalRejectRequest,
    ApprovalResponse,
    approval_list_response,
    approval_response,
)
from app.schemas.error import error_responses
from app.security.dependencies import (
    ApprovalRulesDep,
    CurrentCaller,
    PaymentProviderDep,
    SessionDep,
)
from app.services import approvals, refunds
from app.services.approval_policy import ApprovalRules
from app.services.approvals import ApprovalView
from app.services.errors import (
    AlreadyDecidedError,
    AlreadyRefundedError,
    AmountOverLimitError,
    ApprovalExpiredError,
    ApprovalNotFoundError,
    CaseChangedError,
    CasePermissionError,
    ConcurrentUpdateError,
    InvalidContentError,
    InvalidTransitionError,
    MissingContentError,
    OrderChangedError,
    OwnProposalError,
    ProposerNotEligibleError,
    RoleConflictError,
)

router = APIRouter(prefix="/approvals", tags=["approvals"])


def _shown(session: Session, view: ApprovalView, rules: ApprovalRules) -> ApprovalResponse:
    return approval_response(view, rules, approvals.context_of(session, [view.request]))


@router.get("", responses=error_responses(CasePermissionError, RoleConflictError))
def list_requests(
    caller: CurrentCaller,
    session: SessionDep,
    rules: ApprovalRulesDep,
    status: ApprovalStatus | None = None,
    case_id: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: PageOffset = 0,
) -> ApprovalListResponse:
    """Refunds that need attention first, then overdue requests, then the newest.

    Agents see those on cases assigned to them.
    """
    page = approvals.list_requests(
        session, caller, rules, limit, offset, status=status, case_id=case_id
    )
    return approval_list_response(page, rules, approvals.context_of(session, page.requests))


@router.get(
    "/{approval_id}",
    responses=error_responses(CasePermissionError, RoleConflictError, ApprovalNotFoundError),
)
def get_request(
    approval_id: UUID, caller: CurrentCaller, session: SessionDep, rules: ApprovalRulesDep
) -> ApprovalResponse:
    return _shown(session, approvals.get_request(session, caller, approval_id), rules)


@router.post(
    "/{approval_id}/cancel",
    responses=error_responses(
        CasePermissionError,
        RoleConflictError,
        ApprovalNotFoundError,
        AlreadyDecidedError,
        ConcurrentUpdateError,
    ),
)
def cancel_request(
    approval_id: UUID, caller: CurrentCaller, session: SessionDep, rules: ApprovalRulesDep
) -> ApprovalResponse:
    """Withdraw a pending request, as its proposer or a manager. The case returns to work."""
    return _shown(session, approvals.cancel_request(session, caller, approval_id), rules)


# Possible for both decisions.
_DECISION_ERRORS = (
    CasePermissionError,
    RoleConflictError,
    OwnProposalError,
    ApprovalNotFoundError,
    AlreadyDecidedError,
    ApprovalExpiredError,
    CaseChangedError,
    ConcurrentUpdateError,
    MissingContentError,
    InvalidContentError,
)


@router.post(
    "/{approval_id}/approve",
    responses=error_responses(
        *_DECISION_ERRORS,
        InvalidTransitionError,
        AlreadyRefundedError,
        OrderChangedError,
        ProposerNotEligibleError,
        AmountOverLimitError,
    ),
)
def approve_request(
    approval_id: UUID,
    body: ApprovalApproveRequest,
    caller: CurrentCaller,
    session: SessionDep,
    rules: ApprovalRulesDep,
    provider: PaymentProviderDep,
) -> ApprovalResponse:
    """Approve someone else's request, as a manager. The simulated refund runs right away.

    Read the status in the answer: usually `executed`. While it is `approved`
    or `executing`, the outcome is not known yet. `failed` and `expired` mean
    that nothing was refunded.
    """
    view = refunds.approve_and_refund(
        session,
        caller,
        rules,
        provider,
        approval_id,
        note=body.note,
        seen_changes=body.seen_changes,
    )
    return _shown(session, view, rules)


@router.post("/{approval_id}/reject", responses=error_responses(*_DECISION_ERRORS))
def reject_request(
    approval_id: UUID,
    body: ApprovalRejectRequest,
    caller: CurrentCaller,
    session: SessionDep,
    rules: ApprovalRulesDep,
) -> ApprovalResponse:
    """Reject someone else's request, as a manager. The case returns to work."""
    view = approvals.reject_request(
        session, caller, rules, approval_id, note=body.note, seen_changes=body.seen_changes
    )
    return _shown(session, view, rules)
