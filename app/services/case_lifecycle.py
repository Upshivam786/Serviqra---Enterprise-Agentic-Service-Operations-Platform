"""Changing a case's status: progress, escalation, closing and reopening (FR-005, FR-008).

case_policy decides which changes are allowed and to whom. This module writes
the case, its history, any reason or summary, and the audit record in one
transaction. The case version protects against simultaneous changes: the
second to save finds that it moved on and is refused with a 409.

System-only changes are not offered here; no user operation reaches them.
"""

from uuid import UUID, uuid4

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import (
    Case,
    CaseContentKind,
    CaseEvent,
    CaseEventContent,
    CaseEventType,
    CaseStatus,
    CaseVisibility,
)
from app.models.case import MAX_REASON_LENGTH, MAX_TEXT_LENGTH
from app.repositories import approvals as approval_repository
from app.repositories import cases as case_repository
from app.repositories import support_teams as team_repository
from app.services import audit, case_policy
from app.services.approval_policy import OPEN_STATUSES
from app.services.case_assignment import (
    add_assignment_events,
    assignment_details,
    case_change,
    lock_eligibility,
)
from app.services.case_policy import CallerContext, CaseFacts, Operation
from app.services.cases import is_valid_text
from app.services.errors import (
    CaseNotFoundError,
    InactiveTeamError,
    InvalidContentError,
    NotFoundError,
    PermissionDeniedError,
    StaleCaseError,
    UnexpectedContentError,
)

_EVENT_TYPES = {
    Operation.CHANGE_STATUS: CaseEventType.STATUS_CHANGED,
    Operation.ESCALATE: CaseEventType.STATUS_CHANGED,
    Operation.CONFIRM_CLOSURE: CaseEventType.CLOSURE_CONFIRMED,
    Operation.REOPEN: CaseEventType.REOPENED,
}
_AUDIT_ACTIONS = {
    Operation.CHANGE_STATUS: "case.status_changed",
    Operation.ESCALATE: "case.escalated",
    Operation.CONFIRM_CLOSURE: "case.closure_confirmed",
    Operation.REOPEN: "case.reopened",
}


def possible_changes(session: Session, caller: CallerContext, case: Case) -> list[CaseStatus]:
    """What change_status would accept from this caller now, for a page that offers it.

    Only a help: change_status decides again, on what is true by then.
    """
    is_open = approval_repository.has_request(session, OPEN_STATUSES, case_id=case.id)
    return [
        status
        for status in CaseStatus
        if case_policy.deny_transition(
            caller,
            CaseFacts.of(case),
            status,
            Operation.CHANGE_STATUS,
            has_open_approval=is_open,
            has_content=True,  # it can still be written
        )
        is None
    ]


def change_status(
    session: Session,
    caller: CallerContext,
    case_id: UUID,
    *,
    version: int,
    status: CaseStatus,
    resolution_summary: str | None = None,
) -> Case:
    """Any change without an operation of its own. Resolving needs a summary."""
    return _transition(
        session, caller, case_id, version, status, Operation.CHANGE_STATUS, resolution_summary
    )


def escalate_case(
    session: Session, caller: CallerContext, case_id: UUID, *, version: int, reason: str
) -> Case:
    return _transition(
        session, caller, case_id, version, CaseStatus.ESCALATED, Operation.ESCALATE, reason
    )


def confirm_closure(
    session: Session, caller: CallerContext, case_id: UUID, *, version: int
) -> Case:
    """The customer agrees that their resolved case is finished (D8, D17)."""
    return _transition(
        session, caller, case_id, version, CaseStatus.CLOSED, Operation.CONFIRM_CLOSURE
    )


def reopen_case(
    session: Session, caller: CallerContext, case_id: UUID, *, version: int, reason: str
) -> Case:
    """Return a closed case to work, unassigned if its assignee is no longer eligible (D16)."""
    return _transition(
        session, caller, case_id, version, CaseStatus.IN_PROGRESS, Operation.REOPEN, reason
    )


def _transition(
    session: Session,
    caller: CallerContext,
    case_id: UUID,
    version: int,
    to_status: CaseStatus,
    operation: Operation,
    text: str | None = None,
) -> Case:
    case = case_repository.get_any(session, case_id)
    if case is None:
        raise CaseNotFoundError
    from_status = case.status
    kind = case_policy.required_content(from_status, to_status, operation)
    denial = case_policy.deny_transition(
        caller,
        CaseFacts.of(case),
        to_status,
        operation,
        # Read after the case: a request made later changes its version.
        has_open_approval=approval_repository.has_request(session, OPEN_STATUSES, case_id=case.id),
        has_content=text is not None and bool(text.strip()),
    )
    if isinstance(denial, NotFoundError | PermissionDeniedError):
        raise denial
    # Before any other denial: an outdated view of the case explains those best.
    if case.version != version:
        raise StaleCaseError
    if denial:
        raise denial
    if kind is None and text is not None:
        raise UnexpectedContentError  # rather than silently dropping it
    if kind is not None and not is_valid_text(text, _max_length(kind)):
        raise InvalidContentError

    old_team_id, old_assignee_id = case.team_id, case.assigned_to_user_id
    with case_change(session):
        if operation is Operation.REOPEN:
            case.team_id, case.assigned_to_user_id = _assignment_after_reopening(session, case)

        content_id = uuid4() if kind else None
        case.status = to_status
        if to_status is CaseStatus.RESOLVED:
            case.resolved_at = func.now()
            case.resolution_content_id = content_id
            case.resolution_content_kind = kind.value
        elif to_status is CaseStatus.CLOSED:
            case.closed_at = func.now()  # the resolution stays
        else:
            case.resolved_at = case.closed_at = None
            case.resolution_content_id = case.resolution_content_kind = None
        # Checks and increments the version; waits for a simultaneous change first.
        session.flush()

        event = CaseEvent(
            case_id=case.id,
            actor_user_id=caller.user_id,
            event_type=_EVENT_TYPES[operation],
            visibility=CaseVisibility.CUSTOMER,  # customers see every status
            from_status=from_status,
            to_status=to_status,
        )
        session.add(event)
        if kind:
            session.add(
                CaseEventContent(
                    id=content_id,
                    event=event,
                    kind=kind,
                    visibility=CaseVisibility.CUSTOMER
                    if kind is CaseContentKind.RESOLUTION_SUMMARY
                    else CaseVisibility.INTERNAL,
                    body=text,
                )
            )
        session.flush()
        add_assignment_events(session, caller, case, old_team_id, old_assignee_id)

        # Never the reason or the summary: the history holds those.
        details = {"from_status": from_status.value, "to_status": to_status.value}
        if operation is Operation.REOPEN:
            details |= assignment_details(case, old_team_id, old_assignee_id)
        if case_policy.is_privileged(operation):
            details["privileged"] = True
        audit.record(
            session,
            action=_AUDIT_ACTIONS[operation],
            entity_type="case",
            entity_id=case.id,
            actor_user_id=caller.user_id,
            details=details,
        )
        session.refresh(case, ["updated_at", "resolved_at", "closed_at"])  # set by the database
    return case


def _max_length(kind: CaseContentKind) -> int:
    return MAX_TEXT_LENGTH if kind is CaseContentKind.RESOLUTION_SUMMARY else MAX_REASON_LENGTH


def _assignment_after_reopening(session: Session, case: Case) -> tuple[UUID | None, UUID | None]:
    """D16: the team and assignee, as far as both could still be assigned today.

    An agent may leave a team, or be deactivated, once their cases are closed.
    Then the case goes to its team's queue, or to triage if the team is inactive.
    """
    team_id, assignee_id = case.team_id, case.assigned_to_user_id
    if team_id is None:
        return None, None
    if assignee_id is None:
        denial = case_policy.deny_team(bool(team_repository.lock_team(session, team_id)))
    else:
        denial = case_policy.deny_eligibility(lock_eligibility(session, team_id, assignee_id))
    if denial is None:
        return team_id, assignee_id
    if isinstance(denial, InactiveTeamError):
        return None, None
    return team_id, None
