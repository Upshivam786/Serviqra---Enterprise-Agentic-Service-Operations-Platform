"""Changing status, escalating, closing and reopening cases (FR-005, FR-008)."""

import json
import threading
from contextlib import contextmanager
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.models import (
    AuditEvent,
    Case,
    CaseEvent,
    CaseEventContent,
    CaseStatus,
    RoleName,
    SupportTeam,
    SupportTeamMember,
    User,
)
from app.repositories import support_teams as team_repository
from app.repositories.users import get_role
from app.services import case_lifecycle
from app.services.caller import build_caller_context
from app.services.case_assignment import claim_case
from app.services.case_lifecycle import change_status, confirm_closure, escalate_case, reopen_case
from app.services.errors import InvalidContentError, StaleCaseError
from app.services.support_teams import TeamAdministrationError, remove_member
from tests.integration.test_case_api import (
    CUSTOMER_CASE_FIELDS,
    CUSTOMER_EVENT_FIELDS,
    STAFF_CASE_FIELDS,
    STAFF_EVENT_FIELDS,
)
from tests.integration.test_case_assignment import outcome, run_together, set_status

CASES = "/api/v1/cases"
S = CaseStatus
REASON, SUMMARY = "Internal: supplier is unreliable", "A replacement was shipped."


@pytest.fixture
def act(client, world, auth):
    """Use a lifecycle route as a named caller of `world`."""

    def act(name, case, route, *, version=None, **body):
        body["version"] = version or case.version
        if route in ("escalate", "reopen"):
            body.setdefault("reason", REASON)
        if body.get("status") == "resolved":
            body.setdefault("resolution_summary", SUMMARY)
        body = {key: value for key, value in body.items() if value is not ...}
        # Encoded here because the test client cannot send escaped surrogates itself.
        headers = auth(world.users[name]) | {"Content-Type": "application/json"}
        return client.post(f"{CASES}/{case.id}/{route}", content=json.dumps(body), headers=headers)

    return act


@pytest.fixture
def view(client, world, auth):
    def view(name, case):
        return client.get(f"{CASES}/{case.id}", headers=auth(world.users[name]))

    return view


def saved(session, case):
    """The durable case row and the number of durable records about it."""
    session.rollback()
    row = session.execute(
        select(
            Case.status,
            Case.version,
            Case.team_id,
            Case.assigned_to_user_id,
            Case.resolution_content_id,
        ).where(Case.id == case.id)
    ).one()
    counts = [
        session.scalar(select(func.count()).select_from(model))
        for model in (CaseEvent, CaseEventContent, AuditEvent)
    ]
    return tuple(row), counts


def last_audit(session, action):
    return session.scalars(select(AuditEvent).where(AuditEvent.action == action)).one()


# --- Every status, request and role ---------------------------------------------

# Written out from the approved table, not derived from case_policy.
AGENT, MANAGER, ADMIN, OWNER = "assignee", "manager", "administrator", "owner"
ALLOWED = {
    ("open", "status", "in_progress"): {AGENT, MANAGER},
    ("in_progress", "status", "waiting_for_customer"): {AGENT, MANAGER},
    ("in_progress", "status", "resolved"): {AGENT, MANAGER},
    ("waiting_for_customer", "status", "in_progress"): {AGENT, MANAGER},
    ("waiting_for_customer", "status", "resolved"): {AGENT, MANAGER},
    ("escalated", "status", "in_progress"): {MANAGER},
    ("escalated", "status", "resolved"): {MANAGER},
    ("resolved", "status", "in_progress"): {AGENT, MANAGER},
    ("resolved", "status", "closed"): {MANAGER},
    ("open", "escalate", None): {AGENT, MANAGER},
    ("in_progress", "escalate", None): {AGENT, MANAGER},
    ("waiting_for_approval", "escalate", None): {AGENT, MANAGER},
    ("waiting_for_customer", "escalate", None): {AGENT, MANAGER},
    ("resolved", "confirm-closure", None): {OWNER},
    ("closed", "reopen", None): {MANAGER, ADMIN},
}
ROUTE_ROLES = {
    "status": {AGENT, MANAGER},
    "escalate": {AGENT, MANAGER},
    "confirm-closure": {OWNER},
    "reopen": {MANAGER, ADMIN},
}
REQUESTS = [("status", status.value) for status in S] + [
    ("escalate", None),
    ("confirm-closure", None),
    ("reopen", None),
]
RESULT = {"escalate": "escalated", "confirm-closure": "closed", "reopen": "in_progress"}
EVENT = {"confirm-closure": "closure_confirmed", "reopen": "reopened"}
# Caller, case, and what the caller is to that case (None: it is hidden).
RELATIONS = [
    ("customer_a", "a_agent", OWNER),
    ("agent", "a_agent", AGENT),
    ("agent", "a_queue", "queue agent"),
    ("manager", "a_agent", MANAGER),
    ("agent_manager", "a_agent", MANAGER),
    ("administrator", "a_agent", ADMIN),
    ("auditor", "a_agent", "auditor"),
    ("customer_b", "a_agent", None),
    ("unlinked_customer", "a_agent", None),
    ("teammate", "a_agent", None),
    ("teamless_agent", "a_agent", None),
    ("roleless", "a_agent", None),
]


def expected_outcome(relation, from_status, route, to_status):
    if relation is None:
        return 404, "case_not_found"
    if relation not in ROUTE_ROLES[route]:
        return 403, "forbidden"
    if from_status == "closed" and route != "reopen":
        return 409, "case_closed"
    allowed = ALLOWED.get((from_status, route, to_status))
    if allowed is None:
        return 409, "invalid_transition"
    return (200, None) if relation in allowed else (403, "forbidden")


@pytest.mark.parametrize("from_status", list(S))
@pytest.mark.parametrize(("name", "case_name", "relation"), RELATIONS)
def test_every_change_for_every_role(session, world, act, name, case_name, relation, from_status):
    case = world.cases[case_name]
    for route, to_status in REQUESTS:
        set_status(session, case, from_status)
        before = saved(session, case)
        response = act(name, case, route, **({"status": to_status} if to_status else {}))
        expected = expected_outcome(relation, from_status.value, route, to_status)
        assert outcome(response) == expected, (route, to_status)
        if expected[0] != 200:
            assert saved(session, case) == before, (route, to_status)
            continue

        body, to_status = response.json(), to_status or RESULT[route]
        assert set(body) == (CUSTOMER_CASE_FIELDS if relation == OWNER else STAFF_CASE_FIELDS)
        assert (body["status"], body["version"]) == (to_status, before[0][1] + 1)
        assert (body["resolved_at"] is not None) == (to_status in ("resolved", "closed"))
        assert (body["closed_at"] is not None) == (to_status == "closed")

        (status, _, team_id, assignee_id, _), counts = saved(session, case)
        assert status == to_status
        assert (team_id, assignee_id) == before[0][2:4]  # the assignment stays
        has_text = to_status in ("resolved", "escalated") or route == "reopen"
        assert counts == [before[1][0] + 1, before[1][1] + has_text, before[1][2] + 1]
        event = session.scalars(select(CaseEvent).order_by(CaseEvent.seq.desc())).first()
        assert event.event_type == EVENT.get(route, "status_changed")
        assert (event.from_status, event.to_status) == (from_status, to_status)
        assert event.actor_user_id == world.users[name].id
        assert event.details == {}


def test_every_approved_change_was_covered():
    reachable = {
        (from_status.value, route, to_status)
        for from_status in S
        for route, to_status in REQUESTS
        if any(
            expected_outcome(relation, from_status.value, route, to_status)[0] == 200
            for *_, relation in RELATIONS
        )
    }
    assert reachable == set(ALLOWED)


@pytest.mark.parametrize("from_status", list(S))
@pytest.mark.parametrize(("name", "case_name", "relation"), RELATIONS)
def test_the_page_is_told_exactly_the_changes_that_are_accepted(
    session, world, act, view, name, case_name, relation, from_status
):
    case = world.cases[case_name]
    set_status(session, case, from_status)
    page = view(name, case).json()
    if relation in (OWNER, None):  # a customer is not told what staff could do
        assert "status_changes" not in page
        return
    accepted = []
    for to_status in S:
        set_status(session, case, from_status)
        if act(name, case, "status", status=to_status.value).status_code == 200:
            accepted.append(to_status.value)
    assert page["status_changes"] == accepted
    if relation not in ROUTE_ROLES["status"]:
        assert accepted == []


def test_starting_work_needs_an_assignee(world, act, view):  # Q3
    case = world.cases["a_queue"]
    response = act("manager", case, "status", status="in_progress")
    assert outcome(response) == (409, "assignee_required")
    assert view("manager", case).json()["status_changes"] == []


def test_hidden_and_missing_cases_answer_identically(client, world, act, auth):
    for route in ROUTE_ROLES:
        extra = {"status": "in_progress"} if route == "status" else {}
        hidden = act("teammate", world.cases["a_agent"], route, **extra)
        body = {"version": 1, **extra}
        if route in ("escalate", "reopen"):
            body["reason"] = REASON
        missing = client.post(
            f"{CASES}/{uuid4()}/{route}", json=body, headers=auth(world.users["teammate"])
        )
        assert hidden.status_code == missing.status_code == 404
        assert hidden.content == missing.content


def test_every_route_needs_a_token_and_a_single_kind_of_role(client, world, make_user, auth):
    both = auth(make_user(RoleName.CUSTOMER, RoleName.MANAGER, email="both@example.com"))
    for route in ROUTE_ROLES:
        url, body = f"{CASES}/{world.cases['a_agent'].id}/{route}", {"version": 1}
        if route == "status":
            body["status"] = "in_progress"
        if route in ("escalate", "reopen"):
            body["reason"] = REASON
        assert client.post(url, json=body).status_code == 401
        assert outcome(client.post(url, json=body, headers=both)) == (403, "role_conflict")  # R3


# --- Reasons, summaries and versions --------------------------------------------

NEEDS_TEXT = [
    ("escalate", S.OPEN, "reason", 1000),
    ("reopen", S.CLOSED, "reason", 1000),
    ("status", S.IN_PROGRESS, "resolution_summary", 5000),
]


@pytest.mark.parametrize(("route", "from_status", "field", "limit"), NEEDS_TEXT)
def test_reasons_and_summaries_are_checked(session, world, act, route, from_status, field, limit):
    case = world.cases["a_agent"]
    set_status(session, case, from_status)
    before = saved(session, case)
    extra = {"status": "resolved"} if route == "status" else {}
    codes = {
        "": "missing_content",
        " \n\t": "missing_content",
        "nul\x00": "invalid_content",
        "lone surrogate \ud800": None,  # request validation, as are the rest
        "x" * (limit + 1): None,
        ...: "missing_content" if route == "status" else None,
        None: "missing_content" if route == "status" else None,
    }
    for value, code in codes.items():
        response = act("manager", case, route, **{**extra, field: value})
        assert outcome(response) == (422, code), repr(value)[:30]
    assert saved(session, case) == before
    assert act("manager", case, route, **{**extra, field: "x" * limit}).status_code == 200


@pytest.mark.parametrize(
    ("operation", "from_status"), [(escalate_case, S.OPEN), (reopen_case, S.CLOSED)]
)
@pytest.mark.parametrize("reason", ["x" * 1001, "nul\x00", "lone surrogate \ud800"], ids=ascii)
def test_the_service_checks_reasons_itself(session, world, operation, from_status, reason):
    case = world.cases["a_agent"]
    set_status(session, case, from_status)
    with pytest.raises(InvalidContentError):
        operation(
            session,
            world.callers["manager"],
            case.id,
            version=case.version,
            reason=reason,
        )


def test_a_summary_is_refused_where_none_belongs(session, world, act):
    case = world.cases["a_agent"]
    before = saved(session, case)
    response = act("agent", case, "status", status="in_progress", resolution_summary=SUMMARY)
    assert outcome(response) == (422, "unexpected_content")
    assert saved(session, case) == before


@pytest.mark.parametrize(
    ("name", "route", "from_status", "extra"),
    [
        ("agent", "status", S.OPEN, {"status": "in_progress"}),
        ("agent", "status", S.IN_PROGRESS, {"status": "resolved", "resolution_summary": ""}),
        ("agent", "status", S.WAITING_FOR_CUSTOMER, {"status": "waiting_for_customer"}),
        ("agent", "escalate", S.OPEN, {}),
        ("customer_a", "confirm-closure", S.RESOLVED, {}),
        ("manager", "reopen", S.CLOSED, {}),
    ],
)
def test_an_outdated_version_is_refused(session, world, act, name, route, from_status, extra):
    case = world.cases["a_agent"]
    set_status(session, case, from_status)
    before = saved(session, case)
    for version in (case.version - 1 or 99, case.version + 1):
        response = act(name, case, route, version=version, **extra)
        assert outcome(response) == (409, "stale_version")
    assert saved(session, case) == before


@pytest.mark.parametrize("route", ROUTE_ROLES)
@pytest.mark.parametrize(
    "change", [{"version": ...}, {"version": 0}, {"version": "x"}, {"priority": "high"}], ids=str
)
def test_request_validation(client, world, auth, route, change):
    body = {"version": 1} | change
    if route == "status":
        body["status"] = "in_progress"
    if route in ("escalate", "reopen"):
        body["reason"] = REASON
    body = {key: value for key, value in body.items() if value is not ...}
    url = f"{CASES}/{world.cases['a_agent'].id}/{route}"
    response = client.post(url, json=body, headers=auth(world.users["manager"]))
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], list)


# --- Closure by the customer (D17) ----------------------------------------------


def test_the_customer_confirms_closure_with_the_version_they_were_shown(session, world, act, view):
    case = world.cases["a_agent"]
    set_status(session, case, S.RESOLVED)
    shown = view("customer_a", case).json()["case"]["version"]
    set_status(session, case, S.IN_PROGRESS)  # reopened, then resolved differently
    set_status(session, case, S.RESOLVED)
    before = saved(session, case)

    response = act("customer_a", case, "confirm-closure", version=shown)
    assert outcome(response) == (409, "stale_version")
    # Another customer learns nothing, not even with the right version.
    assert outcome(act("customer_b", case, "confirm-closure")) == (404, "case_not_found")
    assert saved(session, case) == before

    current = view("customer_a", case).json()["case"]["version"]
    response = act("customer_a", case, "confirm-closure", version=current)
    assert (response.status_code, response.json()["status"]) == (200, "closed")
    record = last_audit(session, "case.closure_confirmed")
    assert record.actor_user_id == world.users["customer_a"].id
    assert record.details == {"from_status": "resolved", "to_status": "closed"}


# --- A whole life, and who reads what -------------------------------------------


def test_history_reasons_and_summaries_over_a_whole_life(session, world, act, view):
    case = world.cases["a_agent"]
    steps = [
        ("agent", "status", {"status": "in_progress"}),
        ("agent", "escalate", {"reason": "SECRET escalation"}),
        ("manager", "status", {"status": "resolved", "resolution_summary": "First answer"}),
        ("manager", "status", {"status": "closed"}),
        ("administrator", "reopen", {"reason": "SECRET reopening"}),
        ("agent", "status", {"status": "resolved", "resolution_summary": "Second answer"}),
        ("customer_a", "confirm-closure", {}),
    ]
    for version, (name, route, body) in enumerate(steps, start=1):
        assert act(name, case, route, version=version, **body).status_code == 200
    session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))  # the pointer is real

    history = [
        ("status_changed", "open", "in_progress", None, None),
        ("status_changed", "in_progress", "escalated", "SECRET escalation", None),
        ("status_changed", "escalated", "resolved", None, "First answer"),
        ("status_changed", "resolved", "closed", None, None),
        ("reopened", "closed", "in_progress", "SECRET reopening", None),
        ("status_changed", "in_progress", "resolved", None, "Second answer"),
        ("closure_confirmed", "resolved", "closed", None, None),
    ]
    keys = ("event_type", "from_status", "to_status", "reason", "resolution_summary")
    for name in ("agent", "manager", "administrator", "auditor"):
        detail = view(name, case).json()
        assert all(set(event) == STAFF_EVENT_FIELDS for event in detail["events"])
        assert [tuple(event[key] for key in keys) for event in detail["events"]] == history

    response = view("customer_a", case)
    detail = response.json()
    assert set(detail["case"]) == CUSTOMER_CASE_FIELDS
    assert all(set(event) == CUSTOMER_EVENT_FIELDS for event in detail["events"])
    assert [
        (e["event_type"], e["from_status"], e["to_status"], e["resolution_summary"])
        for e in detail["events"]
    ] == [(*entry[:3], entry[4]) for entry in history]
    for secret in ("SECRET", str(case.team_id), str(world.users["agent"].id), "medium"):
        assert secret not in response.text

    # Free text stays out of the audit log.
    audits = session.scalars(select(AuditEvent)).all()
    recorded = json.dumps([audit.details for audit in audits])
    assert "SECRET" not in recorded and "answer" not in recorded
    assert last_audit(session, "case.reopened").details["privileged"] is True
    assert last_audit(session, "case.escalated").details == {
        "from_status": "in_progress",
        "to_status": "escalated",
    }


# --- Reopening (D16) ------------------------------------------------------------


def leave_team(session, case, agent):
    session.execute(delete(SupportTeamMember).where(SupportTeamMember.user_id == agent.id))


def deactivate(session, case, agent):
    agent.is_active = False


def lose_role(session, case, agent):
    agent.roles = [get_role(session, RoleName.MANAGER)]


def become_customer(session, case, agent):  # R3
    agent.roles = [*agent.roles, get_role(session, RoleName.CUSTOMER)]


def deactivate_team(session, case, agent):
    session.get_one(SupportTeam, case.team_id).is_active = False


def nothing(session, case, agent):
    pass


@pytest.mark.parametrize(
    ("case_name", "change", "keeps_team", "keeps_assignee"),
    [
        ("a_agent", nothing, True, True),
        ("a_agent", leave_team, True, False),
        ("a_agent", deactivate, True, False),
        ("a_agent", lose_role, True, False),
        ("a_agent", become_customer, True, False),
        ("a_agent", deactivate_team, False, False),
        ("a_queue", nothing, True, None),
        ("a_queue", deactivate_team, False, None),
        ("a_triage", nothing, None, None),
    ],
)
def test_the_assignment_after_reopening(
    session, world, act, view, case_name, change, keeps_team, keeps_assignee
):
    case, agent = world.cases[case_name], world.users["agent"]
    team_id, assignee_id = case.team_id, case.assigned_to_user_id
    set_status(session, case, S.CLOSED)
    change(session, case, agent)
    session.commit()

    version = case.version
    response = act("manager", case, "reopen")
    assert response.status_code == 200
    body = response.json()
    new_team = str(team_id) if keeps_team else None
    new_assignee = str(assignee_id) if keeps_assignee else None
    assert (body["status"], body["version"]) == ("in_progress", version + 1)
    assert (body["team_id"], body["assigned_to_user_id"]) == (new_team, new_assignee)
    assert saved(session, case)[0][2:] == (
        team_id if keeps_team else None,
        assignee_id if keeps_assignee else None,
        None,
    )

    expected = [("reopened", {})]
    if keeps_team is False:
        expected.append(("team_assigned", {"from": str(team_id), "to": None}))
    if keeps_assignee is False:
        expected.append(("unassigned", {"from": str(assignee_id), "to": None}))
    events = view("manager", case).json()["events"]
    assert [(event["event_type"], event["details"]) for event in events] == expected
    assert last_audit(session, "case.reopened").details == {
        "from_status": "closed",
        "to_status": "in_progress",
        "from_team_id": team_id and str(team_id),
        "to_team_id": new_team,
        "from_assignee_id": assignee_id and str(assignee_id),
        "to_assignee_id": new_assignee,
        "privileged": True,
    }

    # The customer sees that it was reopened, and nothing about who works on it.
    response = view("customer_a", case)
    assert [event["event_type"] for event in response.json()["events"]] == ["reopened"]
    assert set(response.json()["events"][0]) == CUSTOMER_EVENT_FIELDS
    for secret in (REASON, team_id, assignee_id, world.users["manager"].id):
        assert secret is None or str(secret) not in response.text


def test_a_reopened_unassigned_case_is_seen_and_claimed_from_the_queue(
    client, session, world, act, view, auth
):
    case, teammate = world.cases["a_agent"], world.users["teammate"]
    set_status(session, case, S.CLOSED)
    leave_team(session, case, world.users["agent"])
    session.commit()
    headers = auth(teammate)
    url = f"{CASES}/{case.id}/claim"
    assert outcome(client.post(url, headers=headers)) == (404, "case_not_found")

    assert act("administrator", case, "reopen").status_code == 200
    assert view("agent", case).status_code == 404  # no longer theirs, nor their team's
    assert view("teammate", case).status_code == 200
    assert str(case.id) in client.get(CASES, headers=headers).text
    claimed = client.post(url, headers=headers)
    assert claimed.status_code == 200
    assert claimed.json()["assigned_to_user_id"] == str(teammate.id)
    assert act("teammate", case, "status", status="waiting_for_customer").status_code == 200


def test_a_case_reopened_into_triage_is_assigned_by_a_manager(client, session, world, act, auth):
    case, agent = world.cases["b_agent_in_other_team"], world.users["agent"]
    set_status(session, case, S.CLOSED)
    deactivate_team(session, case, agent)
    session.commit()
    assert act("manager", case, "reopen").json()["team_id"] is None
    assert client.post(f"{CASES}/{case.id}/claim", headers=auth(agent)).status_code == 404

    team_id = world.cases["a_queue"].team_id
    body = {"team_id": str(team_id), "assigned_to_user_id": str(agent.id), "version": case.version}
    response = client.put(
        f"{CASES}/{case.id}/assignment", json=body, headers=auth(world.users["manager"])
    )
    assert (response.status_code, response.json()["status"]) == (200, "in_progress")
    assert act("agent", case, "status", status="resolved").status_code == 200


def test_assigning_and_claiming_after_each_kind_of_change(client, session, world, act, auth):
    case, manager, agent = world.cases["a_queue"], world.users["manager"], world.users["agent"]

    def claim():
        return outcome(client.post(f"{CASES}/{case.id}/claim", headers=auth(agent)))

    def assign(assignee):
        body = {
            "team_id": str(case.team_id),
            "assigned_to_user_id": assignee and str(assignee.id),
            "version": case.version,
        }
        url = f"{CASES}/{case.id}/assignment"
        return outcome(client.put(url, json=body, headers=auth(manager)))

    assert act("manager", case, "escalate").status_code == 200
    assert claim() == (409, "not_claimable")
    assert assign(agent) == (200, None)
    assert act("manager", case, "status", status="resolved").status_code == 200
    assert act("manager", case, "status", status="closed").status_code == 200
    assert assign(None) == (409, "case_closed")
    assert claim() == (409, "case_closed")
    assert act("manager", case, "reopen").status_code == 200
    assert claim() == (409, "already_assigned")  # still eligible, so it stayed with them
    assert assign(None) == (200, None)
    assert claim() == (200, None)


# --- All or nothing -------------------------------------------------------------


@pytest.mark.parametrize("table", ["case_events", "case_event_content", "audit_events"])
@pytest.mark.parametrize("operation", ["resolve", "escalate", "reopen"])
def test_nothing_is_saved_when_a_write_fails(session, world, table, operation):
    case, manager = world.cases["a_agent"], world.callers["manager"]
    set_status(session, case, S.CLOSED if operation == "reopen" else S.IN_PROGRESS)
    leave_team(session, case, world.users["agent"])  # so reopening also unassigns
    session.commit()
    before, version = saved(session, case), case.version
    # A real database failure. The test transaction rolls the rename back.
    session.execute(text(f"ALTER TABLE {table} RENAME TO {table}_unavailable"))
    session.commit()
    with pytest.raises(DBAPIError):
        if operation == "resolve":
            change_status(
                session,
                manager,
                case.id,
                version=version,
                status=S.RESOLVED,
                resolution_summary=SUMMARY,
            )
        else:
            change = escalate_case if operation == "escalate" else reopen_case
            change(session, manager, case.id, version=version, reason=REASON)
    session.execute(text(f"ALTER TABLE {table}_unavailable RENAME TO {table}"))
    session.commit()  # would also persist anything the service had left pending
    assert saved(session, case) == before


# --- Concurrency, with separate connections and real commits --------------------


def in_own_session(engine, user, operation, *args, **kwargs):
    def action():
        with Session(engine, expire_on_commit=False) as session:
            caller = build_caller_context(session, session.get_one(User, user.id))
            return operation(session, caller, *args, **kwargs)

    return action


def hold_until_all_have_read(monkeypatch, service, parties=2):
    """Let `parties` callers read and check the same version before any of them writes."""
    all_have_read = threading.Barrier(parties, timeout=10)
    real_change = service.case_change

    @contextmanager
    def wait_then_change(session):
        all_have_read.wait()
        with real_change(session):
            yield

    monkeypatch.setattr(service, "case_change", wait_then_change)


@pytest.fixture
def resolved(engine, live):
    """The live case, claimed by the first agent and resolved by real operations."""
    agent, case_id = live.agents[0], live.case.id
    in_own_session(engine, agent, claim_case, case_id)()
    in_own_session(engine, agent, change_status, case_id, version=2, status=S.IN_PROGRESS)()
    in_own_session(
        engine,
        agent,
        change_status,
        case_id,
        version=3,
        status=S.RESOLVED,
        resolution_summary=SUMMARY,
    )()
    return live


@pytest.mark.parametrize("rival", ["same change", "different change"])
def test_of_two_simultaneous_changes_exactly_one_succeeds(engine, resolved, monkeypatch, rival):
    hold_until_all_have_read(monkeypatch, case_lifecycle)
    case_id = resolved.case.id
    rival_status = S.CLOSED if rival == "same change" else S.IN_PROGRESS
    results = run_together(
        in_own_session(engine, resolved.customer, confirm_closure, case_id, version=4),
        in_own_session(
            engine, resolved.manager, change_status, case_id, version=4, status=rival_status
        ),
    )
    (winner,) = [result for result in results if isinstance(result, Case)]
    (loser,) = [result for result in results if result is not winner]
    assert isinstance(loser, StaleCaseError)

    with Session(engine) as session:
        case = session.get_one(Case, case_id)
        assert (case.status, case.version) == (winner.status, 5)
        # Claimed, started, resolved, and one of the two changes.
        assert session.scalar(select(func.count()).select_from(CaseEvent)) == 4
        assert session.scalar(select(func.count()).select_from(AuditEvent)) == 4


def test_a_member_cannot_be_removed_while_their_case_is_reopened(engine, resolved, monkeypatch):
    """The removal waits for the reopening, then sees the unclosed case and is refused."""
    agent, case_id = resolved.agents[0], resolved.case.id
    in_own_session(engine, resolved.customer, confirm_closure, case_id, version=4)()
    locked, removing = threading.Event(), threading.Event()
    lock_eligibility = case_lifecycle.lock_eligibility
    lock_membership = team_repository.lock_membership

    def lock_then_wait_for_the_removal(*args):
        facts = lock_eligibility(*args)
        locked.set()
        assert removing.wait(timeout=10)
        return facts

    def announce(*args, for_removal=False):
        if for_removal:
            removing.set()
        return lock_membership(*args, for_removal=for_removal)

    monkeypatch.setattr(case_lifecycle, "lock_eligibility", lock_then_wait_for_the_removal)
    monkeypatch.setattr(team_repository, "lock_membership", announce)

    def remove():
        assert locked.wait(timeout=10)
        with Session(engine) as session:
            return remove_member(
                session, resolved.manager, team_name="Deliveries", email=agent.email
            )

    reopened, refused = run_together(
        in_own_session(engine, resolved.manager, reopen_case, case_id, version=5, reason=REASON),
        remove,
    )
    assert isinstance(reopened, Case) and reopened.assigned_to_user_id == agent.id
    assert isinstance(refused, TeamAdministrationError)
