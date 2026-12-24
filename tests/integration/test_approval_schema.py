"""What the database itself guarantees about approval requests (migration 0004)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import product
from uuid import uuid4

import pytest
from sqlalchemy import text, update
from sqlalchemy.exc import IntegrityError

from app.models import (
    ApprovalAction,
    ApprovalRequest,
    ApprovalStatus,
    Case,
    CaseCategory,
    CaseEvent,
    CaseEventType,
    CaseVisibility,
    Order,
    OrderStatus,
    RoleName,
    SimulatedRefund,
)
from tests.integration.test_database import rejects

A = ApprovalStatus
NOW = datetime(2026, 12, 24, 9, tzinfo=UTC)
OPEN = {A.PENDING, A.APPROVED, A.EXECUTING}
FINAL = {A.EXECUTED, A.REJECTED, A.CANCELLED, A.EXPIRED, A.FAILED}
# Written out from the design, section 4.
CHANGES = {
    (A.PENDING, A.APPROVED),
    (A.PENDING, A.REJECTED),
    (A.PENDING, A.CANCELLED),
    (A.PENDING, A.EXPIRED),
    (A.APPROVED, A.EXECUTING),
    (A.APPROVED, A.EXPIRED),
    (A.APPROVED, A.FAILED),
    (A.EXECUTING, A.EXECUTED),
    (A.EXECUTING, A.FAILED),
}
# A way to reach each state through allowed changes.
PATHS = {
    A.PENDING: [],
    A.APPROVED: [A.APPROVED],
    A.EXECUTING: [A.APPROVED, A.EXECUTING],
    A.EXECUTED: [A.APPROVED, A.EXECUTING, A.EXECUTED],
    A.REJECTED: [A.REJECTED],
    A.CANCELLED: [A.CANCELLED],
    A.EXPIRED: [A.EXPIRED],
    A.FAILED: [A.APPROVED, A.EXECUTING, A.FAILED],
}


@pytest.fixture
def people(make_user):
    return {
        "proposer": make_user(RoleName.SUPPORT_AGENT, email="proposer@example.com"),
        "decider": make_user(RoleName.MANAGER, email="decider@example.com"),
    }


@pytest.fixture
def make_case(session, shop):
    def make(order=None):
        case = Case(
            customer_id=shop.a.customer.id,
            order_id=(order or shop.a.order).id,
            created_by_user_id=shop.a.user.id,
            subject="Refund",
            description="Never arrived",
            category=CaseCategory.REFUNDS_RETURNS,
        )
        session.add(case)
        session.flush()
        return case

    return make


@pytest.fixture
def make_request(people, make_case, shop):
    def make(case=None, order=None, **overrides):
        order = order or shop.a.order
        values = {
            "action_type": ApprovalAction.CREATE_REFUND_REQUEST,
            "action_payload": {"reason_code": "not_delivered"},
            "case_id": (case or make_case(order)).id,
            "order_id": order.id,
            "amount": Decimal("10.50"),
            "currency": "INR",
            "reason": "Lost by the courier",
            "outside_window": False,
            "requested_by_user_id": people["proposer"].id,
            "created_at": NOW,
            "overdue_after": NOW + timedelta(hours=24),
            "expires_at": NOW + timedelta(hours=72),
        }
        return ApprovalRequest(**(values | overrides))

    return make


def move(request, status, people):
    """Set a state and everything that belongs to it."""
    request.status = status
    if status in (A.APPROVED, A.REJECTED):
        request.decided_by_user_id = people["decider"].id
        request.decided_at = NOW
        request.decision_note = "Checked"
    if status is A.APPROVED:
        request.start_by = NOW + timedelta(hours=24)
    if status is A.EXECUTING:
        request.attempts = 1
        request.claimed_until = NOW + timedelta(minutes=5)
    if status in FINAL:
        request.finished_at = NOW
        request.claimed_until = None
    if status is A.CANCELLED:
        request.cancelled_by_user_id = people["proposer"].id
    if status is A.EXECUTED:
        request.provider_reference = "sim-1"
    if status is A.FAILED:
        request.failure_code = "provider_refused"


def refused(session, change, *, contains):
    with pytest.raises(IntegrityError) as error, session.begin_nested():
        change()
        session.flush()
    assert contains in str(error.value.orig)


def reach(session, request, status, people):
    session.add(request)
    session.flush()
    for step in PATHS[status]:
        move(request, step, people)
        session.flush()
    return request


# --- Values ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"action_type": "delete_everything"}, "action_type"),
        ({"action_payload": {}}, "action_payload"),
        ({"action_payload": {"reason_code": "gift"}}, "action_payload"),
        ({"action_payload": {"reason_code": "return", "amount": "1"}}, "action_payload"),
        ({"reason": " \n"}, "reason_length"),
        ({"reason": "x" * 1001}, "reason_length"),
        ({"amount": 0}, "amount_positive"),
        ({"amount": -1}, "amount_positive"),
        ({"currency": "inr"}, "currency_format"),
        ({"overdue_after": NOW}, "deadlines_ordered"),
        ({"expires_at": NOW + timedelta(hours=24)}, "deadlines_ordered"),
        ({"decided_by_user_id": "decider", "decided_at": NOW}, "decision_complete"),
        ({"cancelled_by_user_id": "proposer"}, "cancelled_by_matches_status"),
        ({"finished_at": NOW}, "finished_at_matches_status"),
        ({"start_by": NOW}, "start_by_matches_approval"),
        ({"attempts": -1}, "attempts_match_status"),
        ({"next_attempt_at": NOW}, "schedule_only_while_executing"),
        ({"claimed_until": NOW}, "schedule_only_while_executing"),
        ({"failure_code": "x"}, "failure_code_matches_status"),
        ({"provider_reference": "x"}, "provider_reference_matches_status"),
        ({"decision_note": "Too early"}, "decision_note_length"),
    ],
)
def test_values_are_checked(session, make_request, people, overrides, constraint):
    overrides = {
        key: people[value].id if key.endswith("_user_id") else value
        for key, value in overrides.items()
    }
    rejects(session, f"ck_approval_requests_{constraint}", make_request(**overrides))


@pytest.mark.parametrize(
    "column",
    ["case_id", "order_id", "amount", "currency", "reason", "outside_window", "expires_at"],
)
def test_required_values(session, make_request, column):
    request = make_request(**{column: None})
    with pytest.raises(IntegrityError) as error, session.begin_nested():
        session.add(request)
        session.flush()
    assert error.value.orig.diag.column_name == column


def test_references_must_exist(session, make_request):
    for column, target in (
        ("case_id", "cases"),
        ("order_id", "orders"),
        ("requested_by_user_id", "users"),
    ):
        request = make_request(**{column: uuid4()})
        rejects(session, f"fk_approval_requests_{column}_{target}", request)


# --- Decisions ------------------------------------------------------------------


@pytest.mark.parametrize("status", [A.APPROVED, A.REJECTED])
def test_nobody_decides_their_own_request(session, make_request, people, status):
    request = reach(session, make_request(), A.PENDING, people)
    people["decider"] = people["proposer"]
    refused(
        session,
        lambda: move(request, status, people),
        contains="ck_approval_requests_no_self_approval",
    )


def test_the_proposer_may_cancel(session, make_request, people):
    request = reach(session, make_request(), A.CANCELLED, people)
    assert request.cancelled_by_user_id == request.requested_by_user_id


@pytest.mark.parametrize("missing", ["decided_by_user_id", "decided_at"])
@pytest.mark.parametrize("status", [A.APPROVED, A.REJECTED])
def test_a_decision_records_who_and_when(session, make_request, people, status, missing):  # FR-034
    request = reach(session, make_request(), A.PENDING, people)

    def decide_incompletely():
        move(request, status, people)
        setattr(request, missing, None)

    with pytest.raises(IntegrityError), session.begin_nested():
        decide_incompletely()
        session.flush()


@pytest.mark.parametrize(
    ("status", "outside_window", "needs_note"),
    [
        (A.REJECTED, False, True),
        (A.REJECTED, True, True),
        (A.APPROVED, True, True),
        (A.APPROVED, False, False),
    ],
)
def test_when_a_decision_needs_a_note(
    session, make_request, people, status, outside_window, needs_note
):
    request = make_request(outside_window=outside_window)
    reach(session, request, A.PENDING, people)

    def decide_without_a_note():
        move(request, status, people)
        request.decision_note = None

    if needs_note:
        refused(session, decide_without_a_note, contains="decision_note_required")
    else:
        decide_without_a_note()
        session.flush()


# --- States ---------------------------------------------------------------------


@pytest.mark.parametrize(("start", "target"), [p for p in product(A, A) if p[0] is not p[1]])
def test_only_the_designed_state_changes_are_possible(session, make_request, people, start, target):
    request = reach(session, make_request(), start, people)
    if (start, target) in CHANGES:
        move(request, target, people)
        session.flush()
    elif start in FINAL:
        refused(session, lambda: move(request, target, people), contains="finished")
    else:
        change = text("UPDATE approval_requests SET status = :status WHERE id = :id")
        values = {"status": target.value, "id": request.id}
        refused(session, lambda: session.execute(change, values), contains="cannot go from")


@pytest.mark.parametrize("status", set(A) - {A.PENDING})
def test_a_request_starts_as_pending(session, make_request, people, status):
    request = make_request()
    move(request, status, people)
    refused(session, lambda: session.add(request), contains="starts as pending")


@pytest.mark.parametrize("status", OPEN)
@pytest.mark.parametrize(
    "change",
    [
        {"amount": 99999},
        {"currency": "USD"},
        {"reason": "Other"},
        {"action_payload": {"reason_code": "return"}},
        {"outside_window": True},
        {"case_id": uuid4()},
        {"order_id": uuid4()},
        {"requested_by_user_id": uuid4()},
        {"created_at": NOW - timedelta(days=1)},
        {"overdue_after": NOW + timedelta(hours=25)},
        {"expires_at": NOW + timedelta(days=4)},
    ],
)
def test_what_is_asked_for_never_changes(session, make_request, people, status, change):
    request = reach(session, make_request(), status, people)
    statement = update(ApprovalRequest).where(ApprovalRequest.id == request.id).values(change)
    refused(
        session,
        lambda: session.execute(statement),
        contains="asks for cannot change",
    )


@pytest.mark.parametrize("status", [A.APPROVED, A.EXECUTING])
@pytest.mark.parametrize(
    "change",
    [
        {"decided_by_user_id": uuid4()},
        {"decided_at": NOW + timedelta(hours=1)},
        {"decision_note": "Other"},
        {"start_by": NOW + timedelta(hours=25)},
    ],
)
def test_a_decision_never_changes(session, make_request, people, status, change):
    request = reach(session, make_request(), status, people)
    statement = update(ApprovalRequest).where(ApprovalRequest.id == request.id).values(change)
    refused(
        session,
        lambda: session.execute(statement),
        contains="decision cannot change",
    )


@pytest.mark.parametrize("status", list(A))
def test_requests_are_never_deleted(session, make_request, people, status):
    request = reach(session, make_request(), status, people)
    delete = text("DELETE FROM approval_requests WHERE id = :id")
    refused(
        session,
        lambda: session.execute(delete, {"id": request.id}),
        contains="cannot be deleted",
    )


# --- One request per order and per case -----------------------------------------


@pytest.mark.parametrize("status", list(A))
def test_an_order_has_one_open_or_successful_request(
    session, make_request, make_case, people, status
):
    reach(session, make_request(), status, people)
    second = make_request(case=make_case())  # another case about the same order
    if status in OPEN | {A.EXECUTED}:
        rejects(session, "uq_approval_requests_order_id_open_or_executed", second)
    else:
        session.add(second)
        session.flush()


@pytest.mark.parametrize("status", list(A))
def test_a_case_has_one_open_request(session, shop, make_request, make_case, people, status):
    other_order = Order(
        order_number="TEST-OTHER",
        customer_id=shop.a.customer.id,
        status=OrderStatus.DELAYED,
        category="Books",
        amount=5,
        currency="INR",
    )
    session.add(other_order)
    session.flush()
    case = make_case()
    reach(session, make_request(case=case), status, people)
    second = make_request(case=case, order=other_order)
    if status in OPEN:
        rejects(session, "uq_approval_requests_case_id_open", second)
    else:
        session.add(second)
        session.flush()


# --- The simulated provider and case history ------------------------------------


def test_the_simulated_provider_pays_a_key_once(session):
    key = uuid4()

    def refund(**overrides):
        return SimulatedRefund(
            **({"idempotency_key": key, "amount": 5, "currency": "INR"} | overrides)
        )

    session.add(refund())
    session.flush()
    rejects(session, "uq_simulated_refunds_idempotency_key", refund())
    rejects(
        session,
        "ck_simulated_refunds_amount_positive",
        refund(idempotency_key=uuid4(), amount=0),
    )


@pytest.mark.parametrize(
    "event_type",
    [
        CaseEventType.APPROVAL_REQUESTED,
        CaseEventType.APPROVAL_DECIDED,
        CaseEventType.APPROVAL_FINISHED,
    ],
)
def test_case_history_accepts_approval_events(session, make_case, event_type):
    event = CaseEvent(
        case_id=make_case().id, event_type=event_type, visibility=CaseVisibility.INTERNAL
    )
    session.add(event)
    session.flush()
