"""Building a CallerContext from an authenticated user."""

from contextlib import contextmanager

import pytest
from sqlalchemy import event

from app.models import RoleName, SupportTeam, SupportTeamMember
from app.services.caller import build_caller_context
from app.services.case_policy import STAFF_ROLES
from app.services.errors import CasePermissionError, RoleConflictError


@contextmanager
def recorded_sql(session):
    statements = []

    def record(_conn, _cursor, statement, *_args):
        statements.append(statement)

    engine = session.get_bind()
    event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", record)


@pytest.fixture
def teams(session):
    active, inactive = SupportTeam(name="Billing"), SupportTeam(name="Legacy", is_active=False)
    session.add_all([active, inactive])
    session.flush()
    return active, inactive


@pytest.mark.parametrize("staff", sorted(STAFF_ROLES))
def test_customer_plus_staff_is_refused_before_any_query(session, make_user, staff):  # R3
    user = make_user(RoleName.CUSTOMER, staff, email="both@example.com")
    with recorded_sql(session) as statements, pytest.raises(RoleConflictError):
        build_caller_context(session, user)
    assert statements == []


def test_customer_with_a_customer_record(session, shop):
    caller = build_caller_context(session, shop.a.user)
    assert caller.is_customer
    assert caller.customer_id == shop.a.customer.id
    assert caller.staff_roles == frozenset()
    assert caller.team_ids == caller.active_team_ids == frozenset()


def test_customer_without_a_customer_record(session, make_user):  # Q7
    caller = build_caller_context(session, make_user(RoleName.CUSTOMER, email="c@example.com"))
    assert caller.is_customer
    assert caller.customer_id is None


def test_agent_teams_and_active_teams_are_separate(session, make_user, teams):  # Q1
    active, inactive = teams
    agent = make_user(RoleName.SUPPORT_AGENT, email="agent@example.com")
    session.add_all(
        [
            SupportTeamMember(team_id=active.id, user_id=agent.id),
            SupportTeamMember(team_id=inactive.id, user_id=agent.id),
        ]
    )
    session.flush()

    caller = build_caller_context(session, agent)
    assert not caller.is_customer and caller.customer_id is None
    assert caller.staff_roles == {RoleName.SUPPORT_AGENT}
    assert caller.team_ids == {active.id, inactive.id}
    assert caller.active_team_ids == {active.id}


def test_staff_roles_combine_and_only_agents_get_teams(session, make_user, teams):
    active, _ = teams
    user = make_user(RoleName.MANAGER, RoleName.AUDITOR, email="lead@example.com")
    # Not allowed by the service rules, but the database alone does not stop it.
    session.add(SupportTeamMember(team_id=active.id, user_id=user.id))
    session.flush()

    caller = build_caller_context(session, user)
    assert caller.staff_roles == {RoleName.MANAGER, RoleName.AUDITOR}
    assert caller.team_ids == frozenset()


def test_a_user_without_roles_gets_an_empty_context(session, make_user):
    caller = build_caller_context(session, make_user(email="nobody@example.com"))
    assert not caller.is_customer and caller.staff_roles == frozenset()


def test_inactive_users_are_refused(session, make_user):
    user = make_user(RoleName.MANAGER, email="gone@example.com", is_active=False)
    with pytest.raises(CasePermissionError):
        build_caller_context(session, user)
