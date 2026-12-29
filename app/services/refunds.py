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

The background worker does that with `continue_refund`: again after each delay,
up to the maximum number of attempts. Then the request is flagged for staff, and
the worker only asks the provider, every hour, whether the refund was made (D32).
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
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

# How often the provider is asked about a refund that has no attempts left.
CHECK_AGAIN_AFTER = timedelta(hours=1)


@dataclass(frozen=True)
class StartedRefund:
    """What the provider needs. Plain values, so using them opens no transaction."""

    key: UUID  # the request's ID: the same for every attempt
    amount: Decimal
    currency: str
    attempt: int  # only the latest attempt may report a refusal or an unknown result


def approve_and_refund(
    session: Session,
    caller: CallerContext,
    rules: ApprovalRules,
    provider: PaymentProvider,
    request_id: UUID,
    *,
    note: str | None = None,
    seen_changes: str | None = None,
) -> ApprovalView:
    """Approve a request and make the first attempt to run it.

    Once the approval is saved this reports the state the request reached,
    even if running it was interrupted: the approval itself did succeed.
    """
    request = approvals.approve_request(
        session, caller, rules, request_id, note=note, seen_changes=seen_changes
    ).request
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
        attempt_refund(session, rules, provider, started)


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
        return _claim(session, request, now, rules)


def continue_refund(
    session: Session, rules: ApprovalRules, provider: PaymentProvider, request_id: UUID
) -> None:
    """Take up an executing refund whose claim ended or whose delay passed.

    Nothing is checked again: the refund may already have been made, so the only
    way forward is to find out, with the same key (D30).
    """
    started = None
    with case_change(session):
        request = approval_repository.lock(session, request_id)
        now = case_repository.clock(session)
        if (
            request is None
            or request.status is not ApprovalStatus.EXECUTING
            or not approval_policy.is_due_again(request.claimed_until, request.next_attempt_at, now)
        ):
            return  # another worker was faster
        if approval_policy.retry_at(request.attempts, now, rules) is not None:
            started = _claim(session, request, now, rules)
        else:
            _give_up(session, request, now)
    if started is not None:
        attempt_refund(session, rules, provider, started)
    else:
        _ask_provider(session, provider, request_id)


def _claim(
    session: Session, request: ApprovalRequest, now: datetime, rules: ApprovalRules
) -> StartedRefund:
    """Make the next attempt belong to this process alone, until the claim ends."""
    request.attempts += 1
    request.claimed_until = now + rules.claim
    request.next_attempt_at = None
    session.flush()
    approvals.record_audit(session, request, "approval.execution_started", None)
    return StartedRefund(
        key=request.id,
        amount=request.amount,
        currency=request.currency,
        attempt=request.attempts,
    )


def _give_up(session: Session, request: ApprovalRequest, now: datetime) -> None:
    """No attempts are left. The request stays `executing` and is flagged for staff."""
    # Without a claim it was flagged before, unless the maximum was lowered since.
    first_time = request.claimed_until is not None or not approval_repository.has_audit(
        session, request.id, "approval.needs_attention"
    )
    request.claimed_until = None
    request.next_attempt_at = now + CHECK_AGAIN_AFTER
    session.flush()
    if first_time:
        approvals.record_audit(session, request, "approval.needs_attention", None)


def _ask_provider(session: Session, provider: PaymentProvider, request_id: UUID) -> None:
    """Whether the refund was made after all. This never pays."""
    try:
        reference = provider.find(request_id)
    except ProviderRefusedError:
        # The last attempt was refused, but that could not be saved.
        _save_refusal(session, request_id, None)
        return
    except Exception as exc:
        _log_needs_attention(request_id, type(exc).__name__)
        return
    if reference is None:
        _log_needs_attention(request_id, None)
    else:
        _save_success(session, request_id, reference)


def _log_needs_attention(request_id: UUID, error_type: str | None) -> None:
    logger.error(
        "refund needs attention: its outcome is unknown and no attempts are left",
        extra={"approval_id": str(request_id), "error_type": error_type},
    )


def attempt_refund(
    session: Session, rules: ApprovalRules, provider: PaymentProvider, started: StartedRefund
) -> None:
    """Steps 2 and 3. Safe to repeat for a request that is still `executing`."""
    details = {"approval_id": str(started.key), "attempt": started.attempt}
    logger.info("refund attempt started", extra=details)
    try:
        reference = provider.refund(started.key, started.amount, started.currency)
    except ProviderRefusedError:
        _save_refusal(session, started.key, started.attempt)
    except Exception as exc:
        logger.warning("refund outcome unknown", extra=details | {"error_type": type(exc).__name__})
        _save_unknown(session, rules, started)
    else:
        # True whichever attempt reports it: the key belongs to this refund only.
        _save_success(session, started.key, reference)


def _save_refusal(session: Session, request_id: UUID, attempt: int | None) -> None:
    """Final, unless a newer attempt has begun. No attempt: the answer to a question."""
    with case_change(session):
        case, request, _ = _lock(session, request_id)
        if request.status is not ApprovalStatus.EXECUTING:
            return
        # The claim may have ended: with no attempts left, nobody else asks again.
        is_newest = (
            request.claimed_until is None if attempt is None else request.attempts == attempt
        )
        if is_newest:
            _fail(session, request, case, "provider_refused")


def _is_latest(request: ApprovalRequest, started: StartedRefund) -> bool:
    """Whether nobody took over since this attempt began."""
    return (
        request.status is ApprovalStatus.EXECUTING
        and request.attempts == started.attempt
        and request.claimed_until is not None
    )


def _save_unknown(session: Session, rules: ApprovalRules, started: StartedRefund) -> None:
    """The refund may have been made: plan the next attempt, or ask staff to look."""
    with case_change(session):
        request = approval_repository.lock(session, started.key)
        if request is None or not _is_latest(request, started):
            return
        now = case_repository.clock(session)
        again = approval_policy.retry_at(request.attempts, now, rules)
        if again is None:
            _give_up(session, request, now)
        else:
            request.claimed_until = None
            request.next_attempt_at = again
    if again is None:
        _log_needs_attention(started.key, None)


def _save_success(session: Session, request_id: UUID, reference: str) -> None:
    with case_change(session):
        case, request, order = _lock(session, request_id)
        if request.status is ApprovalStatus.EXECUTED:
            return  # another attempt with the same key has saved this result
        if request.status is not ApprovalStatus.EXECUTING:
            # Impossible while the provider keeps its word that a refusal is final.
            logger.error(
                "refund made for a request that had ended",
                extra={"approval_id": str(request_id), "status": request.status.value},
            )
            return
        order.refunded = True
        request.provider_reference = reference
        request.claimed_until = request.next_attempt_at = None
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
    request.claimed_until = request.next_attempt_at = None
    status, now = ApprovalStatus.FAILED, case_repository.clock(session)
    approvals.finish(session, request, case, status, "approval.failed", None, now)
