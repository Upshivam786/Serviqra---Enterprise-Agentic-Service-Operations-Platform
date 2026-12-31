"""A run of the AI that asks a manager for a refund (Phase 6 design, sections 1 to 6).

Only the assigned support agent starts one. The run has their rights and no others.
It moves no money: a manager decides about its request, which is the truth about the
decision. While that is open, no worker has the run.
"""

from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID, uuid5

from sqlalchemy.orm import Session

from app.core.config import AgentActions, Settings
from app.models import (
    ApprovalRequest,
    ApprovalStatus,
    Case,
    DraftRun,
    DraftRunStatus,
    DraftStep,
    RunKind,
)
from app.repositories import approvals as approval_repository
from app.repositories import cases as case_repository
from app.repositories import drafts as draft_repository
from app.services import approval_policy, approvals, draft_policy, drafts
from app.services.approval_policy import ApprovalRules, RequestFacts
from app.services.caller import reload_caller_context
from app.services.case_assignment import case_change, one_transaction
from app.services.case_policy import CallerContext, CaseFacts
from app.services.draft_limits import DraftLimits
from app.services.drafts import Claim, DraftModel
from app.services.errors import (
    AgentActionsOffError,
    CaseNotFoundError,
    DraftNotFoundError,
    RefundApprovedError,
    RunFinishedError,
)

TOOL = "create_refund_request"
_APPROVED = {ApprovalStatus.APPROVED, ApprovalStatus.EXECUTING, ApprovalStatus.EXECUTED}


class AfterStop(StrEnum):
    """What became of the request to the manager when its run was stopped."""

    NOT_ASKED = "not_asked"
    WITHDRAWN = "withdrawn"
    WITH_MANAGERS = "with_managers"  # not withdrawn, because this person may not do that
    ENDED = "ended"  # before, without a refund


@dataclass(frozen=True)
class StoppedRun:
    run: DraftRun
    request: AfterStop


def refund_rules(settings: Settings) -> ApprovalRules | None:
    """None while the AI may not ask for refunds."""
    is_on = settings.agent_actions is AgentActions.ON
    return ApprovalRules.of(settings) if is_on else None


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


def request_key(run_id: UUID) -> UUID:
    """The ID of the one call that asks a manager: the same however often it is repeated."""
    return uuid5(run_id, TOOL)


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


def stop_run(session: Session, caller: CallerContext, case_id: UUID, run_id: UUID) -> StoppedRun:
    """End a run for good. A request that waits is withdrawn, if the person may do that.

    Works while the AI is switched off too. Stopping a stopped run changes nothing.
    """
    # Checked before locking too, so nobody can hold up a case that is not theirs.
    _run_to_stop(session, caller, case_repository.get_any(session, case_id), run_id)
    with one_transaction(session):
        # The request to a manager is made while its case is locked. So from here on it
        # is either there and seen, or it finds the run stopped and is not made.
        case = case_repository.lock(session, case_id)
        current = reload_caller_context(session, caller)
        if current is None:
            raise CaseNotFoundError
        run = _run_to_stop(session, current, case, run_id)
        request = None
        if run.approval_request_id is not None:
            request = approval_repository.lock(session, run.approval_request_id)
        run = draft_repository.lock_run(session, run_id)
        # Whoever started the run may have lost the case since. Then they only end the run,
        # and learn nothing about what the managers decided.
        sees_request = approval_policy.deny_view(current, CaseFacts.of(case)) is None
        if run.finished_at is None:
            if request is not None and sees_request:
                _withdraw(session, current, case, request)
            drafts.end(session, run, DraftRunStatus.STOPPED, stopped_by=current.user_id)
        elif run.status is not DraftRunStatus.STOPPED:
            raise RunFinishedError
    return StoppedRun(run, _after_stop(request, sees_request=sees_request))


def _withdraw(
    session: Session, caller: CallerContext, case: Case, request: ApprovalRequest
) -> None:
    if request.status in _APPROVED:
        raise RefundApprovedError
    if request.status is ApprovalStatus.PENDING:
        facts = CaseFacts.of(case), RequestFacts.of(request)
        if approval_policy.deny_cancel(caller, *facts) is None:
            approvals.cancel_request(session, caller, request.id)


def _run_to_stop(
    session: Session, caller: CallerContext, case: Case | None, run_id: UUID
) -> DraftRun:
    if case is None:
        raise CaseNotFoundError
    run = draft_repository.run_of(session, case.id, run_id)
    if run is not None and run.kind is not RunKind.REFUND:
        run = None
    denial = draft_policy.deny_stop(caller, CaseFacts.of(case), run and run.requested_by_user_id)
    if denial:
        raise denial
    if run is None:
        raise DraftNotFoundError
    return run


def _after_stop(request: ApprovalRequest | None, *, sees_request: bool) -> AfterStop:
    if request is None:
        return AfterStop.NOT_ASKED
    if not sees_request:
        return AfterStop.WITH_MANAGERS
    if request.status is ApprovalStatus.CANCELLED:
        return AfterStop.WITHDRAWN
    return AfterStop.WITH_MANAGERS if request.finished_at is None else AfterStop.ENDED
