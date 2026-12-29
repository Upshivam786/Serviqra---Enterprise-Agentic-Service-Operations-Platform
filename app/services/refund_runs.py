"""A run of the AI that asks a manager for a refund (Phase 6 design, sections 1 to 6).

Only the assigned support agent starts one. The run has their rights and no others.
It moves no money: a manager decides about its request, which is the truth about the
decision. While that is open, no worker has the run.
"""

from uuid import UUID

from sqlalchemy.orm import Session

from app.models import ApprovalRequest, Case, DraftRun, DraftRunStatus, DraftStep, RunKind
from app.repositories import approvals as approval_repository
from app.repositories import cases as case_repository
from app.services import approvals, drafts
from app.services.approval_policy import ApprovalRules
from app.services.case_assignment import case_change
from app.services.case_policy import CallerContext
from app.services.draft_limits import DraftLimits
from app.services.drafts import Claim, DraftModel
from app.services.errors import AgentActionsOffError


def request_refund_run(
    session: Session,
    caller: CallerContext,
    case_id: UUID,
    model: DraftModel | None,
    limits: DraftLimits,
    rules: ApprovalRules | None,
) -> DraftRun:
    """The unfinished refund run of the case, or a new one. `rules` is None while this is off.

    What can be known without a model is checked here already, so that a run which could
    only be refused is never started or paid for.
    """
    drafts.check_access(session, caller, case_repository.get_any(session, case_id))
    if rules is None:
        raise AgentActionsOffError

    def check(current: CallerContext, case: Case) -> None:
        approvals.check_refund(session, current, rules, case.id, version=case.version)

    return drafts.request_run(session, caller, case_id, model, limits, RunKind.REFUND, check=check)


def its_request(session: Session, claim: Claim) -> ApprovalRequest | None:
    """What the run asked for, as it is now. This alone tells whether and how it goes on."""
    run = claim.lock(session)
    if run.approval_request_id is None:
        return None
    return approval_repository.get_any(session, run.approval_request_id)


def pause(session: Session, claim: Claim) -> None:
    """Let go of a run that has asked. It uses nothing until its request has ended."""
    with case_change(session):
        run = claim.lock(session)
        run.status, run.step = DraftRunStatus.WAITING_FOR_APPROVAL, DraftStep.WAIT
        run.next_attempt_at = None
        run.worked_ms = claim.worked_now()
        run.attempts = 0  # of the part after the pause, which must not fail for the first one
