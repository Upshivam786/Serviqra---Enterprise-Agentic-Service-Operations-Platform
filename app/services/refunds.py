"""Running an approved refund, at most once (FR-038). The payment is SIMULATED.

Approving starts the refund right away. It runs in three steps, so that no
database transaction or lock is held while the provider is called and a crash
at any point can be recovered from what is saved:

1. check everything again, move the request to `executing`, commit;
2. call the provider, with the request's ID as the key;
3. save the result, mark the order refunded and release the case, commit.

If the outcome is unknown, or the process stops after step 1, the request
stays `executing`. It is never called failed, its order cannot get another
request, and the same key can be sent again without paying twice.
"""

import logging
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy.orm import Session

from app.models import ApprovalRequest, ApprovalStatus, Case, Order
from app.repositories import approvals as approval_repository
from app.repositories import cases as case_repository
from app.repositories import orders as order_repository
from app.services import approval_policy, approvals
from app.services.approval_policy import ApprovalRules, OrderFacts, RequestFacts
from app.services.approvals import ApprovalView
from app.services.caller import load_caller_context
from app.services.case_assignment import case_change
from app.services.case_policy import CallerContext, CaseFacts
from app.services.errors import ApprovalNotFoundError
from app.services.payment_provider import PaymentProvider, ProviderRefusedError

logger = logging.getLogger(__name__)

# How long one attempt may take before another process may take it over.
CLAIM = timedelta(minutes=5)


@dataclass(frozen=True)
class StartedRefund:
    """What the provider needs. Plain values, so using them opens no transaction."""

    key: UUID  # the request's ID: the same for every attempt
    amount: Decimal
    currency: str


def approve_and_refund(
    session: Session,
    caller: CallerContext,
    rules: ApprovalRules,
    provider: PaymentProvider,
    request_id: UUID,
    *,
    note: str | None = None,
) -> ApprovalView:
    """Approve a request and make the first attempt to run it.

    Once the approval is saved this reports the state the request reached,
    even if running it was interrupted: the approval itself did succeed.
    """
    request = approvals.approve_request(session, caller, rules, request_id, note=note).request
    try:
        run_refund(session, rules, provider, request_id)
    except Exception as exc:
        # The type only: messages could hold the reason or the note.
        logger.error(
            "refund interrupted",
            extra={"approval_id": str(request_id), "error_type": type(exc).__name__},
        )
        session.rollback()
    session.refresh(request)
    return ApprovalView(request=request, now=case_repository.clock(session))


def run_refund(
    session: Session, rules: ApprovalRules, provider: PaymentProvider, request_id: UUID
) -> None:
    """Start an approved refund and make one attempt. Does nothing if it already started."""
    started = start_refund(session, rules, request_id)
    if started is not None:
        attempt_refund(session, provider, started)


def start_refund(session: Session, rules: ApprovalRules, request_id: UUID) -> StartedRefund | None:
    """Step 1. Of any number of simultaneous calls, only one gets a refund to attempt.

    A request that waited too long expires, and one that no longer holds fails.
    Neither has had any effect, and both release the case.
    """
    with case_change(session):
        case, request, order = _lock(session, request_id)
        if request.status is not ApprovalStatus.APPROVED:
            return None
        now = case_repository.clock(session)
        if approval_policy.is_too_late_to_start(request.start_by, now):
            status = ApprovalStatus.EXPIRED
            approvals.finish(session, request, case, status, "approval.expired", None, now)
            return None
        denial = approval_policy.deny_start(
            CaseFacts.of(case),
            RequestFacts.of(request),
            OrderFacts.of(order),
            proposer=load_caller_context(session, request.requested_by_user_id),
            approver=load_caller_context(session, request.decided_by_user_id),
            rules=rules,
        )
        if denial:
            _fail(session, request, case, denial.code)
            return None
        request.status = ApprovalStatus.EXECUTING
        request.attempts += 1
        request.claimed_until = now + CLAIM
        session.flush()
        approvals.record_audit(session, request, "approval.execution_started", None)
        return StartedRefund(key=request.id, amount=request.amount, currency=request.currency)


def attempt_refund(session: Session, provider: PaymentProvider, started: StartedRefund) -> None:
    """Steps 2 and 3. Safe to repeat for a request that is still `executing`."""
    try:
        reference = provider.refund(started.key, started.amount, started.currency)
    except ProviderRefusedError:
        with case_change(session):
            case, request, _ = _lock(session, started.key)
            if request.status is ApprovalStatus.EXECUTING:
                _fail(session, request, case, "provider_refused")
        return
    except Exception as exc:
        # Unknown: the refund may have been made. Leave everything as it is.
        logger.warning(
            "refund outcome unknown",
            extra={"approval_id": str(started.key), "error_type": type(exc).__name__},
        )
        return

    with case_change(session):
        case, request, order = _lock(session, started.key)
        if request.status is not ApprovalStatus.EXECUTING:
            return  # another attempt with the same key has saved this result
        order.refunded = True
        request.provider_reference = reference
        request.claimed_until = None
        status, now = ApprovalStatus.EXECUTED, case_repository.clock(session)
        approvals.finish(session, request, case, status, "approval.executed", None, now)


def _lock(session: Session, request_id: UUID) -> tuple[Case, ApprovalRequest, Order]:
    """In the order every transaction uses: case, request, order."""
    request = approval_repository.get_any(session, request_id)
    if request is None:
        raise ApprovalNotFoundError
    case = case_repository.lock(session, request.case_id)
    request = approval_repository.lock(session, request_id)
    return case, request, order_repository.lock(session, request.order_id)


def _fail(session: Session, request: ApprovalRequest, case: Case, code: str) -> None:
    """The refund certainly had no effect. A new one needs a new request."""
    request.failure_code = code
    request.claimed_until = None
    status, now = ApprovalStatus.FAILED, case_repository.clock(session)
    approvals.finish(session, request, case, status, "approval.failed", None, now)
