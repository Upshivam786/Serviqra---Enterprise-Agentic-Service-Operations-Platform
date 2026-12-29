"""The names of the people on a case (M2), and who may know the customer's (D37)."""

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.models import AuditEvent, CaseNote, CaseStatus, CaseVisibility, RoleName
from app.services.case_assignment import assign_case, claim_case
from app.services.case_notes import add_internal_note, add_reply
from app.services.case_people import people_of_case
from app.services.cases import get_case
from tests.integration.test_case_api import CASES, STAFF, VISIBLE
from tests.integration.test_case_assignment import set_status

LOGIN_NAMES = ("agent", "teammate", "manager", "customer_a", "customer_b")


@pytest.fixture
def named(session, world):
    """The same people, with names that can be told apart."""
    for name in LOGIN_NAMES:
        world.users[name].full_name = f"Name of {name}"
    session.commit()
    return world


@pytest.fixture
def read(client, named, auth):
    def read(name, case, path=""):
        return client.get(f"{CASES}/{case.id}{path}", headers=auth(named.users[name]))

    return read


def person(world, name, kind="staff", shown=True):
    return {
        "id": str(world.users[name].id),
        "kind": kind,
        "name": f"Name of {name}" if shown else None,
    }


def customer_viewed(session):
    query = select(AuditEvent).where(AuditEvent.action == "customer.viewed")
    return [(e.actor_user_id, e.details) for e in session.scalars(query)]


def by_id(people):
    return {p["id"]: p for p in people}


@pytest.mark.parametrize("path", ["", "/notes"])
@pytest.mark.parametrize("name", VISIBLE)
def test_every_role_on_every_case(session, named, read, name, path):
    """Names only for staff who may see the case, and the customer's only as D37 says."""
    customers = {"a": "customer_a", "b": "customer_b"}
    for case_name, case in named.cases.items():
        owner = customers[case_name[0]]
        add_reply(session, named.callers[owner], case.id, body="A question")
        response = read(name, case, path)
        if case_name not in VISIBLE[name]:
            assert response.status_code == 404
            assert "people" not in response.json()
            continue
        assert response.status_code == 200
        if name not in STAFF:
            assert "people" not in response.json()
            assert "Name of" not in response.text
            continue
        people = by_id(response.json()["people"])
        found = people[str(named.users[owner].id)]
        assert found["kind"] == "customer"
        is_queue_only = name in ("agent", "teammate") and case.assigned_to_user_id is None
        # The name of the customer record, not of the login.
        assert found["name"] == (
            None if is_queue_only else f"Customer {'ab'.index(case_name[0]) + 1}"
        )
        assert f"Name of {owner}" not in response.text


def test_only_the_people_of_this_case(session, named, read):
    case = named.cases["a_queue"]
    claim_case(session, named.callers["teammate"], case.id)
    assign_case(
        session,
        named.callers["manager"],
        case.id,
        version=case.version,
        team_id=case.team_id,
        assignee_id=named.users["agent"].id,
    )
    add_internal_note(session, named.callers["agent"], case.id, body="Checked")
    expected = [person(named, name) for name in ("teammate", "manager", "agent")]
    expected.append(person(named, "customer_a", "customer") | {"name": "Customer 1"})
    # The teammate is only in the history by now.
    assert by_id(read("agent", case).json()["people"]) == by_id(expected)
    notes = read("agent", case, "/notes").json()
    assert notes["people"] == [person(named, "agent")]


def test_the_agent_of_a_closed_case_may_no_longer_know(session, named, read):
    case = named.cases["a_agent"]
    set_status(session, case, CaseStatus.CLOSED)
    hidden = person(named, "customer_a", "customer", shown=False)
    assert by_id(read("agent", case).json()["people"])[hidden["id"]] == hidden
    assert "Customer 1" not in read("agent", case).text
    assert "Customer 1" in read("manager", case).text


@pytest.mark.parametrize(
    ("name", "case_name", "is_recorded"),
    [
        ("agent", "a_agent", True),
        ("administrator", "a_agent", True),
        ("auditor", "a_agent", True),
        ("manager", "a_agent", False),
        ("agent", "a_queue", False),  # nothing was released
    ],
)
def test_reading_the_customers_name_is_recorded(session, named, read, name, case_name, is_recorded):
    case = named.cases[case_name]
    assert read(name, case).status_code == 200
    record = (named.users[name].id, {"case_id": str(case.id), "found": True})
    assert customer_viewed(session) == [record] * is_recorded
    assert read(name, case, "/notes").json()["people"] == []  # nobody wrote anything
    assert len(customer_viewed(session)) == is_recorded
    assert "Customer 1" not in json.dumps([e.details for e in session.scalars(select(AuditEvent))])


def test_no_name_is_returned_when_its_record_fails(client, session, named, auth):
    session.execute(text("ALTER TABLE audit_events RENAME TO audit_events_unavailable"))
    session.commit()
    quiet = TestClient(client.app, raise_server_exceptions=False)
    url = f"{CASES}/{named.cases['a_agent'].id}"
    response = quiet.get(url, headers=auth(named.users["agent"]))
    assert (response.status_code, response.text) == (500, "Internal Server Error")


def test_a_customer_cannot_be_given_names_by_mistake(session, named):
    caller = named.callers["customer_a"]
    detail = get_case(session, caller, named.cases["a_agent"].id)
    with pytest.raises(RuntimeError):
        people_of_case(session, caller, detail)


def test_another_customer_in_the_history_is_never_shown_as_staff(session, named, read, make_user):
    """It cannot happen today. If it ever does, no name may slip out."""
    case, stranger = named.cases["a_queue"], make_user(RoleName.CUSTOMER, email="x@example.com")
    stranger.full_name = "Name of a stranger"
    internal = CaseVisibility.INTERNAL
    session.add(
        CaseNote(case_id=case.id, author_user_id=stranger.id, visibility=internal, body="Moved")
    )
    session.commit()
    response = read("agent", case, "/notes")
    assert response.json()["people"] == [{"id": str(stranger.id), "kind": "customer", "name": None}]
