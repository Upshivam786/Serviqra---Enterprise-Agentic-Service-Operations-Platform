"""Assigning, reassigning, unassigning and claiming cases (FR-006)."""

import threading
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.models import (
    AuditEvent,
    Case,
    CaseCategory,
    CaseEvent,
    CaseStatus,
    CaseVisibility,
    Customer,
    RoleName,
    SupportTeam,
    SupportTeamMember,
    User,
)
from app.repositories import support_teams as team_repository
from app.repositories.users import get_role
from app.services import case_assignment
from app.services.caller import build_caller_context
from app.services.case_assignment import assign_case, claim_case
from app.services.errors import ConcurrentUpdateError, DomainError, StaleCaseError
from app.services.support_teams import TeamAdministrationError, remove_member
from tests.integration.test_case_api import CUSTOMER_CASE_FIELDS, STAFF_CASE_FIELDS
from tests.integration.test_case_service import VISIBLE

CASES = "/api/v1/cases"


@pytest.fixture
def api(client, world, auth):
    """Assign and claim as a named caller of `world`."""

    def assign(name, case, *, team="same", assignee=None, version=None):
        body = {
            "team_id": str(case.team_id) if team == "same" else team and str(team),
            "assigned_to_user_id": assignee and str(assignee),
            "version": version or case.version,
        }
        url = f"{CASES}/{case.id}/assignment"
        return client.put(url, json=body, headers=auth(world.users[name]))

    def claim(name, case_id):
        return client.post(f"{CASES}/{case_id}/claim", headers=auth(world.users[name]))

    return SimpleNamespace(assign=assign, claim=claim)


def outcome(response):
    body = response.json()
    return response.status_code, body.get("code")


def recorded(session, case):
    """Durable history as (type, from, to), and durable audit records."""
    session.rollback()
    events = session.scalars(
        select(CaseEvent).where(CaseEvent.case_id == case.id).order_by(CaseEvent.seq)
    ).all()
    assert all(event.visibility is CaseVisibility.INTERNAL for event in events)
    audits = session.scalars(select(AuditEvent)).all()
    return [(e.event_type.value, e.details["from"], e.details["to"]) for e in events], audits


def set_status(session, case, status):
    """Move a case to a status without the (not yet built) status service."""
    if status in (CaseStatus.RESOLVED, CaseStatus.CLOSED):
        # The pointer's foreign key is deferred to commit, which never comes here.
        case.resolution_content_id = uuid4()
        case.resolution_content_kind = "resolution_summary"
        case.resolved_at = func.now()
        case.closed_at = func.now() if status is CaseStatus.CLOSED else None
    case.status = status
    session.commit()


# --- Who may assign -------------------------------------------------------------


@pytest.mark.parametrize("name", VISIBLE)
def test_only_managers_assign(session, world, api, name):
    for case_name, case in world.cases.items():
        if case.team_id is None:
            continue
        response = api.assign(name, case, assignee=None, version=case.version)
        if case_name not in VISIBLE[name]:
            assert outcome(response) == (404, "case_not_found")
        elif name not in ("manager", "agent_manager"):
            assert outcome(response) == (403, "forbidden")
        elif case_name == "b_inactive_queue":
            assert response.status_code == 200  # already so: nothing to change
        else:
            assert response.status_code == 200
            assert response.json()["assigned_to_user_id"] is None


def test_assign_reassign_unassign_and_return_to_triage(session, world, api):
    case, agent, teammate = world.cases["a_triage"], world.users["agent"], world.users["teammate"]
    team = world.cases["a_queue"].team_id
    steps = [
        {"team": team, "assignee": agent.id},
        {"team": team, "assignee": teammate.id},
        {"team": team, "assignee": None},
        {"team": None, "assignee": None},
    ]
    for version, step in enumerate(steps, start=1):
        response = api.assign("manager", case, version=version, **step)
        assert response.status_code == 200
        body = response.json()
        assert set(body) == STAFF_CASE_FIELDS
        assert body["team_id"] == (step["team"] and str(step["team"]))
        assert body["assigned_to_user_id"] == (step["assignee"] and str(step["assignee"]))
        assert (body["version"], body["status"]) == (version + 1, "open")

    events, audits = recorded(session, case)
    team, agent_id, teammate_id = str(team), str(agent.id), str(teammate.id)
    assert events == [
        ("team_assigned", None, team),
        ("assigned", None, agent_id),
        ("assigned", agent_id, teammate_id),
        ("unassigned", teammate_id, None),
        ("team_assigned", team, None),
    ]
    assert len(audits) == 4
    assert {(a.action, a.entity_id, a.actor_user_id) for a in audits} == {
        ("case.assignment_changed", case.id, world.users["manager"].id)
    }
    assert {
        "from_team_id": team,
        "to_team_id": team,
        "from_assignee_id": agent_id,
        "to_assignee_id": teammate_id,
    } in [a.details for a in audits]


def test_an_unchanged_assignment_records_nothing(session, world, api):
    case = world.cases["a_agent"]
    response = api.assign("manager", case, assignee=world.users["agent"].id)
    assert (response.status_code, response.json()["version"]) == (200, 1)
    assert recorded(session, case) == ([], [])


@pytest.mark.parametrize("status", list(CaseStatus))
def test_every_status_but_closed_can_be_assigned(session, world, api, status):  # Q2
    case = world.cases["a_queue"]
    set_status(session, case, status)
    response = api.assign("manager", case, assignee=world.users["agent"].id)
    if status is CaseStatus.CLOSED:
        assert outcome(response) == (409, "case_closed")
    else:
        assert (response.status_code, response.json()["status"]) == (200, status.value)


# --- Teams and assignees --------------------------------------------------------


def test_ineligible_assignees_are_refused(session, world, api, make_user):
    case = world.cases["a_queue"]

    def member(email, *roles, **options):
        user = make_user(*roles, email=email, **options)
        session.add(SupportTeamMember(team_id=case.team_id, user_id=user.id))
        session.commit()
        return user.id

    ineligible = {
        "agent of no team": world.users["teamless_agent"].id,
        "inactive": member("off@example.com", RoleName.SUPPORT_AGENT, is_active=False),
        "not an agent": member("m@example.com", RoleName.MANAGER),
        "also a customer": member("both@example.com", RoleName.SUPPORT_AGENT, RoleName.CUSTOMER),
        "unknown user": uuid4(),
    }
    for reason, user_id in ineligible.items():
        response = api.assign("manager", case, assignee=user_id)
        assert outcome(response) == (422, "assignee_not_eligible"), reason
    assert recorded(session, case) == ([], [])


def test_the_assignee_must_be_in_the_new_team(world, api):
    case, other_team = world.cases["a_queue"], world.cases["b_other_queue"].team_id
    response = api.assign("manager", case, team=other_team, assignee=world.users["agent"].id)
    assert outcome(response) == (422, "assignee_not_eligible")


def test_an_assignee_needs_a_team(world, api):
    response = api.assign(
        "manager", world.cases["a_queue"], team=None, assignee=world.users["agent"].id
    )
    assert outcome(response) == (422, "assignee_not_eligible")


@pytest.mark.parametrize("with_assignee", [False, True])
def test_unknown_and_inactive_teams(world, api, with_assignee):
    case, assignee = world.cases["a_queue"], with_assignee and world.users["agent"].id or None
    inactive = world.cases["b_inactive_queue"].team_id
    response = api.assign("manager", case, team=inactive, assignee=assignee)
    assert outcome(response) == (422, "inactive_team")
    response = api.assign("manager", case, team=uuid4(), assignee=assignee)
    assert outcome(response) == (404, "team_not_found")


def test_a_stale_version_is_refused(session, world, api):
    case = world.cases["a_queue"]
    response = api.assign("manager", case, assignee=world.users["agent"].id, version=2)
    assert outcome(response) == (409, "stale_version")
    assert recorded(session, case) == ([], [])


@pytest.mark.parametrize(
    "change",
    [
        {"team_id": ...},
        {"assigned_to_user_id": ...},
        {"version": ...},
        {"version": 0},
        {"team_id": "x"},
        {"status": "closed"},
        {"priority": "high"},
    ],
    ids=str,
)
def test_assignment_validation(client, world, auth, change):
    case = world.cases["a_queue"]
    body = {"team_id": str(case.team_id), "assigned_to_user_id": None, "version": 1} | change
    body = {key: value for key, value in body.items() if value is not ...}
    url = f"{CASES}/{case.id}/assignment"
    response = client.put(url, json=body, headers=auth(world.users["manager"]))
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], list)


# --- Claiming -------------------------------------------------------------------


CLAIMABLE = {("agent", "a_queue"), ("teammate", "a_queue")}
AGENTS = {"agent", "teammate", "teamless_agent", "agent_manager"}


@pytest.mark.parametrize("name", VISIBLE)
def test_who_can_claim_what(world, api, name):
    for case_name, case in world.cases.items():
        got = outcome(api.claim(name, case.id))
        if case_name not in VISIBLE[name]:
            assert got == (404, "case_not_found"), case_name
        elif name not in AGENTS:
            assert got == (403, "forbidden"), case_name
        elif (name, case_name) in CLAIMABLE:
            assert got == (200, None)
        elif case.assigned_to_user_id is not None:
            assert got == (409, "already_assigned"), case_name
        else:
            # Visible through an inactive team, or as a manager outside the team.
            assert got == (422, "inactive_team"), case_name


def test_a_claim_is_recorded_and_hides_the_case_from_teammates(session, world, api):
    case, agent = world.cases["a_queue"], world.users["agent"]
    response = api.claim("agent", case.id)
    assert response.status_code == 200
    body = response.json()
    assert set(body) == STAFF_CASE_FIELDS
    assert body["assigned_to_user_id"] == str(agent.id)
    assert (body["version"], body["status"]) == (2, "open")

    events, (record,) = recorded(session, case)
    assert events == [("claimed", None, str(agent.id))]
    assert (record.action, record.actor_user_id) == ("case.claimed", agent.id)
    assert record.details["to_assignee_id"] == str(agent.id)

    assert outcome(api.claim("agent", case.id)) == (409, "already_assigned")
    hidden, missing = api.claim("teammate", case.id), api.claim("teammate", uuid4())  # D3
    assert hidden.status_code == missing.status_code == 404
    assert hidden.content == missing.content


@pytest.mark.parametrize("status", list(CaseStatus))
def test_claimable_statuses(session, world, api, status):  # R4
    case = world.cases["a_queue"]
    set_status(session, case, status)
    expected = {
        CaseStatus.OPEN: (200, None),
        CaseStatus.IN_PROGRESS: (200, None),
        CaseStatus.WAITING_FOR_CUSTOMER: (200, None),
        CaseStatus.CLOSED: (409, "case_closed"),
    }.get(status, (409, "not_claimable"))
    assert outcome(api.claim("agent", case.id)) == expected


def test_both_routes_need_a_token(client, world):
    case = world.cases["a_queue"]
    assert client.post(f"{CASES}/{case.id}/claim").status_code == 401
    body = {"team_id": None, "assigned_to_user_id": None, "version": 1}
    assert client.put(f"{CASES}/{case.id}/assignment", json=body).status_code == 401


def test_the_customer_never_sees_the_assignment(client, world, api, auth):  # D5
    case, agent = world.cases["a_queue"], world.users["agent"]
    assert api.claim("agent", case.id).status_code == 200
    assert api.assign("manager", case, assignee=world.users["teammate"].id).status_code == 200
    headers = auth(world.users["customer_a"])
    detail, listed = (
        client.get(f"{CASES}/{case.id}", headers=headers),
        client.get(CASES, headers=headers),
    )
    assert set(detail.json()["case"]) == CUSTOMER_CASE_FIELDS
    assert detail.json()["events"] == []
    for secret in (case.team_id, agent.id, world.users["teammate"].id):
        assert str(secret) not in detail.text and str(secret) not in listed.text


# --- All or nothing -------------------------------------------------------------


@pytest.mark.parametrize("table", ["case_events", "audit_events"])
@pytest.mark.parametrize("action", ["assign", "claim"])
def test_nothing_is_saved_when_a_write_fails(session, world, table, action):
    case, agent = world.cases["a_queue"], world.users["agent"]
    # A real database failure. The test transaction rolls the rename back.
    session.execute(text(f"ALTER TABLE {table} RENAME TO {table}_unavailable"))
    session.commit()
    with pytest.raises(DBAPIError):
        if action == "claim":
            claim_case(session, world.callers["agent"], case.id)
        else:
            assign_case(
                session,
                world.callers["manager"],
                case.id,
                version=1,
                team_id=case.team_id,
                assignee_id=agent.id,
            )
    session.execute(text(f"ALTER TABLE {table}_unavailable RENAME TO {table}"))
    session.commit()  # would also persist anything the service had left pending
    row = session.execute(select(Case.assigned_to_user_id, Case.version).where(Case.id == case.id))
    assert row.one() == (None, 1)
    assert recorded(session, case) == ([], [])


# --- Concurrency, with separate connections and real commits --------------------


@pytest.fixture
def live(engine, password_hash):
    """Committed data: one queued case, two agents of its team, and a manager."""
    try:
        with Session(engine, expire_on_commit=False) as session:

            def user(name, role):
                user = User(
                    email=f"{name}@example.com",
                    full_name=name,
                    password_hash=password_hash,
                    roles=[get_role(session, role)],
                )
                session.add(user)
                session.flush()
                return user

            agents = [user(f"agent{n}", RoleName.SUPPORT_AGENT) for n in (1, 2)]
            manager = user("manager", RoleName.MANAGER)
            login = user("customer", RoleName.CUSTOMER)
            customer = Customer(name="C", email="c@example.com", user_id=login.id)
            team = SupportTeam(name="Deliveries")
            session.add_all([customer, team])
            session.flush()
            session.add_all(SupportTeamMember(team_id=team.id, user_id=a.id) for a in agents)
            case = Case(
                customer_id=customer.id,
                created_by_user_id=login.id,
                team_id=team.id,
                subject="Parcel",
                description="Late",
                category=CaseCategory.ORDERS_DELIVERY,
            )
            session.add(case)
            session.commit()
        yield SimpleNamespace(agents=agents, manager=manager, team=team, case=case)
    finally:
        # History rows cannot be deleted, but TRUNCATE is allowed. `engine` has
        # already made certain that this is the test database.
        with engine.begin() as connection:
            connection.execute(text("TRUNCATE users, customers, support_teams CASCADE"))


def run_together(*actions):
    """Run each action in its own thread; return its result or its domain error."""
    results = [None] * len(actions)

    def run(index, action):
        try:
            results[index] = action()
        except (DomainError, TeamAdministrationError) as exc:
            results[index] = exc

    threads = [threading.Thread(target=run, args=item) for item in enumerate(actions)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
        assert not thread.is_alive()
    return results


def test_two_agents_claiming_together_exactly_one_succeeds(engine, live, monkeypatch):
    # Hold both back until each has read the case as unassigned.
    both_have_read = threading.Barrier(2, timeout=10)
    lock = case_assignment._lock_eligibility

    def wait_then_lock(*args):
        both_have_read.wait()
        return lock(*args)

    monkeypatch.setattr(case_assignment, "_lock_eligibility", wait_then_lock)

    def claim(agent):
        def action():
            with Session(engine, expire_on_commit=False) as session:
                caller = build_caller_context(session, session.get_one(User, agent.id))
                return claim_case(session, caller, live.case.id)

        return action

    results = run_together(*(claim(agent) for agent in live.agents))
    (winner,) = [n for n, result in enumerate(results) if isinstance(result, Case)]
    loser = results[1 - winner]
    assert isinstance(loser, StaleCaseError) and loser.status == 409

    with Session(engine) as session:
        case = session.get_one(Case, live.case.id)
        assert (case.assigned_to_user_id, case.version) == (live.agents[winner].id, 2)
        assert case.updated_at > case.created_at  # FR-009
        assert session.scalar(select(func.count()).select_from(CaseEvent)) == 1
        assert session.scalar(select(func.count()).select_from(AuditEvent)) == 1


def test_waiting_too_long_for_a_lock_is_a_conflict(engine, live, monkeypatch):
    monkeypatch.setattr(case_assignment, "LOCK_TIMEOUT_MS", 100)
    with Session(engine) as holder, Session(engine) as session:
        holder.scalar(
            select(SupportTeam.id).where(SupportTeam.id == live.team.id).with_for_update()
        )
        caller = build_caller_context(session, session.get_one(User, live.agents[0].id))
        with pytest.raises(ConcurrentUpdateError):
            claim_case(session, caller, live.case.id)
        holder.rollback()
        # The session is usable again, and nothing was saved.
        assert session.get_one(Case, live.case.id).assigned_to_user_id is None
        assert claim_case(session, caller, live.case.id).assigned_to_user_id == caller.user_id


def test_a_member_cannot_be_removed_while_being_assigned(engine, live, monkeypatch):
    """The removal waits for the assignment, then sees the new case and is refused."""
    agent, locked, removing = live.agents[0], threading.Event(), threading.Event()
    save, lock_membership = case_assignment._save, team_repository.lock_membership

    def save_once_removal_has_started(*args, **kwargs):
        locked.set()
        assert removing.wait(timeout=10)
        save(*args, **kwargs)

    def announce(*args, for_removal=False):
        if for_removal:
            removing.set()
        return lock_membership(*args, for_removal=for_removal)

    monkeypatch.setattr(case_assignment, "_save", save_once_removal_has_started)
    monkeypatch.setattr(team_repository, "lock_membership", announce)

    def assign():
        with Session(engine, expire_on_commit=False) as session:
            caller = build_caller_context(session, session.get_one(User, live.manager.id))
            return assign_case(
                session,
                caller,
                live.case.id,
                version=1,
                team_id=live.team.id,
                assignee_id=agent.id,
            )

    def remove():
        assert locked.wait(timeout=10)
        with Session(engine) as session:
            return remove_member(session, live.manager, team_name="Deliveries", email=agent.email)

    assigned, refused = run_together(assign, remove)
    assert isinstance(assigned, Case)
    assert isinstance(refused, TeamAdministrationError)
    assert "1 unclosed case" in str(refused)
