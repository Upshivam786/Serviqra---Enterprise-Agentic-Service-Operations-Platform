"""Support agents reading orders through their assigned cases (D11, FR-046)."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.models import AuditEvent, Case, CaseStatus, Order, OrderStatus, RoleName
from app.services import case_policy
from app.services.case_assignment import assign_case, claim_case
from app.services.case_lifecycle import reopen_case
from app.services.case_policy import CaseFacts
from tests.integration.test_case_assignment import outcome, set_status

ORDERS = "/api/v1/orders"
S = CaseStatus
ORDER_FIELDS = {
    "id",
    "order_number",
    "customer_id",
    "status",
    "category",
    "amount",
    "currency",
    "delivered_at",
    "refunded",
}


@pytest.fixture
def linked(session, shop, world):
    """Every case of `world` about an order of its own; one more order has no case."""

    def order(number, customer):
        order = Order(
            order_number=f"LINK-{number}",
            customer_id=customer.id,
            status=OrderStatus.PROCESSING,
            category="Books",
            amount="5.00",
            currency="INR",
        )
        session.add(order)
        session.flush()
        return order

    orders = {}
    for name, case in world.cases.items():
        owner = shop.a.customer if name.startswith("a_") else shop.b.customer
        orders[name] = order(name, owner)
        case.order_id = orders[name].id
    order("without-a-case", shop.a.customer)
    session.commit()
    return orders


@pytest.fixture
def readable(client, world, auth, linked):
    """The cases whose orders a caller can read, checked the same in lists and single reads."""

    def readable(name):
        headers = auth(world.users[name])
        listed = client.get(ORDERS, headers=headers)
        assert listed.status_code == 200
        ids = [item["id"] for item in listed.json()]
        assert listed.headers["X-Total-Count"] == str(len(ids))
        missing = client.get(f"{ORDERS}/{uuid4()}", headers=headers)
        assert (missing.status_code, missing.json()) == (404, {"detail": "Order not found"})
        for order in linked.values():
            single = client.get(f"{ORDERS}/{order.id}", headers=headers)
            if str(order.id) in ids:
                assert single.status_code == 200
                assert set(single.json()) == ORDER_FIELDS
            else:
                assert (single.status_code, single.content) == (404, missing.content)
        return {name for name, order in linked.items() if str(order.id) in ids}

    return readable


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("agent", {"a_agent", "b_agent_in_other_team"}),  # not their team's queue
        ("teammate", {"b_teammate"}),
        ("teamless_agent", set()),
        ("customer_a", {"a_triage", "a_queue", "a_agent"}),
        ("unlinked_customer", set()),
        ("manager", None),
        ("administrator", None),
        ("auditor", None),
        ("agent_manager", None),
    ],
)
def test_which_orders_each_caller_reads(world, readable, name, expected):
    assert readable(name) == (set(world.cases) if expected is None else expected)


def test_no_role_and_mixed_roles_are_refused(client, world, make_user, auth, linked):
    both = auth(make_user(RoleName.CUSTOMER, RoleName.SUPPORT_AGENT, email="both@example.com"))
    for path in (ORDERS, f"{ORDERS}/{linked['a_agent'].id}"):
        assert client.get(path).status_code == 401
        response = client.get(path, headers=auth(world.users["roleless"]))
        assert (response.status_code, response.json()) == (
            403,
            {"detail": "Insufficient permissions"},
        )
        assert outcome(client.get(path, headers=both)) == (403, "role_conflict")  # R3, Q4


@pytest.mark.parametrize("status", list(S))
def test_the_query_agrees_with_the_policy(session, world, readable, status):
    case = world.cases["a_agent"]
    set_status(session, case, status)
    allowed = case_policy.grants_order_access(world.callers["agent"], CaseFacts.of(case))
    assert allowed is (status is not S.CLOSED)
    assert ("a_agent" in readable("agent")) is allowed


def test_access_follows_the_assignment(session, world, readable):
    case, manager = world.cases["a_agent"], world.callers["manager"]

    def assign(name):
        assign_case(
            session,
            manager,
            case.id,
            version=case.version,
            team_id=case.team_id,
            assignee_id=name and world.users[name].id,
        )

    assign("teammate")
    assert "a_agent" not in readable("agent") and "a_agent" in readable("teammate")
    assign(None)
    assert "a_agent" not in readable("agent") | readable("teammate")
    claim_case(session, world.callers["agent"], case.id)
    assert "a_agent" in readable("agent")


@pytest.mark.parametrize("still_assigned", [True, False])
def test_access_after_reopening(session, world, readable, still_assigned):
    case, agent = world.cases["a_agent"], world.users["agent"]
    set_status(session, case, S.CLOSED)
    assert "a_agent" not in readable("agent")
    if not still_assigned:
        session.execute(
            text("DELETE FROM support_team_members WHERE user_id = :id"), {"id": agent.id}
        )
        session.commit()
    reopen_case(
        session, world.callers["manager"], case.id, version=case.version, reason="Not solved"
    )
    assert ("a_agent" in readable("agent")) is still_assigned  # D16


def test_a_second_case_about_the_same_order(client, session, world, auth, linked, readable):
    """One order on two cases is listed once, and stays readable while either allows it."""
    first, second = world.cases["a_agent"], world.cases["a_queue"]
    second.order_id = first.order_id
    second.assigned_to_user_id = world.users["agent"].id
    session.commit()
    headers = auth(world.users["agent"])
    listed = client.get(ORDERS, headers=headers)
    assert [item["id"] for item in listed.json()].count(str(first.order_id)) == 1
    assert listed.headers["X-Total-Count"] == "2"
    set_status(session, first, S.CLOSED)
    assert client.get(f"{ORDERS}/{first.order_id}", headers=headers).status_code == 200
    set_status(session, second, S.CLOSED)
    assert client.get(f"{ORDERS}/{first.order_id}", headers=headers).status_code == 404


def test_a_case_without_an_order_opens_nothing(session, world, readable):
    session.get_one(Case, world.cases["a_agent"].id).order_id = None
    session.commit()
    assert readable("agent") == {"b_agent_in_other_team"}


def test_pages_and_totals_are_filtered(client, world, auth, linked):
    headers = auth(world.users["agent"])
    pages = [
        client.get(ORDERS, params={"limit": 1, "offset": offset}, headers=headers)
        for offset in range(3)
    ]
    assert [len(page.json()) for page in pages] == [1, 1, 0]
    assert pages[0].json() != pages[1].json()
    assert {page.headers["X-Total-Count"] for page in pages} == {"2"}
    assert client.get(ORDERS, params={"limit": 101}, headers=headers).status_code == 422


# --- Audit ----------------------------------------------------------------------


def test_agent_reads_are_audited_with_their_cases(client, session, world, auth, linked):  # D11
    headers, agent = auth(world.users["agent"]), world.users["agent"]
    own, hidden = linked["a_agent"], linked["b_teammate"]
    client.get(ORDERS, params={"limit": 1}, headers=headers)
    client.get(f"{ORDERS}/{own.id}", headers=headers)
    client.get(f"{ORDERS}/{hidden.id}", headers=headers)
    session.rollback()
    events = session.scalars(select(AuditEvent)).all()
    case_ids = [str(world.cases["a_agent"].id)]
    assert len(events) == 3 and {event.actor_user_id for event in events} == {agent.id}
    records = {(event.action, event.entity_id): event.details for event in events}
    assert records == {
        ("order.listed", None): {
            "limit": 1,
            "offset": 0,
            "order_ids": [str(own.id)],
            "case_ids": case_ids,
        },
        ("order.viewed", own.id): {"found": True, "case_ids": case_ids},
        ("order.viewed", hidden.id): {"found": False, "case_ids": []},
    }


def test_agents_get_no_order_when_the_audit_write_fails(client, session, world, auth, linked):
    headers, order_id = auth(world.users["agent"]), linked["a_agent"].id
    session.execute(text("ALTER TABLE audit_events RENAME TO audit_events_unavailable"))
    session.commit()
    quiet = TestClient(client.app, raise_server_exceptions=False)
    for path in (ORDERS, f"{ORDERS}/{order_id}"):
        response = quiet.get(path, headers=headers)
        assert (response.status_code, response.text) == (500, "Internal Server Error")
