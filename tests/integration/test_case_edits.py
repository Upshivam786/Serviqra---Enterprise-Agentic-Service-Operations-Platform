"""Changing the category and priority of a case (FR-003, FR-004)."""

from uuid import uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.models import AuditEvent, Case, CaseCategory, CaseEvent, CasePriority, CaseStatus
from app.services import case_edits
from app.services.case_edits import edit_case
from app.services.errors import StaleCaseError
from tests.integration.test_case_api import CUSTOMER_CASE_FIELDS, STAFF_CASE_FIELDS
from tests.integration.test_case_assignment import outcome, run_together, set_status
from tests.integration.test_case_lifecycle import (
    RELATIONS,
    hold_until_all_have_read,
    in_own_session,
)

CASES = "/api/v1/cases"
S = CaseStatus


@pytest.fixture
def edit(client, world, auth):
    def edit(name, case, *, version=None, **values):
        body = {"version": version or case.version, **values}
        return client.patch(f"{CASES}/{case.id}", json=body, headers=auth(world.users[name]))

    return edit


def saved(session, case):
    session.rollback()
    row = session.execute(
        select(Case.category, Case.priority, Case.version, Case.updated_at).where(
            Case.id == case.id
        )
    ).one()
    counts = [
        session.scalar(select(func.count()).select_from(model)) for model in (CaseEvent, AuditEvent)
    ]
    return tuple(row), counts


@pytest.mark.parametrize("status", list(S))
@pytest.mark.parametrize(("name", "case_name", "relation"), RELATIONS)
def test_who_may_edit_in_which_status(session, world, edit, name, case_name, relation, status):
    case = world.cases[case_name]
    set_status(session, case, status)
    before = saved(session, case)
    response = edit(name, case, category="billing_payments", priority="high")
    if relation is None:
        expected = 404, "case_not_found"
    elif relation not in ("assignee", "manager"):
        expected = 403, "forbidden"
    elif status is S.CLOSED:
        expected = 409, "case_closed"
    else:
        expected = 200, None
    assert outcome(response) == expected
    if expected[0] != 200:
        assert saved(session, case) == before
        return
    body = response.json()
    assert set(body) == STAFF_CASE_FIELDS
    assert (body["category"], body["priority"]) == ("billing_payments", "high")
    assert (body["status"], body["version"]) == (status.value, before[0][2] + 1)


def test_old_and_new_values_are_recorded_for_staff_only(client, session, world, edit, auth):
    case = world.cases["a_agent"]
    assert edit("agent", case, priority="critical").status_code == 200
    assert edit("manager", case, category="technical_support", priority="low").status_code == 200
    assert edit("manager", case, category="technical_support").json()["version"] == 3  # no change

    category = {"from": "orders_delivery", "to": "technical_support"}
    url = f"{CASES}/{case.id}"
    events = client.get(url, headers=auth(world.users["manager"])).json()["events"]
    assert [(e["event_type"], e["details"], e["visibility"]) for e in events] == [
        ("priority_changed", {"from": "medium", "to": "critical"}, "internal"),
        ("category_changed", category, "internal"),
        ("priority_changed", {"from": "critical", "to": "low"}, "internal"),
    ]
    audits = session.scalars(select(AuditEvent).order_by(AuditEvent.occurred_at)).all()
    assert [(a.action, a.actor_user_id, a.details) for a in audits] == [
        (
            "case.updated",
            world.users["agent"].id,
            {"priority": {"from": "medium", "to": "critical"}},
        ),
        (
            "case.updated",
            world.users["manager"].id,
            {"category": category, "priority": {"from": "critical", "to": "low"}},
        ),
    ]

    headers = auth(world.users["customer_a"])
    detail, listed = client.get(url, headers=headers), client.get(CASES, headers=headers)
    assert set(detail.json()["case"]) == CUSTOMER_CASE_FIELDS
    assert detail.json()["case"]["category"] == "technical_support"
    assert detail.json()["events"] == []
    refused = edit("customer_a", case, priority="high")
    assert outcome(refused) == (403, "forbidden")
    for response in (detail, listed, refused):
        assert "priority" not in response.text and "critical" not in response.text


def test_hidden_and_missing_cases_answer_identically(client, world, edit, auth):
    hidden = edit("teammate", world.cases["a_agent"], priority="high")
    missing = client.patch(
        f"{CASES}/{uuid4()}",
        json={"version": 1, "priority": "high"},
        headers=auth(world.users["teammate"]),
    )
    assert hidden.status_code == missing.status_code == 404
    assert hidden.content == missing.content


@pytest.mark.parametrize("status", [S.OPEN, S.CLOSED])
def test_an_outdated_version_is_refused(session, world, edit, status):
    case = world.cases["a_agent"]
    set_status(session, case, status)
    before = saved(session, case)
    assert outcome(edit("agent", case, version=99, priority="high")) == (409, "stale_version")
    assert saved(session, case) == before


@pytest.mark.parametrize(
    "body",
    [
        {"priority": "high"},
        {"version": 1},
        {"version": 0, "priority": "high"},
        {"version": 1, "priority": None},
        {"version": 1, "category": None, "priority": "high"},
        {"version": 1, "priority": "urgent"},
        {"version": 1, "category": "nonsense"},
        {"version": 1, "priority": "high", "status": "closed"},
        {"version": 1, "priority": "high", "subject": "New"},
    ],
    ids=str,
)
def test_request_validation(client, world, auth, body):
    url = f"{CASES}/{world.cases['a_agent'].id}"
    response = client.patch(url, json=body, headers=auth(world.users["manager"]))
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], list)
    assert client.patch(url, json=body).status_code == 401


@pytest.mark.parametrize("table", ["case_events", "audit_events"])
def test_nothing_is_saved_when_a_write_fails(session, world, table):
    case = world.cases["a_agent"]
    before = saved(session, case)
    # A real database failure. The test transaction rolls the rename back.
    session.execute(text(f"ALTER TABLE {table} RENAME TO {table}_unavailable"))
    session.commit()
    with pytest.raises(DBAPIError):
        edit_case(
            session,
            world.callers["agent"],
            case.id,
            version=1,
            category=CaseCategory.BILLING_PAYMENTS,
            priority=CasePriority.HIGH,
        )
    session.execute(text(f"ALTER TABLE {table}_unavailable RENAME TO {table}"))
    session.commit()  # would also persist anything the service had left pending
    assert saved(session, case) == before


def test_of_two_simultaneous_edits_exactly_one_succeeds(engine, live, monkeypatch):
    hold_until_all_have_read(monkeypatch, case_edits)
    results = run_together(
        *(
            in_own_session(engine, live.manager, edit_case, live.case.id, version=1, priority=value)
            for value in (CasePriority.HIGH, CasePriority.LOW)
        )
    )
    (winner,) = [result for result in results if isinstance(result, Case)]
    (loser,) = [result for result in results if result is not winner]
    assert isinstance(loser, StaleCaseError)
    with Session(engine) as session:
        case = session.get_one(Case, live.case.id)
        assert (case.priority, case.version) == (winner.priority, 2)
        assert session.scalar(select(func.count()).select_from(CaseEvent)) == 1
