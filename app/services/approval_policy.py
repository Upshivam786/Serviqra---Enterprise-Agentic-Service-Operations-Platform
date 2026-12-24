"""Who may propose, read, decide and cancel an approval request: pure decisions, no I/O.

Built like case_policy, which still decides everything about cases: who has
which relation to a case, and which status changes the system may make.

`deny_*` functions return the error to raise, or None when the action is
allowed, in the same order: not visible -> 404, relation not allowed -> 403,
state -> 409, values -> 422. Customers are refused with a 403 before anything
is looked up, so they cannot learn whether a request exists.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from app.models import ApprovalStatus, CaseStatus, RefundReason, RoleName
from app.services import case_policy
from app.services.case_policy import Actor, CallerContext, CaseFacts
from app.services.errors import (
    AlreadyDecidedError,
    AlreadyRefundedError,
    AmountOverLimitError,
    ApprovalExpiredError,
    ApprovalNotFoundError,
    ApprovalOpenError,
    ApproverNotEligibleError,
    CaseClosedError,
    CaseNotFoundError,
    CasePermissionError,
    CaseWithoutOrderError,
    DomainError,
    InvalidTransitionError,
    MissingContentError,
    NotRefundableError,
    OrderChangedError,
    OwnProposalError,
    ProposerNotEligibleError,
    UnsupportedCurrencyError,
)

# Not finished: the case waits for these, and they count as a refund of the order.
OPEN_STATUSES = frozenset(
    {ApprovalStatus.PENDING, ApprovalStatus.APPROVED, ApprovalStatus.EXECUTING}
)
CURRENCY = "INR"  # the limits are amounts in this currency (D19)

# Calendar days after delivery, from `return_window` and `damaged` in data/policies.json.
WINDOW_DAYS = {RefundReason.RETURN: 30, RefundReason.DAMAGED_OR_INCORRECT: 7}


@dataclass(frozen=True)
class ApprovalRules:
    """The adjustable limits, deadlines and retries (D20, D21, D31), validated by the settings."""

    agent_limit: Decimal
    manager_limit: Decimal
    overdue_after: timedelta
    expires_after: timedelta
    start_within: timedelta
    claim: timedelta  # how long one attempt belongs to one process
    max_attempts: int
    retry_delays: tuple[timedelta, ...]  # after the first attempt, the second, ...

    @classmethod
    def of(cls, settings: Any) -> "ApprovalRules":
        return cls(
            agent_limit=settings.refund_agent_limit,
            manager_limit=settings.refund_manager_limit,
            overdue_after=timedelta(hours=settings.approval_overdue_hours),
            expires_after=timedelta(hours=settings.approval_expiry_hours),
            start_within=timedelta(hours=settings.approval_start_hours),
            claim=timedelta(seconds=settings.refund_claim_seconds),
            max_attempts=settings.refund_max_attempts,
            retry_delays=tuple(
                timedelta(seconds=delay) for delay in settings.refund_retry_delays_seconds
            ),
        )


@dataclass(frozen=True)
class OrderFacts:
    customer_id: UUID
    amount: Decimal
    currency: str
    refunded: bool
    delivered_at: datetime | None

    @classmethod
    def of(cls, order: Any) -> "OrderFacts":
        return cls(
            customer_id=order.customer_id,
            amount=order.amount,
            currency=order.currency,
            refunded=order.refunded,
            delivered_at=order.delivered_at,
        )


@dataclass(frozen=True)
class RequestFacts:
    requested_by_user_id: UUID
    status: ApprovalStatus
    amount: Decimal
    currency: str
    reason: RefundReason
    outside_window: bool
    expires_at: datetime

    @classmethod
    def of(cls, request: Any) -> "RequestFacts":
        return cls(
            requested_by_user_id=request.requested_by_user_id,
            status=ApprovalStatus(request.status),
            amount=request.amount,
            currency=request.currency,
            reason=RefundReason(request.action_payload["reason_code"]),
            outside_window=request.outside_window,
            expires_at=request.expires_at,
        )


# --- Reading --------------------------------------------------------------------


def deny_access(caller: CallerContext) -> DomainError | None:
    """Approval requests are for staff. Customers only see their case's status."""
    return None if caller.staff_roles else CasePermissionError()


@dataclass(frozen=True)
class ApprovalScope:
    """Which requests a caller may read. With no criterion set, none."""

    every_request: bool = False
    assignee_id: UUID | None = None  # requests on cases assigned to this user


def approval_scope(caller: CallerContext) -> ApprovalScope:
    if caller.staff_roles & case_policy.READ_ALL_ROLES:
        return ApprovalScope(every_request=True)
    if RoleName.SUPPORT_AGENT in caller.staff_roles:
        return ApprovalScope(assignee_id=caller.user_id)
    return ApprovalScope()


def deny_view(caller: CallerContext, case: CaseFacts) -> DomainError | None:
    """approval_scope for one request: must admit exactly the same requests (tested)."""
    readers = {Actor.ASSIGNEE, Actor.MANAGER, Actor.ADMINISTRATOR, Actor.AUDITOR}
    if case_policy.actors_for(caller, case) & readers:
        return None
    return ApprovalNotFoundError()


# --- Proposing ------------------------------------------------------------------


def deny_proposer(caller: CallerContext, case: CaseFacts) -> DomainError | None:
    """Only the assigned agent and managers propose, whatever the case's status."""
    actors = case_policy.actors_for(caller, case)
    if not actors:
        return CaseNotFoundError()
    return None if actors & {Actor.ASSIGNEE, Actor.MANAGER} else CasePermissionError()


def deny_propose(
    caller: CallerContext, case: CaseFacts, *, has_open_request: bool
) -> DomainError | None:
    """The assigned agent or a manager; on an escalated case only a manager (D6)."""
    denial = deny_proposer(caller, case)
    if denial:
        return denial
    is_manager = Actor.MANAGER in case_policy.actors_for(caller, case)
    if case.status is CaseStatus.ESCALATED and not is_manager:
        return CasePermissionError()
    if case.status is CaseStatus.CLOSED:
        return CaseClosedError()
    if has_open_request:
        return ApprovalOpenError()
    return case_policy.deny_system_transition(case, CaseStatus.WAITING_FOR_APPROVAL)


def proposal_limit(caller: CallerContext, rules: ApprovalRules) -> Decimal:
    is_manager = RoleName.MANAGER in caller.staff_roles
    return rules.manager_limit if is_manager else rules.agent_limit


def _reason_fits(order: OrderFacts, reason: RefundReason) -> bool:
    return (order.delivered_at is None) == (reason is RefundReason.NOT_DELIVERED)


def deny_refund(
    caller: CallerContext, order: OrderFacts | None, reason: RefundReason, rules: ApprovalRules
) -> DomainError | None:
    """Whether the case's order can be refunded at all, and by this caller's proposal."""
    if order is None:
        return CaseWithoutOrderError()
    if order.refunded:
        return AlreadyRefundedError()
    if order.currency != CURRENCY:
        return UnsupportedCurrencyError()
    if order.amount <= 0:
        return NotRefundableError()
    if not _reason_fits(order, reason):
        return NotRefundableError()
    if order.amount > proposal_limit(caller, rules):
        return AmountOverLimitError()
    return None


def is_outside_window(order: OrderFacts, reason: RefundReason, reported_at: datetime) -> bool:
    """Whether the return or damage report came later than the policy allows (D22).

    Counted in calendar days, in UTC. The report is the creation of the case.
    """
    days = WINDOW_DAYS.get(reason)
    if days is None or order.delivered_at is None:
        return False
    waited = reported_at.astimezone(UTC).date() - order.delivered_at.astimezone(UTC).date()
    return waited.days > days


def deadlines(created_at: datetime, rules: ApprovalRules) -> tuple[datetime, datetime]:
    """When a new request becomes overdue, and when it expires."""
    return created_at + rules.overdue_after, created_at + rules.expires_after


def is_overdue(status: ApprovalStatus, overdue_after: datetime, now: datetime) -> bool:
    return status is ApprovalStatus.PENDING and now >= overdue_after


# --- Ending a pending request ---------------------------------------------------


def deny_cancel(
    caller: CallerContext, case: CaseFacts, request: RequestFacts
) -> DomainError | None:
    """The proposer or a manager, while the request is pending.

    Deadlines do not matter: cancelling runs nothing, and it must always be
    possible to release the case (D25).
    """
    denial = deny_view(caller, case)
    if denial:
        return denial
    is_own = (
        Actor.ASSIGNEE in case_policy.actors_for(caller, case)
        and request.requested_by_user_id == caller.user_id
    )
    if RoleName.MANAGER not in caller.staff_roles and not is_own:
        return CasePermissionError()
    return None if request.status is ApprovalStatus.PENDING else AlreadyDecidedError()


def deny_execution(
    case: CaseFacts,
    request: RequestFacts,
    order: OrderFacts,
    proposer: CallerContext | None,
    rules: ApprovalRules,
) -> DomainError | None:
    """Whether what was proposed still holds: checked when approving, and again before
    running (D28). The facts are the current ones, never those from the proposal.

    `proposer` is None once they may not use cases at all.
    """
    if case.status not in (CaseStatus.WAITING_FOR_APPROVAL, CaseStatus.ESCALATED):
        return InvalidTransitionError()
    if order.refunded:
        return AlreadyRefundedError()
    if (
        order.customer_id != case.customer_id
        or (order.amount, order.currency) != (request.amount, request.currency)
        or not _reason_fits(order, request.reason)  # delivered after all, for example
    ):
        return OrderChangedError()
    if request.amount > rules.manager_limit:
        return AmountOverLimitError()  # lowered since: now above everyone's limit
    if (
        proposer is None
        or not proposer.staff_roles & {RoleName.SUPPORT_AGENT, RoleName.MANAGER}
        or request.amount > proposal_limit(proposer, rules)
    ):
        return ProposerNotEligibleError()
    return None


def is_expired(expires_at: datetime, now: datetime) -> bool:
    return now >= expires_at


def is_due_again(
    claimed_until: datetime | None, next_attempt_at: datetime | None, now: datetime
) -> bool:
    """Whether an executing request may be taken up: its claim ended, or its delay passed."""
    due = claimed_until or next_attempt_at
    return due is None or now >= due


def retry_at(attempts: int, now: datetime, rules: ApprovalRules) -> datetime | None:
    """When to try again after this many attempts, or None if none are left (D31)."""
    if attempts >= rules.max_attempts:
        return None
    return now + rules.retry_delays[attempts - 1]


def needs_attention(
    status: ApprovalStatus, attempts: int, claimed_until: datetime | None, rules: ApprovalRules
) -> bool:
    """Every attempt was used and the outcome is still unknown: a person must look (D32)."""
    return (
        status is ApprovalStatus.EXECUTING
        and attempts >= rules.max_attempts
        and claimed_until is None
    )


def is_too_late_to_start(start_by: datetime, now: datetime) -> bool:
    return now >= start_by


def deny_start(
    case: CaseFacts,
    request: RequestFacts,
    order: OrderFacts,
    *,
    proposer: CallerContext | None,
    approver: CallerContext | None,
    rules: ApprovalRules,
) -> DomainError | None:
    """Whether an approved request may still run, by the current facts."""
    denial = deny_execution(case, request, order, proposer, rules)
    if denial:
        return denial
    if (
        approver is None
        or RoleName.MANAGER not in approver.staff_roles
        or approver.user_id == request.requested_by_user_id
    ):
        return ApproverNotEligibleError()
    return None


def deny_decision(
    caller: CallerContext,
    case: CaseFacts,
    request: RequestFacts,
    rules: ApprovalRules,
    now: datetime,
    *,
    approve: bool,
    has_note: bool,
    unmet: DomainError | None,
) -> DomainError | None:
    """Approving and rejecting: a manager, but never their own proposal.

    `unmet` is the answer of deny_execution. It only prevents approving: a
    request that no longer holds can still be rejected.
    """
    denial = deny_view(caller, case)
    if denial:
        return denial
    if RoleName.MANAGER not in caller.staff_roles:
        return CasePermissionError()
    if request.requested_by_user_id == caller.user_id:
        return OwnProposalError()
    if request.status is not ApprovalStatus.PENDING:
        return AlreadyDecidedError()
    if is_expired(request.expires_at, now):
        return ApprovalExpiredError()
    if approve and unmet:
        return unmet
    if approve and request.amount > rules.manager_limit:
        return AmountOverLimitError()
    if not has_note and (request.outside_window or not approve):
        return MissingContentError()
    return None
