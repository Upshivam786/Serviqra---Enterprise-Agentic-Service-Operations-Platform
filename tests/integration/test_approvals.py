"""Proposing, reading and cancelling approval requests (Phase 3, slice 3)."""

import json
from datetime import timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.db import get_session
from app.main import create_app
from app.models import (
    ApprovalRequest,
    AuditEvent,
    Case,
    CaseCategory,
    CaseEvent,
    CasePriority,
    CaseStatus,
    Order,
    OrderStatus,
    RefundReason,
    RoleName,
    User,
)
from app.repositories.users import get_role
from app.services import approvals as approval_service
from app.services import case_assignment
from app.services.approvals import cancel_request, propose_refund
from app.services.case_assignment import assign_case, claim_case
from app.services.case_edits import edit_case
from app.services.case_lifecycle import change_status, escalate_case
from app.services.case_notes import add_reply
from app.services.errors import (
    AlreadyDecidedError,
    ApprovalNotFoundError,
    ApprovalOpenError,
    CaseNotFoundError,
    CasePermissionError,
    ConcurrentUpdateError,
    InvalidContentError,
    StaleCaseError,
)
from tests.integration.test_case_api import (
    CUSTOMER_CASE_FIELDS,
    CUSTOMER_EVENT_FIELDS,
    documented_codes,
)
from tests.integration.test_case_assignment import outcome, run_together, set_status
from tests.integration.test_case_lifecycle import (
    AGENT,
    MANAGER,
    RELATIONS,
    hold_until_all_have_read,
    in_own_session,
)
from tests.integration.test_case_notes import do, run_in_order
from tests.unit.test_approval_policy import RULES

CASES, APPROVALS = "/api/v1/cases", "/api/v1/approvals"
S = CaseStatus
REASON = "Synthetic refund reason 9K2"
APPROVAL_FIELDS = {
    "id",
    "action",
    "simulated",
    "case_id",
    "order_id",
    "amount",
    "currency",
    "reason_code",
    "reason",
    "outside_window",
    "status",
    "overdue",
    "needs_attention",
    "requested_by_user_id",
    "asked_by_ai",
    "run_id",
    "case_changes",
    "created_at",
    "overdue_after",
    "expires_at",
    "decided_by_user_id",
    "decided_at",
    "decision_note",
    "start_by",
    "attempts",
    "provider_reference",
    "failure_code",
    "cancelled_by_user_id",
    "finished_at",
}
FORBIDDEN = {"detail": "Insufficient permissions.", "code": "forbidden"}
NOT_FOUND = {"detail": "Approval request not found.", "code": "approval_not_found"}
CUSTOMERS = ("customer_a", "customer_b", "unlinked_customer")


@pytest.fixture
def case(session, world, shop):
    """Customer A's case about their order, in progress and assigned to `agent`."""
    case = world.cases["a_agent"]
    case.order_id = shop.a.order.id
    set_status(session, case, S.IN_PROGRESS)
    session.refresh(shop.a.order)  # the amount as stored, not the text the fixture was given
    return case


@pytest.fixture
def propose(client, world, auth):
    def propose(name, case, *, version=None, client=client, **body):
        body = {
            "action": "create_refund_request",
            "reason_code": "not_delivered",
            "reason": REASON,
            "version": version or case.version,
        } | body
        # Encoded here because the test client cannot send escaped surrogates itself.
        content = json.dumps({key: value for key, value in body.items() if value is not ...})
        headers = auth(world.users[name]) | {"Content-Type": "application/json"}
        return client.post(f"{CASES}/{case.id}/approvals", content=content, headers=headers)

    return propose


@pytest.fixture
def cancel(client, world, auth):
    def cancel(name, approval_id):
        url = f"{APPROVALS}/{approval_id}/cancel"
        return client.post(url, headers=auth(world.users[name]))

    return cancel


@pytest.fixture
def read(client, world, auth):
    def read(name, path="", **params):
        return client.get(f"{APPROVALS}{path}", params=params, headers=auth(world.users[name]))

    return read


def saved(session, case):
    """The durable case and requests, and the number of durable records about them."""
    session.rollback()
    row = session.execute(select(Case.status, Case.version).where(Case.id == case.id)).one()
    requests = session.execute(
        select(ApprovalRequest.id, ApprovalRequest.status).order_by(ApprovalRequest.id)
    ).all()
    counts = [
        session.scalar(select(func.count()).select_from(model)) for model in (CaseEvent, AuditEvent)
    ]
    return tuple(row), [tuple(request) for request in requests], counts


def history(session, case):
    events = session.scalars(
        select(CaseEvent).where(CaseEvent.case_id == case.id).order_by(CaseEvent.seq)
    )
    return [
        (e.event_type.value, e.visibility.value, e.from_status, e.to_status, e.actor_user_id)
        for e in events
    ]


def set_order(session, order, **values):
    for name, value in values.items():
        setattr(order, name, value)
    session.commit()


# --- Proposing: every role and status -------------------------------------------


def expected_proposal(name, relation, status):
    """The rules of the design, written independently of the policy module."""
    if name in (*CUSTOMERS, "roleless"):
        return 403, "forbidden"  # whether or not the case is theirs
    if relation is None:
        return 404, "case_not_found"
    if relation not in ({MANAGER} if status is S.ESCALATED else {AGENT, MANAGER}):
        return 403, "forbidden"
    if status is S.CLOSED:
        return 409, "case_closed"
    if status not in (S.IN_PROGRESS, S.ESCALATED):
        return 409, "invalid_transition"
    return 201, None


@pytest.mark.parametrize("status", list(S))
@pytest.mark.parametrize(("name", "case_name", "relation"), RELATIONS)
def test_who_may_propose_in_which_status(
    session, world, shop, propose, name, case_name, relation, status
):
    case = world.cases[case_name]
    case.order_id = shop.a.order.id
    set_status(session, case, status)
    session.refresh(shop.a.order)
    before = saved(session, case)
    response = propose(name, case)
    expected = expected_proposal(name, relation, status)
    assert outcome(response) == expected
    if expected[0] != 201:
        assert saved(session, case) == before
        return
    (status_after, version), requests, _ = saved(session, case)
    assert (status_after, version) == (S.WAITING_FOR_APPROVAL, before[0][1] + 1)
    assert len(requests) == 1


def test_a_proposal_is_recorded_completely(session, world, shop, case, propose):
    version, agent = case.version, world.users["agent"]
    response = propose("agent", case)
    assert response.status_code == 201
    body = response.json()
    assert set(body) == APPROVAL_FIELDS
    order = shop.a.order
    request = session.scalars(select(ApprovalRequest)).one()
    assert request.expires_at - request.created_at == timedelta(hours=72)
    assert request.overdue_after - request.created_at == timedelta(hours=24)
    assert {k: v for k, v in body.items() if not k.endswith(("_at", "_after"))} == {
        "id": str(request.id),
        "action": "create_refund_request",
        "simulated": True,
        "case_id": str(case.id),
        "order_id": str(order.id),
        "amount": "10.50",
        "currency": "INR",
        "reason_code": "not_delivered",
        "reason": REASON,
        "outside_window": False,
        "status": "pending",
        "overdue": False,
        "needs_attention": False,
        "requested_by_user_id": str(agent.id),
        "asked_by_ai": False,
        "run_id": None,
        "case_changes": None,
        "decided_by_user_id": None,
        "decision_note": None,
        "start_by": None,
        "attempts": 0,
        "provider_reference": None,
        "failure_code": None,
        "cancelled_by_user_id": None,
    }
    assert body["finished_at"] is body["decided_at"] is None
    session.refresh(order)
    assert order.refunded is False  # nothing runs before a manager approves

    assert case.version == version + 1
    assert history(session, case) == [
        ("approval_requested", "internal", None, None, agent.id),
        ("status_changed", "customer", S.IN_PROGRESS, S.WAITING_FOR_APPROVAL, None),
    ]
    details = session.scalars(select(CaseEvent.details).order_by(CaseEvent.seq)).all()
    assert details == [
        {
            "approval_id": str(request.id),
            "action": "create_refund_request",
            "status": "pending",
        },
        {},
    ]
    audits = session.scalars(select(AuditEvent)).all()
    records = {a.action: (a.entity_type, a.entity_id, a.actor_user_id, a.details) for a in audits}
    assert records == {
        "approval.proposed": (
            "approval_request",
            request.id,
            agent.id,
            {
                "case_id": str(case.id),
                "order_id": str(order.id),
                "action": "create_refund_request",
                "reason_code": "not_delivered",
                "amount": "10.50",
                "currency": "INR",
                "status": "pending",
                "simulated": True,
            },
        ),
        "case.status_changed": (
            "case",
            case.id,
            None,  # the system moved the case
            {
                "from_status": "in_progress",
                "to_status": "waiting_for_approval",
                "approval_id": str(request.id),
            },
        ),
    }


# --- Limits, at and just above each boundary ------------------------------------


@pytest.mark.parametrize(
    ("name", "amount", "expected"),
    [
        ("agent", "10000.00", (201, None)),
        ("agent", "10000.01", (422, "amount_over_limit")),
        ("manager", "10000.01", (201, None)),
        ("manager", "50000.00", (201, None)),
        ("manager", "50000.01", (422, "amount_over_limit")),
        ("agent_manager", "50000.00", (201, None)),
        ("agent_manager", "50000.01", (422, "amount_over_limit")),
    ],
)
def test_limits(session, shop, case, propose, name, amount, expected):  # D20
    set_order(session, shop.a.order, amount=Decimal(amount))
    before = saved(session, case)
    response = propose(name, case)
    assert outcome(response) == expected
    if expected[0] == 201:
        assert response.json()["amount"] == amount
    else:
        assert response.json()["detail"] == "The refund amount is above the limit for your role."
        assert saved(session, case) == before


def test_limits_and_deadlines_are_settings(session, settings, case, propose):  # D20, D21
    changed = settings.model_copy(
        update={
            "refund_agent_limit": Decimal("10.49"),
            "refund_manager_limit": Decimal("10.50"),
            "approval_overdue_hours": 1,
            "approval_expiry_hours": 2,
        }
    )
    app = create_app(changed)
    app.dependency_overrides[get_session] = lambda: session
    with TestClient(app) as client:
        assert outcome(propose("agent", case, client=client)) == (422, "amount_over_limit")
        body = propose("manager", case, client=client).json()
    request = session.get_one(ApprovalRequest, UUID(body["id"]))
    assert request.overdue_after - request.created_at == timedelta(hours=1)
    assert request.expires_at - request.created_at == timedelta(hours=2)


# --- The order and the request's values -----------------------------------------


@pytest.mark.parametrize(
    ("change", "reason_code", "expected"),
    [
        ({"refunded": True}, "not_delivered", (409, "already_refunded")),
        ({"currency": "USD"}, "not_delivered", (422, "unsupported_currency")),
        ({"amount": 0}, "not_delivered", (422, "not_refundable")),
        ({}, "return", (422, "not_refundable")),
        ({}, "damaged_or_incorrect", (422, "not_refundable")),
        (
            {"status": OrderStatus.DELIVERED, "delivered_at": func.now()},
            "not_delivered",
            (422, "not_refundable"),
        ),
    ],
)
def test_orders_that_cannot_be_refunded(
    session, shop, case, propose, change, reason_code, expected
):
    set_order(session, shop.a.order, **change)
    session.refresh(shop.a.order)
    before = saved(session, case)
    assert outcome(propose("manager", case, reason_code=reason_code)) == expected
    assert saved(session, case) == before


def test_a_case_without_an_order(session, world, propose):
    case = world.cases["b_agent_in_other_team"]
    set_status(session, case, S.IN_PROGRESS)
    before = saved(session, case)
    assert outcome(propose("agent", case)) == (422, "case_without_order")
    assert saved(session, case) == before


@pytest.mark.parametrize(
    ("reason_code", "days", "late"),
    [
        ("return", 30, False),
        ("return", 31, True),
        ("damaged_or_incorrect", 7, False),
        ("damaged_or_incorrect", 8, True),
    ],
)
def test_late_requests_are_flagged_not_refused(
    session, shop, case, propose, reason_code, days, late
):  # D22: the case's creation counts as the day of the report
    delivered_at = case.created_at - timedelta(days=days)
    set_order(session, shop.a.order, status=OrderStatus.DELIVERED, delivered_at=delivered_at)
    response = propose("agent", case, reason_code=reason_code)
    assert response.status_code == 201
    assert response.json()["outside_window"] is late


@pytest.mark.parametrize(
    "extra",
    [
        {"amount": "1.00"},
        {"currency": "USD"},
        {"order_id": str(uuid4())},
        {"status": "approved"},
        {"requested_by_user_id": str(uuid4())},
        {"expires_at": "2030-01-01T00:00:00Z"},
        {"action": "cancel_order"},
        {"action": ...},
        {"reason_code": "gift"},
        {"reason_code": ...},
        {"reason": ...},
        {"reason": "x" * 1001},
        {"version": -1},
        {"version": ...},
    ],
)
def test_the_request_cannot_carry_anything_else(session, case, propose, extra):  # D19
    before = saved(session, case)
    response = propose("manager", case, **extra)
    assert response.status_code == 422
    assert "code" not in response.json()  # refused before any rule is looked at
    assert saved(session, case) == before


@pytest.mark.parametrize(
    ("reason", "code"),
    [("", "missing_content"), (" \n\t", "missing_content"), ("a\x00b", "invalid_content")],
)
def test_unusable_reasons_are_refused(session, case, propose, reason, code):
    before = saved(session, case)
    assert outcome(propose("agent", case, reason=reason)) == (422, code)
    assert saved(session, case) == before


def test_the_service_checks_the_reason_itself(session, world, case):
    for reason in ("x" * 1001, "\ud800"):
        with pytest.raises(InvalidContentError):
            propose_refund(
                session,
                world.callers["agent"],
                RULES,
                case.id,
                version=case.version,
                reason_code=RefundReason.NOT_DELIVERED,
                reason=reason,
            )


def test_an_outdated_version_is_refused(session, case, propose):
    before = saved(session, case)
    for name in ("agent", "manager"):
        assert outcome(propose(name, case, version=case.version + 1)) == (409, "stale_version")
    assert saved(session, case) == before


# --- One request at a time ------------------------------------------------------


def test_one_open_request_per_order_and_per_case(session, world, shop, case, propose, cancel):
    second = Case(
        customer_id=shop.a.customer.id,
        order_id=shop.a.order.id,
        created_by_user_id=shop.a.user.id,
        subject="Same order again",
        description="Still nothing",
        category=CaseCategory.ORDERS_DELIVERY,
        status=S.IN_PROGRESS,
    )
    session.add(second)
    session.commit()
    first = propose("agent", case).json()
    before = saved(session, second)
    # Another case about the order, and the same case.
    assert outcome(propose("manager", second)) == (409, "approval_open")
    assert outcome(propose("manager", case)) == (409, "approval_open")
    assert saved(session, second) == before

    assert cancel("agent", first["id"]).status_code == 200
    assert propose("manager", second).status_code == 201
    assert outcome(propose("agent", case)) == (409, "approval_open")


def test_a_cancelled_request_can_be_proposed_again(session, case, propose, cancel):
    ids = set()
    for _ in range(3):
        body = propose("agent", case).json()
        assert cancel("agent", body["id"]).status_code == 200
        session.refresh(case)
        assert case.status is S.IN_PROGRESS
        ids.add(body["id"])
    assert len(ids) == 3


# --- Escalated cases ------------------------------------------------------------


def test_an_escalated_case_is_held_until_its_request_ends(
    client, session, world, auth, case, propose, cancel
):  # D23, D25
    request_id = propose("agent", case).json()["id"]
    manager = auth(world.users["manager"])

    def post(route, **body):
        body = {"version": case.version} | body
        return client.post(f"{CASES}/{case.id}/{route}", json=body, headers=manager)

    assert post("escalate", reason="Urgent").status_code == 200
    held = saved(session, case)

    def offered():
        return client.get(f"{CASES}/{case.id}", headers=manager).json()["status_changes"]

    assert offered() == []
    summary = {"resolution_summary": "Done"}
    assert outcome(post("status", status="resolved", **summary)) == (409, "approval_open")
    assert outcome(post("status", status="in_progress")) == (409, "approval_open")
    assert outcome(propose("manager", case)) == (409, "approval_open")
    assert saved(session, case) == held

    # Everything that does not change the status still works.
    url, headers = f"{CASES}/{case.id}", manager
    reply = client.post(f"{url}/replies", json={"body": "Hello"}, headers=headers)
    assert reply.status_code == 201
    session.refresh(case)
    edit = {"version": case.version, "priority": "high"}
    assert client.patch(url, json=edit, headers=headers).status_code == 200
    unassign = {"team_id": None, "assigned_to_user_id": None, "version": case.version}
    assert client.put(f"{url}/assignment", json=unassign, headers=headers).status_code == 200

    assert cancel("manager", request_id).status_code == 200
    session.refresh(case)
    assert case.status is S.ESCALATED  # D6: a manager moves it on, which now works
    assert history(session, case)[-1][0] == "approval_finished"
    assert offered() == ["in_progress", "resolved"]
    assert post("status", status="resolved", **summary).status_code == 200


def test_a_manager_proposes_on_an_escalated_case(session, case, propose, cancel):
    set_status(session, case, S.ESCALATED)
    assert outcome(propose("agent", case)) == (403, "forbidden")
    request_id = propose("manager", case).json()["id"]
    assert (S.ESCALATED, S.WAITING_FOR_APPROVAL) in [e[2:4] for e in history(session, case)]
    assert cancel("manager", request_id).status_code == 200
    session.refresh(case)
    assert case.status is S.IN_PROGRESS


# --- Cancelling -----------------------------------------------------------------


@pytest.mark.parametrize("proposer", ["agent", "manager"])
@pytest.mark.parametrize(
    "name",
    [
        *CUSTOMERS,
        "roleless",
        "teammate",
        "teamless_agent",
        "agent",
        "manager",
        "agent_manager",
        "administrator",
        "auditor",
    ],
)
def test_who_may_cancel(session, case, propose, cancel, name, proposer):
    request_id = propose(proposer, case).json()["id"]
    before = saved(session, case)
    if name in (*CUSTOMERS, "roleless"):
        expected = 403, "forbidden"
    elif name in ("teammate", "teamless_agent"):
        expected = 404, "approval_not_found"
    elif name in ("manager", "agent_manager") or name == proposer:
        expected = 200, None
    else:
        expected = 403, "forbidden"
    response = cancel(name, request_id)
    assert outcome(response) == expected
    if expected[0] != 200:
        assert saved(session, case) == before


def test_cancelling_releases_the_case_and_is_recorded(session, world, case, propose, cancel):
    request_id = propose("agent", case).json()["id"]
    version, manager = case.version, world.users["manager"]
    response = cancel("manager", request_id)
    assert response.status_code == 200
    body = response.json()
    assert set(body) == APPROVAL_FIELDS
    assert body["status"] == "cancelled" and body["finished_at"] is not None
    assert body["cancelled_by_user_id"] == str(manager.id)
    session.refresh(case)
    assert (case.status, case.version) == (S.IN_PROGRESS, version + 1)
    assert history(session, case)[-2:] == [
        ("approval_finished", "internal", None, None, manager.id),
        ("status_changed", "customer", S.WAITING_FOR_APPROVAL, S.IN_PROGRESS, None),
    ]
    (record,) = session.scalars(select(AuditEvent).where(AuditEvent.action == "approval.cancelled"))
    assert (record.entity_id, record.actor_user_id) == (UUID(request_id), manager.id)
    assert record.details["status"] == "cancelled"
    moves = session.scalars(select(AuditEvent).where(AuditEvent.action == "case.status_changed"))
    assert [move.actor_user_id for move in moves] == [None, None]

    # It cannot be cancelled twice.
    before = saved(session, case)
    assert outcome(cancel("agent", request_id)) == (409, "already_decided")
    assert outcome(cancel("manager", request_id)) == (409, "already_decided")
    assert saved(session, case) == before


def old_request(session, case, proposer, *, age):
    """A pending request made `age` ago, as migration 0004 would store it."""
    now = session.scalar(select(func.now()))
    request = ApprovalRequest(
        action_type="create_refund_request",
        action_payload={"reason_code": "not_delivered"},
        case_id=case.id,
        order_id=case.order_id,
        amount=5,
        currency="INR",
        reason=REASON,
        outside_window=False,
        requested_by_user_id=proposer.id,
        created_at=now - age,
        overdue_after=now - age + timedelta(hours=24),
        expires_at=now - age + timedelta(hours=72),
    )
    session.add(request)
    set_status(session, case, S.WAITING_FOR_APPROVAL)
    return request


@pytest.mark.parametrize("name", ["agent", "manager"])
def test_an_expired_request_can_still_be_cancelled(session, world, case, cancel, name):  # D25
    request = old_request(session, case, world.users["agent"], age=timedelta(days=30))
    assert cancel(name, request.id).status_code == 200
    session.refresh(case)
    assert case.status is S.IN_PROGRESS


def test_a_proposer_who_lost_the_case(session, world, case, propose, read, cancel):
    """The request is hidden from them; the new assignee reads it; a manager cancels it."""
    request_id = propose("agent", case).json()["id"]
    case.assigned_to_user_id = world.users["teammate"].id
    session.commit()
    for response in (read("agent", f"/{request_id}"), cancel("agent", request_id)):
        assert (response.status_code, response.json()) == (404, NOT_FOUND)
    assert read("agent").json() == {"items": [], "total": 0}
    assert read("teammate", f"/{request_id}").status_code == 200
    assert outcome(cancel("teammate", request_id)) == (403, "forbidden")
    assert cancel("manager", request_id).status_code == 200


# --- Reading --------------------------------------------------------------------


@pytest.fixture
def three(session, world, shop, case):
    """An overdue, a new and a cancelled request, on cases of two agents."""
    other = world.cases["b_teammate"]
    other.order_id = shop.b.order.id
    third = world.cases["b_agent_in_other_team"]
    third.order_id = shop.b.order.id
    agent = world.users["agent"]
    cancelled = old_request(session, third, agent, age=timedelta(hours=1))
    cancelled.status = "cancelled"
    cancelled.cancelled_by_user_id = agent.id
    cancelled.finished_at = func.now()
    session.commit()
    requests = {
        "cancelled": cancelled,
        "overdue": old_request(session, case, agent, age=timedelta(hours=24)),
        "new": old_request(session, other, world.users["teammate"], age=timedelta(hours=23)),
    }
    return {name: str(request.id) for name, request in requests.items()}


READABLE = {
    "agent": ["overdue", "cancelled"],
    "teammate": ["new"],
    "teamless_agent": [],
    "manager": ["overdue", "cancelled", "new"],
    "agent_manager": ["overdue", "cancelled", "new"],
    "administrator": ["overdue", "cancelled", "new"],
    "auditor": ["overdue", "cancelled", "new"],
}


@pytest.mark.parametrize("name", READABLE)
def test_who_reads_what(three, read, name):
    listed = read(name).json()
    assert [item["id"] for item in listed["items"]] == [three[key] for key in READABLE[name]]
    assert listed["total"] == len(READABLE[name])
    assert all(set(item) == APPROVAL_FIELDS for item in listed["items"])
    overdue = {item["id"]: item["overdue"] for item in listed["items"]}
    assert all(value is (key == three["overdue"]) for key, value in overdue.items())
    for key, request_id in three.items():
        response = read(name, f"/{request_id}")
        if key in READABLE[name]:
            assert response.status_code == 200
            assert response.json() in listed["items"]
        else:
            assert (response.status_code, response.json()) == (404, NOT_FOUND)


def test_filters_and_paging(world, case, three, read):
    def ids(name="manager", **params):
        body = read(name, **params).json()
        return [item["id"] for item in body["items"]], body["total"]

    assert ids(status="pending") == ([three["overdue"], three["new"]], 2)
    assert ids(status="cancelled") == ([three["cancelled"]], 1)
    assert ids(status="executed") == ([], 0)
    assert ids(case_id=case.id) == ([three["overdue"]], 1)
    assert ids(case_id=case.id, status="cancelled") == ([], 0)
    assert ids(limit=1) == ([three["overdue"]], 3)
    assert ids(limit=1, offset=2) == ([three["new"]], 3)
    # A hidden case and a missing one look the same.
    assert ids("teammate", case_id=case.id) == ids("teammate", case_id=uuid4()) == ([], 0)
    assert read("manager", status="unknown").status_code == 422
    assert read("manager", limit=101).status_code == 422


def test_hidden_and_missing_requests_answer_identically(three, read, cancel):
    for request_id in (three["overdue"], uuid4()):
        for response in (read("teammate", f"/{request_id}"), cancel("teammate", request_id)):
            assert (response.status_code, response.json()) == (404, NOT_FOUND)


def test_hidden_and_missing_cases_answer_identically(case, propose):
    class Missing:
        id, version = uuid4(), 1

    hidden, missing = propose("teammate", case), propose("teammate", Missing)
    assert hidden.status_code == missing.status_code == 404
    assert (
        hidden.json() == missing.json() == {"detail": "Case not found.", "code": "case_not_found"}
    )


@pytest.mark.parametrize("name", ["administrator", "auditor"])
def test_administrator_and_auditor_reads_are_audited(session, world, three, case, read, name):
    missing = uuid4()
    read(name, status="pending", case_id=case.id)
    read(name, f"/{three['new']}")
    read(name, f"/{missing}")
    session.rollback()  # only durable rows
    records = {
        (a.action, a.entity_type, a.entity_id, a.actor_user_id): a.details
        for a in session.scalars(select(AuditEvent))
    }
    who = world.users[name].id
    assert records == {
        ("approval.listed", "approval_request", None, who): {
            "limit": 50,
            "offset": 0,
            "status": "pending",
            "case_id": str(case.id),
            "approval_ids": [three["overdue"]],
        },
        ("approval.viewed", "approval_request", UUID(three["new"]), who): {"found": True},
        ("approval.viewed", "approval_request", missing, who): {"found": False},
    }


@pytest.mark.parametrize("name", ["agent", "manager"])
def test_working_reads_are_not_audited(session, three, read, name):
    read(name)
    read(name, f"/{three['overdue']}")
    assert session.scalar(select(func.count()).select_from(AuditEvent)) == 0


def test_nothing_is_returned_when_the_read_audit_fails(client, session, world, auth, three):
    headers = auth(world.users["auditor"])
    session.execute(text("ALTER TABLE audit_events RENAME TO audit_events_unavailable"))
    session.commit()
    for path in ("", f"/{three['new']}"):
        with pytest.raises(DBAPIError):
            client.get(f"{APPROVALS}{path}", headers=headers)
        session.rollback()


# --- Customers ------------------------------------------------------------------


@pytest.mark.parametrize("name", [*CUSTOMERS, "roleless"])
def test_customers_are_always_refused_alike(
    client, world, auth, three, case, propose, read, cancel, name
):
    """Even on their own case, and whether or not the request exists."""
    headers = auth(world.users[name])
    responses = [propose(name, case), read(name), read(name, case_id=case.id)]
    for request_id in (three["overdue"], uuid4()):
        responses += [read(name, f"/{request_id}"), cancel(name, request_id)]
        for route in ("approve", "reject"):
            url = f"{APPROVALS}/{request_id}/{route}"
            responses.append(client.post(url, json={"note": "x"}, headers=headers))
    for response in responses:
        assert (response.status_code, response.json()) == (403, FORBIDDEN)


def test_customers_only_see_the_case_status(client, session, world, auth, case, propose, cancel):
    owner, url = auth(world.users["customer_a"]), f"{CASES}/{case.id}"
    set_order(session, session.get_one(Order, case.order_id), amount=Decimal("7654.32"))
    request = propose("agent", case).json()

    def check(statuses):
        detail = client.get(url, headers=owner)
        case_body, events = detail.json()["case"], detail.json()["events"]
        assert set(case_body) == CUSTOMER_CASE_FIELDS
        assert all(set(event) == CUSTOMER_EVENT_FIELDS for event in events)
        assert case_body["status"] == statuses[-1]
        assert [(e["event_type"], e["to_status"]) for e in events] == [
            ("status_changed", status) for status in statuses
        ]
        notes = client.get(f"{url}/notes", headers=owner)
        listed = client.get(CASES, headers=owner)
        for response in (detail, notes, listed):
            for secret in (
                request["id"],
                request["requested_by_user_id"],
                REASON,
                "approval_requested",
                "approval_finished",
                "7654.32",  # in full, or it can match the microseconds of a time
                "not_delivered",
            ):
                assert secret not in response.text

    check(["waiting_for_approval"])
    order = client.get(f"/api/v1/orders/{case.order_id}", headers=owner).json()
    assert order["refunded"] is False
    assert cancel("manager", request["id"]).status_code == 200
    check(["waiting_for_approval", "in_progress"])

    # Staff who can see the case do see the request in its history.
    staff = client.get(url, headers=auth(world.users["agent"])).json()["events"]
    assert [e["event_type"] for e in staff] == [
        "approval_requested",
        "status_changed",
        "approval_finished",
        "status_changed",
    ]


def test_the_reason_is_stored_with_the_request_only(
    session, case, propose, read, cancel, caplog, capsys
):
    request_id = propose("agent", case).json()["id"]
    read("auditor", f"/{request_id}")
    cancel("agent", request_id)
    for column in (CaseEvent.details, AuditEvent.details):
        assert REASON not in json.dumps(session.scalars(select(column)).all())
    output = capsys.readouterr()
    assert REASON not in caplog.text + output.out + output.err


def test_every_route_needs_a_token_and_a_single_kind_of_role(client, case, make_user, auth):
    both = auth(make_user(RoleName.CUSTOMER, RoleName.MANAGER, email="both@example.com"))
    body = {
        "action": "create_refund_request",
        "reason_code": "not_delivered",
        "reason": REASON,
        "version": 1,
    }
    for method, url, json_body in (
        ("POST", f"{CASES}/{case.id}/approvals", body),
        ("GET", APPROVALS, None),
        ("GET", f"{APPROVALS}/{uuid4()}", None),
        ("POST", f"{APPROVALS}/{uuid4()}/cancel", None),
        ("POST", f"{APPROVALS}/{uuid4()}/approve", {}),
        ("POST", f"{APPROVALS}/{uuid4()}/reject", {"note": "No"}),
    ):
        assert client.request(method, url, json=json_body).status_code == 401
        assert outcome(client.request(method, url, json=json_body, headers=both)) == (
            403,
            "role_conflict",
        )


def test_openapi_describes_the_approval_routes(client):
    models = client.get("/openapi.json").json()["components"]["schemas"]
    assert set(models["ApprovalResponse"]["properties"]) == APPROVAL_FIELDS
    assert models["ApprovalCreateRequest"]["additionalProperties"] is False
    refused = {"403": {"forbidden", "role_conflict"}}
    assert documented_codes(client, "post", f"{CASES}/{{case_id}}/approvals") == refused | {
        "404": {"case_not_found"},
        "409": {
            "approval_open",
            "already_refunded",
            "case_closed",
            "invalid_transition",
            "stale_version",
            "concurrent_update",
        },
        "422": {
            "amount_over_limit",
            "case_without_order",
            "not_refundable",
            "unsupported_currency",
            "missing_content",
            "invalid_content",
        },
    }
    assert documented_codes(client, "get", APPROVALS) == refused
    missing = refused | {"404": {"approval_not_found"}}
    assert documented_codes(client, "get", f"{APPROVALS}/{{approval_id}}") == missing
    assert documented_codes(client, "post", f"{APPROVALS}/{{approval_id}}/cancel") == missing | {
        "409": {"already_decided", "concurrent_update"}
    }
    decided = {"already_decided", "approval_expired", "case_changed", "concurrent_update"}
    note = {"missing_content", "invalid_content"}
    assert documented_codes(client, "post", f"{APPROVALS}/{{approval_id}}/reject") == {
        "403": {"forbidden", "role_conflict", "own_proposal"},
        "404": {"approval_not_found"},
        "409": decided,
        "422": note,
    }
    assert documented_codes(client, "post", f"{APPROVALS}/{{approval_id}}/approve") == {
        "403": {"forbidden", "role_conflict", "own_proposal"},
        "404": {"approval_not_found"},
        "409": decided
        | {"invalid_transition", "already_refunded", "order_changed", "proposer_not_eligible"},
        "422": note | {"amount_over_limit"},
    }


# --- All or nothing -------------------------------------------------------------


@pytest.mark.parametrize("table", ["approval_requests", "case_events", "audit_events"])
@pytest.mark.parametrize("operation", ["propose", "cancel"])
def test_nothing_is_saved_when_a_write_fails(session, world, case, table, operation):
    agent = world.callers["agent"]

    def propose():
        return propose_refund(
            session,
            agent,
            RULES,
            case.id,
            version=case.version,
            reason_code=RefundReason.NOT_DELIVERED,
            reason=REASON,
        )

    request_id = propose().request.id if operation == "cancel" else None
    before = saved(session, case)
    # A real database failure on writing. The test transaction rolls the trigger back.
    session.execute(
        text(
            "CREATE FUNCTION fail_write() RETURNS trigger LANGUAGE plpgsql AS "
            "$$ BEGIN RAISE EXCEPTION 'disk full' USING ERRCODE = '53100'; END $$"
        )
    )
    # After the row is written, so everything before it has been written too.
    session.execute(
        text(
            f"CREATE TRIGGER fail_write AFTER INSERT OR UPDATE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION fail_write()"
        )
    )
    session.commit()
    with pytest.raises(DBAPIError):
        propose() if operation == "propose" else cancel_request(session, agent, request_id)
    session.execute(text(f"DROP TRIGGER fail_write ON {table}"))
    session.commit()  # would also persist anything the service had left pending
    assert saved(session, case) == before


# --- Concurrency, with separate connections and real commits --------------------


@pytest.fixture
def working(engine, live):
    """The live case (version 3), in progress with the first agent, and a second
    case (version 1) about the same order, in progress and unassigned."""
    case_id = live.case.id
    with Session(engine, expire_on_commit=False) as session:
        customer_id = live.case.customer_id
        order = Order(
            order_number="LIVE-1",
            customer_id=customer_id,
            status=OrderStatus.DELAYED,
            category="Books",
            amount="10.50",
            currency="INR",
        )
        session.add(order)
        session.flush()
        session.execute(
            update(Case).where(Case.id == case_id).values(order_id=order.id, status=S.OPEN)
        )
        second = Case(
            customer_id=customer_id,
            order_id=order.id,
            created_by_user_id=live.customer.id,
            team_id=live.team.id,
            subject="Parcel",
            description="Again",
            category=CaseCategory.ORDERS_DELIVERY,
            status=S.IN_PROGRESS,
        )
        session.add(second)
        session.commit()
        live.order, live.second = order, second
        live.version = session.scalar(select(Case.version).where(Case.id == case_id))
    in_own_session(engine, live.agents[0], claim_case, case_id)()
    live.version += 1
    in_own_session(
        engine,
        live.agents[0],
        change_status,
        case_id,
        version=live.version,
        status=S.IN_PROGRESS,
    )()
    live.version += 1
    return live


def proposal(user, case_id, version):
    return do(
        user,
        propose_refund,
        RULES,
        case_id,
        version=version,
        reason_code=RefundReason.NOT_DELIVERED,
        reason=REASON,
    )


@pytest.fixture
def pending(engine, working):
    """The live case with a pending request by the first agent."""
    user, operation, args, kwargs = proposal(working.agents[0], working.case.id, working.version)
    working.request = in_own_session(engine, user, operation, *args, **kwargs)().request
    working.version += 1
    return working


def committed(engine, case_id):
    """The case's status and version, its requests' states, and its status changes."""
    with Session(engine) as session:
        case = session.get_one(Case, case_id)
        states = session.scalars(
            select(ApprovalRequest.status).where(ApprovalRequest.case_id == case_id)
        ).all()
        moves = session.scalars(
            select(CaseEvent.to_status)
            .where(CaseEvent.case_id == case_id, CaseEvent.to_status.is_not(None))
            .order_by(CaseEvent.seq)
        ).all()
        return (case.status, case.version), [state.value for state in states], moves


def audited(engine, action):
    with Session(engine) as session:
        query = select(func.count()).select_from(AuditEvent).where(AuditEvent.action == action)
        return session.scalar(query)


@pytest.mark.parametrize("same_case", [True, False])
def test_of_two_simultaneous_proposals_for_an_order_exactly_one_succeeds(
    engine, working, monkeypatch, same_case
):
    """Both have read and checked everything before either writes."""
    hold_until_all_have_read(monkeypatch, approval_service)
    rival = (working.case.id, working.version) if same_case else (working.second.id, 1)
    first = proposal(working.agents[0], working.case.id, working.version)
    second = proposal(working.manager, *rival)
    results = run_together(
        *(in_own_session(engine, user, op, *args, **kw) for user, op, args, kw in (first, second))
    )
    winners = [r for r in results if isinstance(r, approval_service.ApprovalView)]
    (loser,) = [r for r in results if not isinstance(r, approval_service.ApprovalView)]
    assert len(winners) == 1
    assert isinstance(loser, StaleCaseError if same_case else ApprovalOpenError)

    with Session(engine) as session:
        request = session.scalars(select(ApprovalRequest)).one()
        waiting = session.scalars(select(Case.id).where(Case.status == S.WAITING_FOR_APPROVAL))
        assert waiting.all() == [request.case_id]  # the loser's case was not touched
    assert audited(engine, "approval.proposed") == 1


def test_a_proposal_waits_for_a_rival_and_then_fails(engine, working):
    """The unique index decides, even when the rival is only visible once committed."""
    first, second = run_in_order(
        engine,
        proposal(working.agents[0], working.case.id, working.version),
        proposal(working.manager, working.second.id, 1),
    )
    assert isinstance(first, approval_service.ApprovalView)
    assert isinstance(second, ApprovalOpenError)
    assert committed(engine, working.second.id) == ((S.IN_PROGRESS, 1), [], [])


def case_changes(live):
    """Every kind of change to the live case, based on its current version."""
    manager, case_id, version = live.manager, live.case.id, live.version
    return {
        "escalate": do(manager, escalate_case, case_id, version=version, reason="Why"),
        "resolve": do(
            live.agents[0],
            change_status,
            case_id,
            version=version,
            status=S.RESOLVED,
            resolution_summary="Done",
        ),
        "edit": do(manager, edit_case, case_id, version=version, priority=CasePriority.HIGH),
        "unassign": do(
            manager, assign_case, case_id, version=version, team_id=None, assignee_id=None
        ),
        "reply": do(live.customer, add_reply, case_id, body="Any news?"),
    }


@pytest.mark.parametrize("change", ["escalate", "resolve", "edit", "unassign", "reply"])
def test_a_proposal_after_a_simultaneous_case_change(engine, working, change):
    changed, refused = run_in_order(
        engine,
        case_changes(working)[change],
        proposal(working.agents[0], working.case.id, working.version),
    )
    assert not isinstance(changed, Exception)
    assert isinstance(refused, StaleCaseError)
    (status, version), requests, _ = committed(engine, working.case.id)
    assert version == working.version + 1 and requests == []
    assert status is not S.WAITING_FOR_APPROVAL


@pytest.mark.parametrize("change", ["escalate", "resolve", "edit", "unassign", "reply"])
def test_a_case_change_after_a_simultaneous_proposal(engine, working, change):
    proposed, changed = run_in_order(
        engine,
        proposal(working.agents[0], working.case.id, working.version),
        case_changes(working)[change],
    )
    assert isinstance(proposed, approval_service.ApprovalView)
    (status, version), requests, _ = committed(engine, working.case.id)
    assert (status, requests) == (S.WAITING_FOR_APPROVAL, ["pending"])
    if change == "reply":  # D18: a reply waits and is then saved
        assert not isinstance(changed, Exception)
        assert version == working.version + 2
    else:
        assert isinstance(changed, StaleCaseError)
        assert version == working.version + 1


def test_an_escalated_case_is_never_finished_under_a_new_request(engine, working):  # D23
    """Resolving an escalated case while a manager proposes on it."""
    escalated = case_changes(working)["escalate"]
    in_own_session(engine, escalated[0], escalated[1], *escalated[2], **escalated[3])()
    working.version += 1
    user, operation, args, kwargs = case_changes(working)["resolve"]
    _, resolved = run_in_order(
        engine,
        proposal(working.manager, working.case.id, working.version),
        (working.manager, operation, args, kwargs),
    )
    assert isinstance(resolved, StaleCaseError)
    assert committed(engine, working.case.id)[0][0] is S.WAITING_FOR_APPROVAL


@pytest.mark.parametrize("second", ["the proposer", "a manager"])
def test_of_two_simultaneous_cancellations_exactly_one_succeeds(engine, pending, second):
    user = pending.agents[0] if second == "the proposer" else pending.manager
    first, refused = run_in_order(
        engine,
        do(pending.manager, cancel_request, pending.request.id),
        do(user, cancel_request, pending.request.id),
    )
    assert isinstance(first, approval_service.ApprovalView)
    assert isinstance(refused, AlreadyDecidedError)
    row, requests, moves = committed(engine, pending.case.id)
    assert row == (S.IN_PROGRESS, pending.version + 1)  # released once
    assert requests == ["cancelled"]
    assert moves[-2:] == [S.WAITING_FOR_APPROVAL, S.IN_PROGRESS]
    assert audited(engine, "approval.cancelled") == 1


def test_escalate_then_cancel(engine, pending):
    """The cancellation finds the case escalated and leaves it so."""
    escalated, cancelled = run_in_order(
        engine,
        case_changes(pending)["escalate"],
        do(pending.agents[0], cancel_request, pending.request.id),
    )
    assert isinstance(escalated, Case)
    assert isinstance(cancelled, approval_service.ApprovalView)
    row, requests, _ = committed(engine, pending.case.id)
    assert row == (S.ESCALATED, pending.version + 1)
    assert requests == ["cancelled"]


def test_cancel_then_escalate(engine, pending):
    _, refused = run_in_order(
        engine,
        do(pending.agents[0], cancel_request, pending.request.id),
        case_changes(pending)["escalate"],
    )
    assert isinstance(refused, StaleCaseError)
    assert committed(engine, pending.case.id)[0] == (S.IN_PROGRESS, pending.version + 1)


def test_a_proposer_unassigned_while_their_cancellation_waits(engine, pending):
    _, refused = run_in_order(
        engine,
        case_changes(pending)["unassign"],
        do(pending.agents[0], cancel_request, pending.request.id),
    )
    assert isinstance(refused, ApprovalNotFoundError)
    assert committed(engine, pending.case.id)[1] == ["pending"]


def test_a_manager_who_loses_the_role_while_their_cancellation_waits(engine, pending):
    def demote(session, _caller):
        session.get_one(User, pending.manager.id).roles = [get_role(session, RoleName.AUDITOR)]
        session.execute(update(Case).where(Case.id == pending.case.id).values(version=99))
        session.commit()

    _, refused = run_in_order(
        engine,
        do(pending.agents[1], demote),
        do(pending.manager, cancel_request, pending.request.id),
    )
    assert outcome_of(refused) == "forbidden"
    assert committed(engine, pending.case.id)[1] == ["pending"]


def outcome_of(error):
    return getattr(error, "code", None)


@pytest.mark.parametrize("operation", ["propose", "cancel"])
def test_a_lock_timeout_saves_nothing(engine, pending, monkeypatch, operation):
    monkeypatch.setattr(case_assignment, "LOCK_TIMEOUT_MS", 100)
    before = committed(engine, pending.case.id), committed(engine, pending.second.id)
    if operation == "cancel":
        case_id = pending.case.id
        user, action, args, kwargs = do(pending.manager, cancel_request, pending.request.id)
    else:
        in_own_session(engine, pending.manager, cancel_request, pending.request.id)()
        before = committed(engine, pending.case.id), committed(engine, pending.second.id)
        case_id = pending.second.id
        user, action, args, kwargs = proposal(pending.manager, case_id, 1)
    run = in_own_session(engine, user, action, *args, **kwargs)
    with engine.connect() as blocker:
        blocker.execute(select(Case.id).where(Case.id == case_id).with_for_update())
        with pytest.raises(ConcurrentUpdateError):
            run()
        blocker.rollback()
    assert (committed(engine, pending.case.id), committed(engine, pending.second.id)) == before
    assert isinstance(run(), approval_service.ApprovalView)  # and can be retried


@pytest.mark.parametrize("change", ["deactivated", "demoted"])
def test_a_proposer_who_loses_access_while_waiting(engine, working, change):
    """The case itself did not change, so its version cannot reveal it."""
    agent = working.agents[0]

    def lose_access(session, _caller):
        session.scalar(select(Case.id).where(Case.id == working.case.id).with_for_update())
        user = session.get_one(User, agent.id)
        if change == "deactivated":
            user.is_active = False
        else:
            user.roles = [get_role(session, RoleName.AUDITOR)]
        session.commit()

    before = committed(engine, working.case.id)
    _, refused = run_in_order(
        engine,
        do(working.manager, lose_access),
        proposal(agent, working.case.id, working.version),
    )
    expected = CaseNotFoundError if change == "deactivated" else CasePermissionError
    assert isinstance(refused, expected)
    assert committed(engine, working.case.id) == before
