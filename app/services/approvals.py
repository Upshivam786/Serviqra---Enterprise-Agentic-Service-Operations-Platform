"""Proposing, reading, deciding and cancelling approval requests (FR-005, FR-028, FR-032 to FR-034).

approval_policy decides who may do what. This module writes the request, the
case, its history and the audit records in one transaction. Proposing moves
the case to waiting for approval; every way of ending a request must go
through `finish`, which releases the case again (D25).

The reason and the decision note are stored with the request only: never in
history, audit records or logs.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import (
    ApprovalAction,
    ApprovalRequest,
    ApprovalStatus,
    Case,
    CaseEvent,
    CaseEventType,
    CaseStatus,
    CaseVisibility,
    DraftRunStatus,
    Order,
    RefundReason,
    RunKind,
)
from app.models.case import MAX_REASON_LENGTH
from app.repositories import approvals as approval_repository
from app.repositories import cases as case_repository
from app.repositories import drafts as draft_repository
from app.repositories import orders as order_repository
from app.services import approval_policy, audit, case_changes, case_policy
from app.services.approval_policy import OPEN_STATUSES, ApprovalRules, OrderFacts, RequestFacts
from app.services.caller import load_caller_context, reload_caller_context
from app.services.case_assignment import case_change
from app.services.case_changes import Changes
from app.services.case_policy import CallerContext, CaseFacts
from app.services.cases import is_valid_text
from app.services.errors import (
    ApprovalNotFoundError,
    ApprovalOpenError,
    CaseChangedError,
    CaseNotFoundError,
    InvalidContentError,
    MissingContentError,
    NotFoundError,
    PermissionDeniedError,
    RunEndedError,
    StaleCaseError,
)


@dataclass(frozen=True)
class ApprovalView:
    request: ApprovalRequest
    now: datetime  # the database's time, by which the request may be overdue


@dataclass(frozen=True)
class RequestContext:
    """What is not in the request itself, but belongs next to it for whoever decides."""

    run_id: UUID | None  # of the AI, if it asked for the person
    changes: Changes  # of the case, until the request was decided


@dataclass(frozen=True)
class ApprovalPage:
    requests: Sequence[ApprovalRequest]
    total: int  # of the matching requests this caller may read, never of all
    now: datetime


def check_refund(
    session: Session,
    caller: CallerContext,
    rules: ApprovalRules,
    case_id: UUID,
    *,
    version: int,
    reason_code: RefundReason | None = None,
) -> None:
    """Raise what `propose_refund` would raise now. Changes nothing.

    Without a reason, everything is checked that does not depend on it.
    """
    _check_proposal(session, caller, rules, case_id, version, reason_code)


def _check_proposal(
    session: Session,
    caller: CallerContext,
    rules: ApprovalRules,
    case_id: UUID,
    version: int,
    reason_code: RefundReason | None,
) -> tuple[Case, CaseFacts, OrderFacts]:
    denial = approval_policy.deny_access(caller)
    if denial:
        raise denial
    case = case_repository.get_any(session, case_id)
    if case is None:
        raise CaseNotFoundError
    facts = CaseFacts.of(case)
    denial = approval_policy.deny_propose(
        caller,
        facts,
        has_open_request=approval_repository.has_request(
            session, OPEN_STATUSES, case_id=case.id, order_id=case.order_id
        ),
    )
    if isinstance(denial, NotFoundError | PermissionDeniedError):
        raise denial
    # Before any other denial: an outdated view of the case explains those best.
    if case.version != version:
        raise StaleCaseError
    if denial:
        raise denial
    order = order_repository.get_any(session, case.order_id) if case.order_id else None
    order_facts = OrderFacts.of(order) if order else None
    if reason_code is None:  # any that fits
        is_delivered = order_facts is not None and order_facts.delivered_at is not None
        reason_code = RefundReason.RETURN if is_delivered else RefundReason.NOT_DELIVERED
    denial = approval_policy.deny_refund(caller, order_facts, reason_code, rules)
    if denial:
        raise denial
    return case, facts, order_facts


def propose_refund(
    session: Session,
    caller: CallerContext,
    rules: ApprovalRules,
    case_id: UUID,
    *,
    version: int,
    reason_code: RefundReason,
    reason: str,
    run_id: UUID | None = None,
) -> ApprovalView:
    """Ask for a refund of the case's order. The amount and currency are the order's (D19).

    `run_id` is the run of the AI that asks for the caller. The run and its request are
    linked here, in one transaction, so that a run that was ended can never still ask.
    """
    case, facts, order_facts = _check_proposal(
        session, caller, rules, case_id, version, reason_code
    )
    if not reason.strip():
        raise MissingContentError
    if not is_valid_text(reason, MAX_REASON_LENGTH):
        raise InvalidContentError

    with case_change(session):
        # Checks and increments the version; waits for a simultaneous change first.
        case.status = CaseStatus.WAITING_FOR_APPROVAL
        session.flush()
        # The case is as it was, but the caller may have lost their role while waiting.
        caller = reload_caller_context(session, caller)
        if caller is None:
            raise CaseNotFoundError
        denial = approval_policy.deny_propose(
            caller, facts, has_open_request=False
        ) or approval_policy.deny_refund(caller, order_facts, reason_code, rules)
        if denial:
            raise denial

        now = case_repository.clock(session)
        overdue_after, expires_at = approval_policy.deadlines(now, rules)
        request = ApprovalRequest(
            action_type=ApprovalAction.CREATE_REFUND_REQUEST,
            action_payload={"reason_code": reason_code.value},
            case_id=case.id,
            order_id=case.order_id,
            amount=order_facts.amount,
            currency=order_facts.currency,
            reason=reason,
            outside_window=approval_policy.is_outside_window(
                order_facts, reason_code, case.created_at
            ),
            requested_by_user_id=caller.user_id,
            created_at=now,
            overdue_after=overdue_after,
            expires_at=expires_at,
        )
        session.add(request)
        try:
            session.flush()
        except IntegrityError as exc:
            if exc.orig.diag.constraint_name in approval_repository.OPEN_REQUEST_INDEXES:
                # Someone proposed a refund of the same order on another case meanwhile.
                raise ApprovalOpenError from None
            raise
        if run_id is not None:
            _link_run(session, run_id, request)
        asked = CaseEventType.APPROVAL_REQUESTED
        _record(session, request, asked, "approval.proposed", caller, now, run_id=run_id)
        _record_case_move(session, case, facts.status, request, now)
    return ApprovalView(request=request, now=now)


def _link_run(session: Session, run_id: UUID, request: ApprovalRequest) -> None:
    run = draft_repository.lock_run(session, run_id)
    if (
        run is None
        or run.kind is not RunKind.REFUND
        or run.status is not DraftRunStatus.RUNNING
        or run.approval_request_id is not None
        or (run.case_id, run.requested_by_user_id)
        != (request.case_id, request.requested_by_user_id)
    ):
        raise RunEndedError
    run.approval_request_id = request.id
    session.flush()


def cancel_request(session: Session, caller: CallerContext, request_id: UUID) -> ApprovalView:
    """Withdraw a pending request and release its case."""
    denial = approval_policy.deny_access(caller)
    if denial:
        raise denial
    # Checked before locking too, so nobody can hold up a request they may not cancel.
    request = approval_repository.get_any(session, request_id)
    if request is None:
        raise ApprovalNotFoundError
    case = case_repository.get_any(session, request.case_id)
    denial = approval_policy.deny_cancel(caller, CaseFacts.of(case), RequestFacts.of(request))
    if denial:
        raise denial

    with case_change(session):
        case = case_repository.lock(session, request.case_id)
        request = approval_repository.lock(session, request_id)
        caller = reload_caller_context(session, caller)
        if caller is None:
            raise ApprovalNotFoundError
        denial = approval_policy.deny_cancel(caller, CaseFacts.of(case), RequestFacts.of(request))
        if denial:
            raise denial
        now = case_repository.clock(session)
        request.cancelled_by_user_id = caller.user_id
        finish(session, request, case, ApprovalStatus.CANCELLED, "approval.cancelled", caller, now)
    return ApprovalView(request=request, now=now)


def approve_request(
    session: Session,
    caller: CallerContext,
    rules: ApprovalRules,
    request_id: UUID,
    *,
    note: str | None = None,
    seen_changes: str | None = None,
) -> ApprovalView:
    """Allow the action to run. Nothing about the case or the order changes yet.

    `seen_changes` is the marker of the warning that the person was shown (D111).

    Use refunds.approve_and_refund, which also runs it.
    """
    return _decide(session, caller, rules, request_id, note, seen_changes, approve=True)


def reject_request(
    session: Session,
    caller: CallerContext,
    rules: ApprovalRules,
    request_id: UUID,
    *,
    note: str,
    seen_changes: str | None = None,
) -> ApprovalView:
    """Refuse the action for good and release its case."""
    return _decide(session, caller, rules, request_id, note, seen_changes, approve=False)


def _decide(
    session: Session,
    caller: CallerContext,
    rules: ApprovalRules,
    request_id: UUID,
    note: str | None,
    seen_changes: str | None,
    *,
    approve: bool,
) -> ApprovalView:
    denial = approval_policy.deny_access(caller)
    if denial:
        raise denial
    note = note if note and note.strip() else None

    def check(caller: CallerContext, request: ApprovalRequest, case: Case, order: Order) -> None:
        facts, request_facts = CaseFacts.of(case), RequestFacts.of(request)
        proposer = load_caller_context(session, request.requested_by_user_id)
        denial = approval_policy.deny_decision(
            caller,
            facts,
            request_facts,
            rules,
            case_repository.clock(session),
            approve=approve,
            has_note=note is not None,
            unmet=approval_policy.deny_execution(
                facts, request_facts, OrderFacts.of(order), proposer, rules
            ),
        )
        if denial:
            raise denial
        context = context_of(session, [request])[request.id]
        # No person looked at the case before the AI asked, so whoever decides must have.
        if context.run_id is not None and context.changes.marker != seen_changes:
            raise CaseChangedError

    # Checked before locking too, so nobody can hold up a request they may not decide.
    request = approval_repository.get_any(session, request_id)
    if request is None:
        raise ApprovalNotFoundError
    case = case_repository.get_any(session, request.case_id)
    check(caller, request, case, order_repository.get_any(session, request.order_id))
    if note is not None and not is_valid_text(note, MAX_REASON_LENGTH):
        raise InvalidContentError

    with case_change(session):
        case = case_repository.lock(session, request.case_id)
        request = approval_repository.lock(session, request_id)
        order = order_repository.lock(session, request.order_id)
        caller = reload_caller_context(session, caller)
        if caller is None:
            raise ApprovalNotFoundError
        check(caller, request, case, order)
        now = case_repository.clock(session)
        request.decided_by_user_id = caller.user_id
        request.decided_at = now
        request.decision_note = note
        decided = CaseEventType.APPROVAL_DECIDED
        if approve:
            request.status = ApprovalStatus.APPROVED
            request.start_by = now + rules.start_within
            session.flush()
            _record(session, request, decided, "approval.approved", caller, now)
        else:
            status, action = ApprovalStatus.REJECTED, "approval.rejected"
            finish(session, request, case, status, action, caller, now, event_type=decided)
    return ApprovalView(request=request, now=now)


def expire_request(session: Session, request_id: UUID) -> bool:
    """End a pending request nobody decided in time, and release its case (D21, D25)."""
    with case_change(session):
        request = approval_repository.get_any(session, request_id)
        if request is None:
            raise ApprovalNotFoundError
        case = case_repository.lock(session, request.case_id)
        request = approval_repository.lock(session, request_id)
        now = case_repository.clock(session)
        if request.status is not ApprovalStatus.PENDING or not approval_policy.is_expired(
            request.expires_at, now
        ):
            return False  # decided or cancelled meanwhile
        finish(session, request, case, ApprovalStatus.EXPIRED, "approval.expired", None, now)
    return True


def mark_overdue(session: Session, request_id: UUID) -> bool:
    """Record once that a pending request is overdue. Its case does not change (FR-039)."""
    with case_change(session):
        request = approval_repository.lock(session, request_id)
        now = case_repository.clock(session)
        if (
            request is None
            or request.overdue_recorded_at is not None
            or not approval_policy.is_overdue(request.status, request.overdue_after, now)
        ):
            return False
        request.overdue_recorded_at = now
        session.flush()
        record_audit(session, request, "approval.overdue", None)
    return True


def finish(
    session: Session,
    request: ApprovalRequest,
    case: Case,
    status: ApprovalStatus,
    action: str,
    caller: CallerContext | None,
    now: datetime,
    *,
    event_type: CaseEventType = CaseEventType.APPROVAL_FINISHED,
) -> None:
    """End a request whose case and row are locked, and release the case (D25).

    A case that was escalated meanwhile stays escalated: only a manager moves it on (D6).
    """
    from_status = case.status
    releases = from_status is CaseStatus.WAITING_FOR_APPROVAL
    if releases:
        denial = case_policy.deny_system_transition(CaseFacts.of(case), CaseStatus.IN_PROGRESS)
        if denial:
            raise denial
        case.status = CaseStatus.IN_PROGRESS
    request.status = status
    request.finished_at = now
    session.flush()
    _record(session, request, event_type, action, caller, now)
    if releases:
        _record_case_move(session, case, from_status, request, now)


def _record(
    session: Session,
    request: ApprovalRequest,
    event_type: CaseEventType,
    action: str,
    caller: CallerContext | None,
    now: datetime,
    *,
    run_id: UUID | None = None,
) -> None:
    """Staff history and the audit record. No caller means that the system acted.

    With `run_id` the AI acted for the caller, and both records say so.
    """
    actor_user_id = caller.user_id if caller else None
    by_ai = {"run_id": str(run_id)} if run_id else {}
    session.add(
        CaseEvent(
            case_id=request.case_id,
            actor_user_id=actor_user_id,
            event_type=event_type,
            visibility=CaseVisibility.INTERNAL,  # customers never see requests
            occurred_at=now,
            details={
                "approval_id": str(request.id),
                "action": request.action_type,
                "status": request.status.value,
            }
            | by_ai,
        )
    )
    session.flush()  # before the status change it causes
    record_audit(session, request, action, actor_user_id, run_id=run_id)


def record_audit(
    session: Session,
    request: ApprovalRequest,
    action: str,
    actor_user_id: UUID | None,
    *,
    run_id: UUID | None = None,
) -> None:
    """Identifiers, amounts, states and codes only: never the reason or the note."""
    run = {"attempt": request.attempts} if request.attempts else {}
    if request.failure_code:
        run["failure_code"] = request.failure_code
    if run_id:
        run |= {"asked_by": "ai", "run_id": str(run_id)}
    audit.record(
        session,
        action=action,
        entity_type="approval_request",
        entity_id=request.id,
        actor_user_id=actor_user_id,
        details={
            "case_id": str(request.case_id),
            "order_id": str(request.order_id),
            "action": request.action_type,
            "reason_code": request.action_payload["reason_code"],
            "amount": str(request.amount),
            "currency": request.currency,
            "status": request.status.value,
            "simulated": True,
            **run,
        },
    )


def _record_case_move(
    session: Session, case: Case, from_status: CaseStatus, request: ApprovalRequest, now: datetime
) -> None:
    """The system, not a person, moved the case: both records have no actor."""
    session.add(
        CaseEvent(
            case_id=case.id,
            event_type=CaseEventType.STATUS_CHANGED,
            visibility=CaseVisibility.CUSTOMER,  # customers see every status
            from_status=from_status,
            to_status=case.status,
            occurred_at=now,
        )
    )
    audit.record(
        session,
        action="case.status_changed",
        entity_type="case",
        entity_id=case.id,
        details={
            "from_status": from_status.value,
            "to_status": case.status.value,
            "approval_id": str(request.id),
        },
    )


def list_requests(
    session: Session,
    caller: CallerContext,
    rules: ApprovalRules,
    limit: int,
    offset: int,
    *,
    status: ApprovalStatus | None = None,
    case_id: UUID | None = None,
) -> ApprovalPage:
    denial = approval_policy.deny_access(caller)
    if denial:
        raise denial
    scope = approval_policy.approval_scope(caller)
    now = case_repository.clock(session)
    filters = {"now": now, "max_attempts": rules.max_attempts, "status": status, "case_id": case_id}
    requests: Sequence[ApprovalRequest] = []
    total = 0
    if scope.every_request:
        requests, total = approval_repository.list_all(session, limit, offset, **filters)
    elif scope.assignee_id is not None:
        requests, total = approval_repository.list_for_assignee(
            session, scope.assignee_id, limit, offset, **filters
        )
    _record_read(
        session,
        caller,
        "approval.listed",
        {
            "limit": limit,
            "offset": offset,
            "status": status.value if status else None,
            "case_id": str(case_id) if case_id else None,
            "approval_ids": [str(request.id) for request in requests],
        },
    )
    return ApprovalPage(requests=requests, total=total, now=now)


def get_request(session: Session, caller: CallerContext, request_id: UUID) -> ApprovalView:
    denial = approval_policy.deny_access(caller)
    if denial:
        raise denial
    request = approval_repository.get_any(session, request_id)
    _record_read(
        session, caller, "approval.viewed", {"found": request is not None}, entity_id=request_id
    )
    if request is None:
        raise ApprovalNotFoundError
    case = case_repository.get_any(session, request.case_id)
    denial = approval_policy.deny_view(caller, CaseFacts.of(case))
    if denial:
        raise denial
    return ApprovalView(request=request, now=case_repository.clock(session))


def context_of(session: Session, requests: Sequence[ApprovalRequest]) -> dict[UUID, RequestContext]:
    """By the ID of the request. Only for requests that the caller may read."""
    runs = draft_repository.runs_that_asked(session, [request.id for request in requests])
    ends = {request: request.decided_at or request.finished_at for request in requests}
    changes = case_changes.since(session, ends)
    return {id_: RequestContext(runs.get(id_), found) for id_, found in changes.items()}


def _record_read(
    session: Session,
    caller: CallerContext,
    action: str,
    details: dict,
    entity_id: UUID | None = None,
) -> None:
    if not case_policy.read_requires_audit(caller):
        return
    # Committed before returning: if this fails, nothing is released.
    audit.record(
        session,
        action=action,
        entity_type="approval_request",
        entity_id=entity_id,
        actor_user_id=caller.user_id,
        details=details,
    )
    session.commit()
