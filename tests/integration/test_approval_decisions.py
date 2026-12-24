"""Approving and rejecting approval requests (Phase 3, slice 4)."""

import json
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.models import (
    AuditEvent,
    Case,
    CaseEvent,
    CaseStatus,
    Order,
    OrderStatus,
    RefundReason,
    RoleName,
    User,
)
from app.repositories import cases as case_repository
from app.repositories.users import get_role
from app.services import approvals as approval_service
from app.services import case_assignment
from app.services.approvals import (
    ApprovalView,
    approve_request,
    cancel_request,
    propose_refund,
    reject_request,
)
from app.services.errors import (
    AlreadyDecidedError,
    ApprovalExpiredError,
    CasePermissionError,
    ConcurrentUpdateError,
    OrderChangedError,
    StaleCaseError,
)
from tests.integration import test_approvals as base
from tests.integration.test_approvals import (
    APPROVAL_FIELDS,
    APPROVALS,
    CASES,
    CUSTOMERS,
    NOT_FOUND,
    REASON,
    audited,
    case_changes,
    committed,
    history,
    old_request,
    saved,
    set_order,
)
from tests.integration.test_case_api import CUSTOMER_CASE_FIELDS, CUSTOMER_EVENT_FIELDS
from tests.integration.test_case_assignment import outcome
from tests.integration.test_case_lifecycle import in_own_session
from tests.integration.test_case_notes import do, run_in_order
from tests.unit.test_approval_policy import RULES

S = CaseStatus
NOTE = "Synthetic decision note 4T8"
STAFF = [
    "teammate",
    "teamless_agent",
    "agent",
    "manager",
    "agent_manager",
    "administrator",
    "auditor",
]

# Fixtures shared with the tests of proposing.
case, propose, cancel, read = base.case, base.propose, base.cancel, base.read
working, pending = base.working, base.pending


@pytest.fixture
def decide(client, world, auth):
    def decide(name, route, request_id, note=NOTE, **extra):
        body = {key: value for key, value in {"note": note, **extra}.items() if value is not ...}
        headers = auth(world.users[name]) | {"Content-Type": "application/json"}
        url = f"{APPROVALS}/{request_id}/{route}"
        return client.post(url, content=json.dumps(body), headers=headers)

    return decide


@pytest.fixture
def ask(session, world, case):
    """A request made through the service by the named caller."""

    def ask(name="agent", reason_code=RefundReason.NOT_DELIVERED, rules=RULES):
        return propose_refund(
            session,
            world.callers[name],
            rules,
            case.id,
            version=case.version,
            reason_code=reason_code,
            reason=REASON,
        ).request

    return ask


# --- Who ------------------------------------------------------------------------


@pytest.mark.parametrize("route", ["approve", "reject"])
@pytest.mark.parametrize("proposer", ["agent", "manager", "agent_manager"])
@pytest.mark.parametrize("name", [*CUSTOMERS, "roleless", *STAFF])
def test_who_may_decide(session, case, ask, decide, name, proposer, route):
    request_id = ask(proposer).id
    before = saved(session, case)
    if name in ("teammate", "teamless_agent"):
        expected = 404, "approval_not_found"
    elif name not in ("manager", "agent_manager"):
        expected = 403, "forbidden"
    elif name == proposer:
        expected = 403, "own_proposal"
    else:
        expected = 200, None
    response = decide(name, route, request_id)
    assert outcome(response) == expected
    if expected[0] != 200:
        assert saved(session, case) == before


def test_hidden_and_missing_requests_answer_identically(ask, decide):
    for request_id in (ask().id, uuid4()):
        for route in ("approve", "reject"):
            response = decide("teammate", route, request_id)
            assert (response.status_code, response.json()) == (404, NOT_FOUND)


# --- What is recorded -----------------------------------------------------------


def test_an_approval_is_recorded_and_changes_nothing_else(session, world, shop, case, ask):
    request, manager = ask(), world.users["manager"]
    version = case.version
    view = approve_request(session, world.callers["manager"], RULES, request.id, note=NOTE)
    session.rollback()  # only durable values
    session.refresh(request)
    assert view.request is request
    assert (request.status, request.decided_by_user_id) == ("approved", manager.id)
    assert request.decision_note == NOTE
    assert request.start_by - request.decided_at == timedelta(hours=24)
    assert request.finished_at is None and request.attempts == 0
    session.refresh(case)
    assert (case.status, case.version) == (S.WAITING_FOR_APPROVAL, version)
    session.refresh(shop.a.order)
    assert shop.a.order.refunded is False
    assert history(session, case)[-1] == (
        "approval_decided",
        "internal",
        None,
        None,
        manager.id,
    )
    record = last_audit(session, "approval.approved")
    assert (record.entity_type, record.entity_id) == ("approval_request", request.id)
    assert record.actor_user_id == manager.id
    assert record.details == {
        "case_id": str(case.id),
        "order_id": str(case.order_id),
        "action": "create_refund_request",
        "reason_code": "not_delivered",
        "amount": "10.50",
        "currency": "INR",
        "status": "approved",
        "simulated": True,
    }


def last_audit(session, action):
    return session.scalars(select(AuditEvent).where(AuditEvent.action == action)).one()


def test_a_rejection_is_recorded_and_releases_the_case(session, world, shop, case, ask, decide):
    request, manager = ask(), world.users["manager"]
    version = case.version
    response = decide("manager", "reject", request.id)
    assert response.status_code == 200
    body = response.json()
    assert set(body) == APPROVAL_FIELDS
    assert (body["status"], body["decision_note"]) == ("rejected", NOTE)
    assert body["decided_by_user_id"] == str(manager.id)
    assert body["decided_at"] == body["finished_at"] is not None
    assert body["start_by"] is body["cancelled_by_user_id"] is None
    session.refresh(case)
    assert (case.status, case.version) == (S.IN_PROGRESS, version + 1)
    session.refresh(shop.a.order)
    assert shop.a.order.refunded is False
    assert history(session, case)[-2:] == [
        ("approval_decided", "internal", None, None, manager.id),
        ("status_changed", "customer", S.WAITING_FOR_APPROVAL, S.IN_PROGRESS, None),
    ]
    record = last_audit(session, "approval.rejected")
    assert (record.actor_user_id, record.details["status"]) == (manager.id, "rejected")


@pytest.mark.parametrize("first", ["approve", "reject"])
def test_a_decision_is_final(session, case, ask, decide, cancel, first):
    request_id = ask().id
    assert decide("manager", first, request_id).status_code == 200
    before = saved(session, case)
    for name in ("manager", "agent_manager"):
        for route in ("approve", "reject"):
            assert outcome(decide(name, route, request_id)) == (409, "already_decided")
        assert outcome(cancel(name, request_id)) == (409, "already_decided")
    assert saved(session, case) == before


def test_a_rejected_refund_can_be_proposed_again(session, case, ask, decide):
    first = ask().id
    assert decide("manager", "reject", first).status_code == 200
    session.refresh(case)
    assert ask().id != first


@pytest.mark.parametrize("route", ["approve", "reject"])
def test_deciding_on_an_escalated_case(session, case, ask, decide, route):
    """The case stays with its manager (D6)."""
    request = ask()
    case.status = S.ESCALATED
    session.commit()
    version = case.version
    assert decide("manager", route, request.id).status_code == 200
    session.refresh(case)
    assert (case.status, case.version) == (S.ESCALATED, version)


# --- Notes ----------------------------------------------------------------------


@pytest.fixture
def late(session, shop, case, ask):
    """A return flagged as later than the policy allows."""
    delivered_at = case.created_at - timedelta(days=31)
    set_order(session, shop.a.order, status=OrderStatus.DELIVERED, delivered_at=delivered_at)
    request = ask(reason_code=RefundReason.RETURN)
    assert request.outside_window is True
    return request


@pytest.mark.parametrize("note", [..., None, "", " \n\t"])
def test_a_flagged_request_needs_a_note(session, case, late, decide, note):  # D22
    before = saved(session, case)
    assert outcome(decide("manager", "approve", late.id, note)) == (422, "missing_content")
    assert saved(session, case) == before
    response = decide("manager", "approve", late.id)
    assert (response.status_code, response.json()["decision_note"]) == (200, NOTE)


@pytest.mark.parametrize("note", [..., None, "", " \n\t"])
def test_other_approvals_need_no_note(ask, decide, note):
    response = decide("manager", "approve", ask().id, note)
    assert (response.status_code, response.json()["decision_note"]) == (200, None)


@pytest.mark.parametrize(
    ("note", "code"),
    [
        (..., None),
        (None, None),
        ("x" * 1001, None),
        ("", "missing_content"),
        (" \n\t", "missing_content"),
        ("a\x00b", "invalid_content"),
    ],
)
def test_a_rejection_needs_a_usable_note(session, case, ask, decide, note, code):
    request_id = ask().id
    before = saved(session, case)
    assert outcome(decide("manager", "reject", request_id, note)) == (422, code)
    assert saved(session, case) == before


def test_an_approval_note_must_be_usable(session, case, ask, decide):
    request_id = ask().id
    before = saved(session, case)
    for note, code in (("x" * 1001, None), ("a\x00b", "invalid_content")):
        assert outcome(decide("manager", "approve", request_id, note)) == (422, code)
    assert saved(session, case) == before
    assert decide("manager", "approve", request_id, "x" * 1000).status_code == 200


@pytest.mark.parametrize("route", ["approve", "reject"])
@pytest.mark.parametrize("extra", [{"amount": "1.00"}, {"status": "executed"}, {"version": 1}])
def test_a_decision_cannot_carry_anything_else(session, case, ask, decide, route, extra):
    request_id = ask().id
    before = saved(session, case)
    assert outcome(decide("manager", route, request_id, **extra)) == (422, None)
    assert saved(session, case) == before


# --- Limits, deadlines and the order, as they are when deciding -------------------


@pytest.mark.parametrize(
    ("amount", "expected"),
    [
        ("49999.99", (200, None)),
        ("50000.00", (200, None)),
        ("50000.01", (422, "amount_over_limit")),
    ],
)
def test_the_approval_limit(session, shop, case, ask, decide, amount, expected):  # D20
    set_order(session, shop.a.order, amount=Decimal(amount))
    session.refresh(shop.a.order)
    # Proposed while the limit was higher; the application's limit is the default.
    higher = type(RULES)(
        Decimal(90_000),
        Decimal(90_000),
        RULES.overdue_after,
        RULES.expires_after,
        RULES.start_within,
    )
    request_id = ask("agent_manager", rules=higher).id
    before = saved(session, case)
    assert outcome(decide("manager", "approve", request_id)) == expected
    if expected[0] != 200:
        assert saved(session, case) == before
        assert decide("manager", "reject", request_id).status_code == 200


@pytest.mark.parametrize("route", ["approve", "reject"])
def test_nothing_is_decided_once_expired(session, world, case, cancel, decide, monkeypatch, route):
    """At the very moment, and before it, by the database clock."""
    request = old_request(session, case, world.users["agent"], age=timedelta(hours=1))
    order = session.get_one(Order, case.order_id)
    set_order(session, order, amount=Decimal(5))
    session.refresh(order)
    before = saved(session, case)
    moment = timedelta(microseconds=1)
    monkeypatch.setattr(case_repository, "clock", lambda _: request.expires_at)
    assert outcome(decide("manager", route, request.id)) == (409, "approval_expired")
    assert saved(session, case) == before
    monkeypatch.setattr(case_repository, "clock", lambda _: request.expires_at - moment)
    assert decide("manager", route, request.id).status_code == 200


def test_an_expired_request_is_refused_without_the_worker(session, world, case, cancel, decide):
    request = old_request(session, case, world.users["agent"], age=timedelta(hours=72))
    for route in ("approve", "reject"):
        assert outcome(decide("manager", route, request.id)) == (409, "approval_expired")
    assert cancel("manager", request.id).status_code == 200  # D25


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"refunded": True}, "already_refunded"),
        ({"amount": Decimal("10.51")}, "order_changed"),
        ({"amount": Decimal("0.01")}, "order_changed"),
        ({"currency": "USD"}, "order_changed"),
        ({"status": OrderStatus.DELIVERED, "delivered_at": func.now()}, "order_changed"),
    ],
)
def test_an_order_that_changed_is_not_approved_but_can_be_rejected(
    session, shop, case, ask, decide, change, code
):
    request_id = ask().id
    set_order(session, shop.a.order, **change)
    session.refresh(shop.a.order)
    before = saved(session, case)
    assert outcome(decide("manager", "approve", request_id)) == (409, code)
    assert saved(session, case) == before
    assert decide("manager", "reject", request_id).status_code == 200
    session.refresh(case)
    assert case.status is S.IN_PROGRESS


def deactivated(session, user):
    user.is_active = False


def demoted(session, user):
    user.roles = [get_role(session, RoleName.AUDITOR)]


def made_customer(session, user):  # R3
    user.roles = [*user.roles, get_role(session, RoleName.CUSTOMER)]


@pytest.mark.parametrize("change", [deactivated, demoted, made_customer])
def test_the_proposer_must_still_be_eligible(session, world, case, ask, decide, change):
    request_id = ask().id
    change(session, world.users["agent"])
    session.commit()
    before = saved(session, case)
    assert outcome(decide("manager", "approve", request_id)) == (409, "proposer_not_eligible")
    assert saved(session, case) == before
    assert decide("manager", "reject", request_id).status_code == 200


def test_reassigning_the_case_does_not_matter(session, world, case, ask, decide):
    request_id = ask().id
    case.assigned_to_user_id = world.users["teammate"].id
    session.commit()
    assert decide("manager", "approve", request_id).status_code == 200


def test_a_manager_still_needs_the_role(session, world, case, ask, decide):
    request_id = ask().id
    demoted(session, world.users["manager"])
    session.commit()
    for route in ("approve", "reject"):
        assert outcome(decide("manager", route, request_id)) == (403, "forbidden")


# --- Secrecy --------------------------------------------------------------------


@pytest.mark.parametrize("route", ["approve", "reject"])
def test_customers_and_records_never_see_the_note(
    client, session, world, auth, case, ask, decide, caplog, capsys, route
):
    request = ask()
    assert decide("manager", route, request.id).status_code == 200
    owner, url = auth(world.users["customer_a"]), f"{CASES}/{case.id}"
    detail = client.get(url, headers=owner)
    assert set(detail.json()["case"]) == CUSTOMER_CASE_FIELDS
    assert all(set(event) == CUSTOMER_EVENT_FIELDS for event in detail.json()["events"])
    assert {event["event_type"] for event in detail.json()["events"]} == {"status_changed"}
    for response in (
        detail,
        client.get(CASES, headers=owner),
        client.get(f"{url}/notes", headers=owner),
    ):
        for secret in (NOTE, REASON, str(request.id), str(world.users["manager"].id), "approval_"):
            assert secret not in response.text.replace("waiting_for_approval", "")
    for column in (CaseEvent.details, AuditEvent.details):
        assert NOTE not in json.dumps(session.scalars(select(column)).all())
    output = capsys.readouterr()
    assert NOTE not in caplog.text + output.out + output.err


# --- All or nothing -------------------------------------------------------------


@pytest.mark.parametrize("table", ["approval_requests", "case_events", "audit_events"])
@pytest.mark.parametrize("operation", [approve_request, reject_request])
def test_nothing_is_saved_when_a_write_fails(session, world, case, ask, table, operation):
    request_id = ask().id
    before = saved(session, case)
    session.execute(
        text(
            "CREATE FUNCTION fail_write() RETURNS trigger LANGUAGE plpgsql AS "
            "$$ BEGIN RAISE EXCEPTION 'disk full' USING ERRCODE = '53100'; END $$"
        )
    )
    session.execute(
        text(
            f"CREATE TRIGGER fail_write AFTER INSERT OR UPDATE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION fail_write()"
        )
    )
    session.commit()
    with pytest.raises(DBAPIError):
        operation(session, world.callers["manager"], RULES, request_id, note=NOTE)
    session.execute(text(f"DROP TRIGGER fail_write ON {table}"))
    session.commit()  # would also persist anything the service had left pending
    assert saved(session, case) == before


# --- Concurrency, with separate connections and real commits --------------------


@pytest.fixture
def second_manager(engine, pending, password_hash):
    with Session(engine, expire_on_commit=False) as session:
        user = User(
            email="manager2@example.com",
            full_name="Second Manager",
            password_hash=password_hash,
            roles=[get_role(session, RoleName.MANAGER)],
        )
        session.add(user)
        session.commit()
        return user


def approve(user, live):
    return do(user, approve_request, RULES, live.request.id, note=NOTE)


def reject(user, live):
    return do(user, reject_request, RULES, live.request.id, note=NOTE)


def withdraw(user, live):
    return do(user, cancel_request, live.request.id)


ENDINGS = {approve: "approved", reject: "rejected", withdraw: "cancelled"}


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (approve, approve),
        (approve, reject),
        (approve, withdraw),
        (reject, approve),
        (reject, reject),
        (reject, withdraw),
        (withdraw, approve),
        (withdraw, reject),
    ],
)
def test_of_two_simultaneous_decisions_exactly_one_counts(
    engine, pending, second_manager, first, second
):
    won, lost = run_in_order(
        engine, first(pending.manager, pending), second(second_manager, pending)
    )
    assert isinstance(won, ApprovalView)
    assert isinstance(lost, AlreadyDecidedError)
    row, requests, _ = committed(engine, pending.case.id)
    assert requests == [ENDINGS[first]]
    if first is approve:
        assert row == (S.WAITING_FOR_APPROVAL, pending.version)
    else:
        assert row == (S.IN_PROGRESS, pending.version + 1)  # released once
    actions = [f"approval.{ending}" for ending in ENDINGS.values()]
    assert sum(audited(engine, action) for action in actions) == 1


@pytest.mark.parametrize("change", ["escalate", "edit", "unassign", "reply"])
@pytest.mark.parametrize("decision", [approve, reject])
def test_a_decision_after_a_simultaneous_case_change(engine, pending, decision, change):
    """The decision waits, then applies to the case as it has become."""
    changed, decided = run_in_order(
        engine, case_changes(pending)[change], decision(pending.manager, pending)
    )
    assert not isinstance(changed, Exception)
    assert isinstance(decided, ApprovalView)
    (status, version), requests, _ = committed(engine, pending.case.id)
    assert requests == [ENDINGS[decision]]
    if change == "escalate":
        assert (status, version) == (S.ESCALATED, pending.version + 1)
    elif decision is approve:
        assert (status, version) == (S.WAITING_FOR_APPROVAL, pending.version + 1)
    else:
        assert (status, version) == (S.IN_PROGRESS, pending.version + 2)


@pytest.mark.parametrize("change", ["escalate", "edit", "unassign", "reply"])
@pytest.mark.parametrize("decision", [approve, reject])
def test_a_case_change_after_a_simultaneous_decision(engine, pending, decision, change):
    decided, changed = run_in_order(
        engine, decision(pending.manager, pending), case_changes(pending)[change]
    )
    assert isinstance(decided, ApprovalView)
    status, requests, _ = committed(engine, pending.case.id)
    assert requests == [ENDINGS[decision]]
    if decision is reject and change != "reply":
        # Based on a version from before the release.
        assert isinstance(changed, StaleCaseError)
        assert status == (S.IN_PROGRESS, pending.version + 1)
    else:
        # Approving leaves the case as it was, and replies need no version (D18).
        assert not isinstance(changed, Exception)
        expected = S.WAITING_FOR_APPROVAL if decision is approve else S.IN_PROGRESS
        assert status[0] is (S.ESCALATED if change == "escalate" else expected)


def test_an_order_changed_while_the_approval_waits(engine, pending):
    def change(session, _caller):
        session.execute(
            update(Order).where(Order.id == pending.order.id).values(amount=Decimal("99.00"))
        )
        session.commit()

    _, refused = run_in_order(
        engine, do(pending.manager, change), approve(pending.manager, pending)
    )
    assert isinstance(refused, OrderChangedError)
    assert committed(engine, pending.case.id)[1] == ["pending"]


@pytest.mark.parametrize("decision", [approve, reject])
def test_a_manager_demoted_while_their_decision_waits(engine, pending, decision):
    def demote(session, _caller):
        demoted(session, session.get_one(User, pending.manager.id))
        session.execute(update(Order).where(Order.id == pending.order.id).values(category="Other"))
        session.commit()

    _, refused = run_in_order(
        engine, do(pending.agents[1], demote), decision(pending.manager, pending)
    )
    assert isinstance(refused, CasePermissionError)
    assert committed(engine, pending.case.id)[1] == ["pending"]


def test_a_request_that_expires_while_the_approval_waits(engine, pending, monkeypatch):
    """The time is read after waiting for the locks, not before."""
    expires_at = pending.request.expires_at
    times = iter([expires_at - timedelta(seconds=1), expires_at])
    monkeypatch.setattr(approval_service.case_repository, "clock", lambda _: next(times))
    user, operation, args, kwargs = approve(pending.manager, pending)
    with pytest.raises(ApprovalExpiredError):
        in_own_session(engine, user, operation, *args, **kwargs)()
    assert committed(engine, pending.case.id)[1] == ["pending"]


@pytest.mark.parametrize("decision", [approve, reject])
def test_a_lock_timeout_saves_nothing(engine, pending, monkeypatch, decision):
    monkeypatch.setattr(case_assignment, "LOCK_TIMEOUT_MS", 100)
    before = committed(engine, pending.case.id)
    user, operation, args, kwargs = decision(pending.manager, pending)
    run = in_own_session(engine, user, operation, *args, **kwargs)
    with engine.connect() as blocker:
        blocker.execute(select(Case.id).where(Case.id == pending.case.id).with_for_update())
        with pytest.raises(ConcurrentUpdateError):
            run()
        blocker.rollback()
    assert committed(engine, pending.case.id) == before
    assert isinstance(run(), ApprovalView)  # and can be retried
