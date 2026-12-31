"""Runs of the AI that ask a manager for a refund, for staff. The services decide who may do what.

A run can only ask. Managers decide through the routes of approvals, and nobody and
nothing here can approve, reject or make a refund.
"""

from uuid import UUID

from fastapi import APIRouter, status

from app.models import RunKind
from app.schemas.draft import (
    DraftResponse,
    RefundRunStoppedResponse,
    draft_response,
    stopped_response,
)
from app.schemas.error import error_responses
from app.security.dependencies import (
    CurrentCaller,
    DraftLimitsDep,
    RefundModelDep,
    RefundRulesDep,
    SessionDep,
)
from app.services import draft_decisions, refund_runs
from app.services.errors import (
    AgentActionsOffError,
    AlreadyRefundedError,
    AmountOverLimitError,
    ApprovalOpenError,
    CaseClosedError,
    CaseNotFoundError,
    CasePermissionError,
    CaseWithoutOrderError,
    ConcurrentUpdateError,
    DraftBudgetError,
    DraftLimitError,
    DraftNotFoundError,
    DraftsOffError,
    InvalidTransitionError,
    NotRefundableError,
    RefundApprovedError,
    RoleConflictError,
    RunFinishedError,
    RunUnfinishedError,
    SampleCaseOnlyError,
    ServiceBusyError,
    UnsupportedCurrencyError,
)

router = APIRouter(prefix="/cases/{case_id}/refund-runs", tags=["refund runs"])

_READING = (RoleConflictError, CaseNotFoundError)


@router.post(
    "",
    status_code=status.HTTP_202_ACCEPTED,
    responses=error_responses(
        *_READING,
        CasePermissionError,
        CaseClosedError,
        SampleCaseOnlyError,
        AgentActionsOffError,
        DraftsOffError,
        RunUnfinishedError,
        InvalidTransitionError,
        ApprovalOpenError,
        CaseWithoutOrderError,
        AlreadyRefundedError,
        UnsupportedCurrencyError,
        NotRefundableError,
        AmountOverLimitError,
        DraftLimitError,
        DraftBudgetError,
        ServiceBusyError,
        ConcurrentUpdateError,
    ),
)
def start_refund_run(
    case_id: UUID,
    caller: CurrentCaller,
    session: SessionDep,
    model: RefundModelDep,
    limits: DraftLimitsDep,
    rules: RefundRulesDep,
) -> DraftResponse:
    """Let the AI check the wish of the customer and ask a manager, as the assigned agent.

    It works in the background: read it later. Asking again while it works or waits gives
    the same run. You can never approve what it asks for.
    """
    run = refund_runs.request_refund_run(session, caller, case_id, model, limits, rules)
    return draft_response(draft_decisions.get_draft(session, caller, case_id, run.id))


@router.get("/{run_id}", responses=error_responses(*_READING, DraftNotFoundError))
def get_refund_run(
    case_id: UUID, run_id: UUID, caller: CurrentCaller, session: SessionDep
) -> DraftResponse:
    """How far it is, and the drafted outcome. It is also in the list of drafts of the case.

    The outcome is accepted or rejected like every draft, through the routes of drafts.
    """
    view = draft_decisions.get_draft(session, caller, case_id, run_id, kind=RunKind.REFUND)
    return draft_response(view)


@router.post(
    "/{run_id}/stop",
    responses=error_responses(
        *_READING,
        CasePermissionError,
        DraftNotFoundError,
        RefundApprovedError,
        RunFinishedError,
        ServiceBusyError,
        ConcurrentUpdateError,
    ),
)
def stop_refund_run(
    case_id: UUID, run_id: UUID, caller: CurrentCaller, session: SessionDep
) -> RefundRunStoppedResponse:
    """Stop it for good: whoever started it, the agent who has the case now, and managers.

    It counts at once for everything that has not begun. A request that still waits is
    withdrawn too, if you may do that. An approved refund cannot be stopped any more.
    """
    return stopped_response(refund_runs.stop_run(session, caller, case_id, run_id))
