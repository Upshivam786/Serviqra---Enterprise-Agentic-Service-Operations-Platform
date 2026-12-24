"""The approval rules, checked against the approved design written out here."""

import ast
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from itertools import product
from pathlib import Path

import pytest

from app.models import ApprovalStatus, CaseStatus, RefundReason, RoleName
from app.services import approval_policy as policy
from app.services.approval_policy import ApprovalRules, OrderFacts, RequestFacts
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
    InvalidTransitionError,
    MissingContentError,
    NotRefundableError,
    OrderChangedError,
    OwnProposalError,
    ProposerNotEligibleError,
    UnsupportedCurrencyError,
)
from tests.conftest import make_settings
from tests.unit.test_case_policy import (
    CALLERS,
    CUSTOMER_ID,
    OTHER_CUSTOMER,
    OTHER_TEAM,
    SOMEONE_ELSE,
    TEAM,
    caller_and_case,
    context,
    customer,
    facts,
    kind_of,
)

A, R, S = ApprovalStatus, RefundReason, CaseStatus
NOW = datetime(2026, 12, 24, 9, tzinfo=UTC)
CENT = Decimal("0.01")
RULES = ApprovalRules(
    agent_limit=Decimal(10_000),
    manager_limit=Decimal(50_000),
    overdue_after=timedelta(hours=24),
    expires_after=timedelta(hours=72),
    start_within=timedelta(hours=24),
    claim=timedelta(minutes=5),
    max_attempts=5,
    retry_delays=tuple(timedelta(minutes=minutes) for minutes in (1, 5, 15, 60)),
)
AGENT = context(RoleName.SUPPORT_AGENT, teams=[TEAM])
MANAGER = context(RoleName.MANAGER)
STRANGERS = [
    (customer(OTHER_CUSTOMER), facts()),
    (customer(None), facts()),
    (context(RoleName.SUPPORT_AGENT, teams=[TEAM]), facts()),  # assigned to a teammate
    (context(RoleName.SUPPORT_AGENT, teams=[OTHER_TEAM]), facts(assignee=None)),
    (context(), facts()),
]


def order(
    amount="10.50", *, currency="INR", refunded=False, delivered_at=None, customer_id=CUSTOMER_ID
):
    return OrderFacts(customer_id, Decimal(amount), currency, refunded, delivered_at)


def request(
    status=A.PENDING,
    *,
    by=SOMEONE_ELSE,
    amount="10.50",
    late=False,
    expires_at=None,
    reason=R.NOT_DELIVERED,
):
    return RequestFacts(
        requested_by_user_id=by,
        status=status,
        amount=Decimal(amount),
        currency="INR",
        reason=reason,
        outside_window=late,
        expires_at=expires_at or NOW + timedelta(hours=1),
    )


# --- Reading --------------------------------------------------------------------


@pytest.mark.parametrize("kind", CALLERS)
def test_only_staff_may_use_approval_requests(kind):
    caller, _ = caller_and_case(kind, S.IN_PROGRESS)
    expected = CasePermissionError if kind == "owner" else None
    assert kind_of(policy.deny_access(caller)) is expected


def test_an_account_without_a_role_is_refused():
    assert kind_of(policy.deny_access(context())) is CasePermissionError


@pytest.mark.parametrize(("kind", "status"), list(product(CALLERS, S)))
def test_who_reads_a_request(kind, status):
    caller, case = caller_and_case(kind, status)
    readers = {"assignee", "manager", "administrator", "auditor"}
    assert kind_of(policy.deny_view(caller, case)) is (
        None if kind in readers else ApprovalNotFoundError
    )


@pytest.mark.parametrize(("caller", "case"), STRANGERS)
def test_requests_on_other_cases_are_hidden(caller, case):
    assert kind_of(policy.deny_view(caller, case)) is ApprovalNotFoundError


def test_scope_admits_exactly_what_view_admits():
    roles = [
        (),
        (RoleName.SUPPORT_AGENT,),
        (RoleName.MANAGER,),
        (RoleName.ADMINISTRATOR,),
        (RoleName.AUDITOR,),
        (RoleName.SUPPORT_AGENT, RoleName.MANAGER),
        (RoleName.SUPPORT_AGENT, RoleName.AUDITOR),
    ]
    callers = [context(*r, teams=[TEAM] if RoleName.SUPPORT_AGENT in r else []) for r in roles]
    callers += [customer(), customer(None)]
    for caller in callers:
        scope = policy.approval_scope(caller)
        for assignee in (caller.user_id, SOMEONE_ELSE, None):
            case = facts(assignee=assignee)
            listed = scope.every_request or (
                scope.assignee_id is not None and scope.assignee_id == assignee
            )
            assert listed is (policy.deny_view(caller, case) is None), (caller, assignee)


# --- Proposing: who and when ----------------------------------------------------


def expected_proposal(kind, status, has_open_request):
    """The rules in order, written independently of the policy module."""
    if kind not in {"assignee", "manager"}:
        return CasePermissionError
    if status is S.ESCALATED and kind != "manager":
        return CasePermissionError  # D6
    if status is S.CLOSED:
        return CaseClosedError
    if has_open_request:
        return ApprovalOpenError
    return None if status in {S.IN_PROGRESS, S.ESCALATED} else InvalidTransitionError


@pytest.mark.parametrize(("kind", "status", "is_open"), list(product(CALLERS, S, [False, True])))
def test_who_may_propose_in_which_status(kind, status, is_open):
    caller, case = caller_and_case(kind, status)
    denial = policy.deny_propose(caller, case, has_open_request=is_open)
    assert kind_of(denial) is expected_proposal(kind, status, is_open)


@pytest.mark.parametrize(("caller", "case"), STRANGERS)
def test_proposing_on_a_hidden_case(caller, case):
    denial = policy.deny_propose(caller, case, has_open_request=True)
    assert kind_of(denial) is CaseNotFoundError


# --- Proposing: what ------------------------------------------------------------


@pytest.mark.parametrize(
    ("roles", "limit"),
    [
        ((RoleName.SUPPORT_AGENT,), 10_000),
        ((RoleName.MANAGER,), 50_000),
        ((RoleName.SUPPORT_AGENT, RoleName.MANAGER), 50_000),
    ],
)
def test_proposal_limits(roles, limit):  # D20
    caller, limit = context(*roles), Decimal(limit)
    for amount, expected in (
        (limit - CENT, None),
        (limit, None),
        (limit + CENT, AmountOverLimitError),
    ):
        denial = policy.deny_refund(caller, order(str(amount)), R.NOT_DELIVERED, RULES)
        assert kind_of(denial) is expected, amount


def test_limits_come_from_the_rules():
    rules = replace(RULES, agent_limit=Decimal(5), manager_limit=Decimal(6))
    for caller, amount, expected in (
        (AGENT, "5", None),
        (AGENT, "5.01", AmountOverLimitError),
        (MANAGER, "6", None),
        (MANAGER, "6.01", AmountOverLimitError),
    ):
        denial = policy.deny_refund(caller, order(amount), R.NOT_DELIVERED, rules)
        assert kind_of(denial) is expected


@pytest.mark.parametrize(("reason", "delivered"), list(product(R, [False, True])))
def test_the_reason_must_match_the_delivery(reason, delivered):
    denial = policy.deny_refund(
        AGENT, order(delivered_at=NOW if delivered else None), reason, RULES
    )
    matches = delivered is (reason is not R.NOT_DELIVERED)
    assert kind_of(denial) is (None if matches else NotRefundableError)


@pytest.mark.parametrize(
    ("facts_", "expected"),
    [
        (None, CaseWithoutOrderError),
        (order(refunded=True), AlreadyRefundedError),
        (order(currency="USD"), UnsupportedCurrencyError),
        (order("0"), NotRefundableError),
        # Of several reasons, the one that can never change comes first.
        (order("99999", refunded=True, currency="USD"), AlreadyRefundedError),
        (order("99999", currency="USD"), UnsupportedCurrencyError),
        (order("99999", delivered_at=NOW), NotRefundableError),
    ],
)
def test_orders_that_cannot_be_refunded(facts_, expected):
    assert kind_of(policy.deny_refund(MANAGER, facts_, R.NOT_DELIVERED, RULES)) is expected


@pytest.mark.parametrize(("reason", "days"), [(R.RETURN, 30), (R.DAMAGED_OR_INCORRECT, 7)])
def test_the_window_is_counted_in_calendar_days(reason, days):  # D22
    delivered = datetime(2026, 11, 1, 23, 59, tzinfo=UTC)
    last_day = datetime(2026, 11, 1, tzinfo=UTC) + timedelta(days=days)
    end_of_last_day = last_day + timedelta(hours=23, minutes=59, seconds=59)
    delivered_order = order(delivered_at=delivered)
    assert not policy.is_outside_window(delivered_order, reason, delivered)
    assert not policy.is_outside_window(delivered_order, reason, end_of_last_day)
    assert policy.is_outside_window(delivered_order, reason, last_day + timedelta(days=1))
    # Days are UTC days, whatever zone the timestamp is written in.
    kolkata = timezone(timedelta(hours=5, minutes=30))
    assert not policy.is_outside_window(
        delivered_order, reason, end_of_last_day.astimezone(kolkata)
    )
    # A case opened before the delivery is never late.
    assert not policy.is_outside_window(delivered_order, reason, delivered - timedelta(days=90))


def test_undelivered_orders_have_no_window():
    long_after = NOW + timedelta(days=999)
    assert not policy.is_outside_window(order(), R.NOT_DELIVERED, long_after)


def test_the_windows_are_those_of_the_policy_files():
    path = Path(__file__).parents[2] / "data" / "policies.json"
    policies = {p["id"]: p["text"] for p in json.loads(path.read_text())}
    assert f"within {policy.WINDOW_DAYS[R.RETURN]} calendar days" in policies["return_window"]
    damaged = f"within {policy.WINDOW_DAYS[R.DAMAGED_OR_INCORRECT]} days of delivery"
    assert damaged in policies["damaged"] and damaged in policies["return_window"]


# --- Deadlines ------------------------------------------------------------------


def test_deadlines_and_overdue():  # D21
    overdue_after, expires_at = policy.deadlines(NOW, RULES)
    assert (overdue_after, expires_at) == (NOW + timedelta(hours=24), NOW + timedelta(hours=72))
    moment = timedelta(microseconds=1)
    assert not policy.is_overdue(A.PENDING, overdue_after, overdue_after - moment)
    assert policy.is_overdue(A.PENDING, overdue_after, overdue_after)
    for status in set(A) - {A.PENDING}:
        assert not policy.is_overdue(status, overdue_after, overdue_after + moment)


# --- Cancelling -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "is_own", "status", "case_status"),
    list(product(CALLERS, [False, True], A, [S.WAITING_FOR_APPROVAL, S.ESCALATED])),
)
def test_who_may_cancel(kind, is_own, status, case_status):
    caller, case = caller_and_case(kind, case_status)
    asked = request(status, by=caller.user_id if is_own else SOMEONE_ELSE)
    if kind in {"owner", "queue_agent"}:
        expected = ApprovalNotFoundError
    elif not (kind == "manager" or (kind == "assignee" and is_own)):
        expected = CasePermissionError
    else:
        expected = None if status is A.PENDING else AlreadyDecidedError
    assert kind_of(policy.deny_cancel(caller, case, asked)) is expected


def test_a_proposer_who_lost_the_case_cannot_see_or_cancel_their_request():
    asked = request(by=AGENT.user_id)
    denial = policy.deny_cancel(AGENT, facts(S.WAITING_FOR_APPROVAL), asked)
    assert kind_of(denial) is ApprovalNotFoundError
    assert policy.deny_cancel(MANAGER, facts(S.WAITING_FOR_APPROVAL), asked) is None


def test_cancelling_works_after_every_deadline():  # D25
    asked = request(expires_at=NOW - timedelta(days=30))
    assert policy.deny_cancel(MANAGER, facts(S.WAITING_FOR_APPROVAL), asked) is None


# --- Deciding -------------------------------------------------------------------


def decide(caller, case, asked, *, now=NOW, approve=True, has_note=True, unmet=None):
    denial = policy.deny_decision(
        caller, case, asked, RULES, now, approve=approve, has_note=has_note, unmet=unmet
    )
    return kind_of(denial)


@pytest.mark.parametrize(
    ("kind", "is_own", "status", "approve"),
    list(product(CALLERS, [False, True], A, [False, True])),
)
def test_who_may_decide(kind, is_own, status, approve):
    caller, case = caller_and_case(kind, S.WAITING_FOR_APPROVAL)
    asked = request(status, by=caller.user_id if is_own else SOMEONE_ELSE)
    if kind in {"owner", "queue_agent"}:
        expected = ApprovalNotFoundError
    elif kind != "manager":
        expected = CasePermissionError
    elif is_own:
        expected = OwnProposalError
    else:
        expected = None if status is A.PENDING else AlreadyDecidedError
    assert decide(caller, case, asked, approve=approve) is expected


@pytest.mark.parametrize("approve", [False, True])
def test_nothing_is_decided_once_expired(approve):
    asked = request(expires_at=NOW)
    before = NOW - timedelta(microseconds=1)
    case = facts(S.WAITING_FOR_APPROVAL)
    assert decide(MANAGER, case, asked, now=before, approve=approve) is None
    assert decide(MANAGER, case, asked, approve=approve) is ApprovalExpiredError


def test_the_approval_limit():  # D20
    case = facts(S.WAITING_FOR_APPROVAL)
    assert decide(MANAGER, case, request(amount="50000")) is None
    assert decide(MANAGER, case, request(amount="50000.01")) is AmountOverLimitError
    # The limit may have been lowered since: such a request can still be rejected.
    assert decide(MANAGER, case, request(amount="50000.01"), approve=False) is None


@pytest.mark.parametrize(("late", "approve"), list(product([False, True], repeat=2)))
def test_which_decisions_need_a_note(late, approve):
    case, asked = facts(S.WAITING_FOR_APPROVAL), request(late=late)
    assert decide(MANAGER, case, asked, approve=approve) is None
    needed = late or not approve
    without = decide(MANAGER, case, asked, approve=approve, has_note=False)
    assert without is (MissingContentError if needed else None)


def test_a_request_that_no_longer_holds_can_only_be_rejected():
    case, unmet = facts(S.WAITING_FOR_APPROVAL), OrderChangedError()
    assert decide(MANAGER, case, request(), unmet=unmet) is OrderChangedError
    assert decide(MANAGER, case, request(), unmet=unmet, approve=False) is None
    # After who may decide and the request's own state, but before its values.
    assert decide(AGENT, facts(assignee=AGENT.user_id), request(), unmet=unmet) is (
        CasePermissionError
    )
    assert decide(MANAGER, case, request(A.APPROVED), unmet=unmet) is AlreadyDecidedError
    too_much = request(amount="50000.01")
    assert decide(MANAGER, case, too_much, unmet=unmet, has_note=False) is OrderChangedError


# --- Whether the proposal still holds (D28) ---------------------------------------


def still_holds(case_status=S.WAITING_FOR_APPROVAL, asked=None, now_order=None, proposer=AGENT):
    return kind_of(
        policy.deny_execution(
            facts(case_status), asked or request(), now_order or order(), proposer, RULES
        )
    )


@pytest.mark.parametrize("status", list(S))
def test_the_case_must_still_wait_or_be_escalated(status):
    expected = None if status in {S.WAITING_FOR_APPROVAL, S.ESCALATED} else InvalidTransitionError
    assert still_holds(status) is expected


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        (order(), None),
        (order(refunded=True), AlreadyRefundedError),
        (order("10.51"), OrderChangedError),
        (order("10.49"), OrderChangedError),
        (order(currency="USD"), OrderChangedError),
        (order(customer_id=OTHER_CUSTOMER), OrderChangedError),
        (order(delivered_at=NOW), OrderChangedError),  # it arrived after all
    ],
)
def test_the_order_must_be_as_proposed(changed, expected):
    assert still_holds(now_order=changed) is expected


@pytest.mark.parametrize(
    ("roles", "limit"),
    [
        ((RoleName.SUPPORT_AGENT,), "10000"),
        ((RoleName.MANAGER,), "50000"),
        ((RoleName.SUPPORT_AGENT, RoleName.MANAGER), "50000"),
        ((RoleName.ADMINISTRATOR,), None),
        ((RoleName.AUDITOR,), None),
        ((), None),
    ],
)
def test_the_proposer_must_still_be_allowed_to_propose_it(roles, limit):
    proposer = context(*roles)
    if limit is None:
        assert still_holds(proposer=proposer) is ProposerNotEligibleError
        return
    above = str(Decimal(limit) + CENT)
    # Above the managers' limit, the amount is the problem, not the proposer.
    too_much = AmountOverLimitError if limit == "50000" else ProposerNotEligibleError
    for amount, expected in ((limit, None), (above, too_much)):
        asked, same = request(amount=amount), order(amount)
        assert still_holds(asked=asked, now_order=same, proposer=proposer) is expected


def test_a_proposer_without_access_is_not_eligible():
    assert still_holds(proposer=None) is ProposerNotEligibleError


@pytest.mark.parametrize(
    ("roles", "expected"),
    [
        ((RoleName.MANAGER,), None),
        ((RoleName.MANAGER, RoleName.SUPPORT_AGENT), None),
        ((RoleName.SUPPORT_AGENT,), ApproverNotEligibleError),
        ((RoleName.ADMINISTRATOR,), ApproverNotEligibleError),
        ((RoleName.AUDITOR,), ApproverNotEligibleError),
    ],
)
def test_the_approver_must_still_be_a_manager_when_it_starts(roles, expected):
    assert starts(context(*roles)) is expected


def starts(approver, *, by=AGENT, asked=None, now_order=None, rules=RULES):
    denial = policy.deny_start(
        facts(S.WAITING_FOR_APPROVAL),
        asked or request(by=by.user_id),
        now_order or order(),
        proposer=by,
        approver=approver,
        rules=rules,
    )
    return kind_of(denial)


def test_what_stops_an_approved_request_from_starting():
    assert starts(MANAGER) is None
    assert starts(None) is ApproverNotEligibleError
    assert starts(MANAGER, by=MANAGER) is ApproverNotEligibleError
    assert starts(MANAGER, now_order=order(refunded=True)) is AlreadyRefundedError
    assert starts(MANAGER, now_order=order("11")) is OrderChangedError
    approver = context(RoleName.MANAGER)
    for amount, expected in (("50000", None), ("50000.01", AmountOverLimitError)):
        asked, same = request(by=MANAGER.user_id, amount=amount), order(amount)
        assert starts(approver, by=MANAGER, asked=asked, now_order=same) is expected


def test_the_last_moment_to_start():  # D21
    start_by = NOW + RULES.start_within
    assert not policy.is_too_late_to_start(start_by, start_by - timedelta(microseconds=1))
    assert policy.is_too_late_to_start(start_by, start_by)


# --- Running again after an unknown result (D31, D32) -----------------------------

MOMENT = timedelta(microseconds=1)


def test_the_default_settings_are_the_approved_rules():
    assert ApprovalRules.of(make_settings()) == RULES


def test_the_last_moment_of_a_pending_request():
    assert not policy.is_expired(NOW, NOW - MOMENT)
    assert policy.is_expired(NOW, NOW)


@pytest.mark.parametrize(
    ("claimed_until", "next_attempt_at"), [(NOW, None), (None, NOW), (NOW, NOW - MOMENT)]
)
def test_when_an_executing_request_may_be_taken_up(claimed_until, next_attempt_at):
    assert not policy.is_due_again(claimed_until, next_attempt_at, NOW - MOMENT)
    assert policy.is_due_again(claimed_until, next_attempt_at, NOW)


def test_the_delays_between_attempts():
    waits = [policy.retry_at(attempts, NOW, RULES) for attempts in (1, 2, 3, 4)]
    assert waits == [NOW + timedelta(minutes=minutes) for minutes in (1, 5, 15, 60)]
    assert policy.retry_at(5, NOW, RULES) is None
    assert policy.retry_at(6, NOW, RULES) is None  # the setting was lowered since


@pytest.mark.parametrize("status", list(A))
def test_which_requests_need_attention(status):
    executing = status is A.EXECUTING
    assert policy.needs_attention(status, 5, None, RULES) is executing
    assert not policy.needs_attention(status, 4, None, RULES)
    assert not policy.needs_attention(status, 5, NOW, RULES)  # the last attempt is running


# --- Purity ---------------------------------------------------------------------


def test_policy_module_is_pure():
    tree = ast.parse(Path(policy.__file__).read_text())
    imported = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert not any(isinstance(node, ast.Import) for node in ast.walk(tree))
    assert imported <= {
        "dataclasses",
        "datetime",
        "decimal",
        "typing",
        "uuid",
        "app.models",
        "app.services",  # case_policy, which is pure itself
        "app.services.case_policy",
        "app.services.errors",
    }
