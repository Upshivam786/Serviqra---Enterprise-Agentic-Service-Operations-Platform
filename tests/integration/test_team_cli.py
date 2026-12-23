"""Support team commands of the operator CLI."""

import sys
from contextlib import nullcontext

import pytest
from sqlalchemy import select

from app import cli
from app.models import AuditEvent, RoleName, SupportTeam, SupportTeamMember
from tests.integration.conftest import PASSWORD

ADMIN = "admin@example.com"
AGENT = "agent@example.com"


@pytest.fixture
def run(session, settings, monkeypatch, capsys):
    """Run a command; return what it printed. Failures raise SystemExit."""
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "build_session_factory", lambda _: lambda: nullcontext(session))

    def run(*args, password=PASSWORD):
        def getpass(_prompt):
            assert password is not None, "this command must not ask for a password"
            return password

        monkeypatch.setattr(cli.getpass, "getpass", getpass)
        monkeypatch.setattr(sys, "argv", ["app.cli", *args])
        capsys.readouterr()
        cli.main()
        return capsys.readouterr().out

    return run


@pytest.fixture
def people(make_user):
    return {
        "admin": make_user(RoleName.ADMINISTRATOR, email=ADMIN),
        "agent": make_user(RoleName.SUPPORT_AGENT, email=AGENT),
    }


def as_admin(*args, email=ADMIN):
    return (*args, "--admin-email", email)


def durable(session, model):
    session.rollback()
    return session.scalars(select(model)).all()


def team_audits(session):
    return [a for a in durable(session, AuditEvent) if a.entity_type == "support_team"]


def test_create_list_add_and_remove(session, run, people):
    assert run("list-teams", password=None) == "No support teams\n"

    out = run(*as_admin("create-team", "--name", " Billing ", "--description", "Invoices"))
    (team,) = durable(session, SupportTeam)
    assert (team.name, team.description, team.is_active) == ("Billing", "Invoices", True)
    assert out == f"Created team {team.id}\n"

    member = ("--team", "Billing", "--email", "AGENT@example.com")
    agent = people["agent"]
    assert run(*as_admin("add-team-member", *member)) == f"Added user {agent.id}\n"
    (membership,) = durable(session, SupportTeamMember)
    assert (membership.team_id, membership.user_id) == (team.id, agent.id)
    assert membership.added_by_user_id == people["admin"].id
    assert run("list-teams", password=None) == (
        f"Billing (active) {team.id}\n  {AGENT} {agent.id}\n"
    )

    assert run(*as_admin("remove-team-member", *member)) == f"Removed user {agent.id}\n"
    assert durable(session, SupportTeamMember) == []

    audits = team_audits(session)
    assert [(a.action, a.details) for a in sorted(audits, key=lambda a: a.action)] == [
        ("support_team.created", {"name": "Billing"}),
        ("support_team.member_added", {"user_id": str(agent.id)}),
        ("support_team.member_removed", {"user_id": str(agent.id)}),
    ]
    assert {(a.entity_id, a.actor_user_id) for a in audits} == {(team.id, people["admin"].id)}


@pytest.mark.parametrize(
    "command",
    [
        ("create-team", "--name", "New"),
        ("add-team-member", "--team", "Billing", "--email", AGENT),
        ("remove-team-member", "--team", "Billing", "--email", AGENT),
    ],
    ids=lambda command: command[0],
)
def test_changes_need_an_active_administrators_password(session, run, people, make_user, command):
    session.add(SupportTeam(name="Billing"))
    make_user(RoleName.MANAGER, email="manager@example.com")
    make_user(RoleName.ADMINISTRATOR, email="gone@example.com", is_active=False)
    for email, password, message in (
        (ADMIN, "wrong", "Incorrect administrator email or password"),
        ("nobody@example.com", PASSWORD, "Incorrect administrator email or password"),
        ("gone@example.com", PASSWORD, "Incorrect administrator email or password"),
        ("manager@example.com", PASSWORD, "Only an administrator can change support teams"),
    ):
        with pytest.raises(SystemExit) as exit_:
            run(*as_admin(*command, email=email), password=password)
        assert exit_.value.code == message
    with pytest.raises(SystemExit) as exit_:
        run(*command)  # --admin-email is required
    assert exit_.value.code == 2
    assert len(durable(session, SupportTeam)) == 1
    assert durable(session, SupportTeamMember) == [] and team_audits(session) == []


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("--name", "Billing"), "already in use"),
        (("--name", "  "), "1 to 100 printable"),
        (("--name", "x" * 101), "1 to 100 printable"),
        (("--name", "two\nlines"), "1 to 100 printable"),
        (("--name", "Ok", "--description", "x" * 256), "at most 255"),
    ],
)
def test_invalid_teams(session, run, people, args, message):
    session.add(SupportTeam(name="Billing"))
    session.commit()
    with pytest.raises(SystemExit, match=message):
        run(*as_admin("create-team", *args))
    assert len(durable(session, SupportTeam)) == 1


def test_invalid_members(session, run, people, make_user):
    session.add(SupportTeam(name="Billing"))
    make_user(RoleName.MANAGER, email="manager@example.com")
    make_user(RoleName.SUPPORT_AGENT, email="off@example.com", is_active=False)
    make_user(RoleName.SUPPORT_AGENT, RoleName.CUSTOMER, email="both@example.com")

    def refused(command, team, email, message):
        with pytest.raises(SystemExit, match=message):
            run(*as_admin(command, "--team", team, "--email", email))
        session.rollback()

    refused("add-team-member", "Nope", AGENT, "team does not exist")
    refused("add-team-member", "Billing", "nobody@example.com", "User does not exist")
    for email in ("manager@example.com", "off@example.com", "both@example.com"):
        refused("add-team-member", "Billing", email, "Only active support agents")
    refused("remove-team-member", "Billing", AGENT, "not a member")
    run(*as_admin("add-team-member", "--team", "Billing", "--email", AGENT))
    refused("add-team-member", "Billing", AGENT, "already a member")


def test_a_member_with_unclosed_cases_cannot_be_removed(session, run, world):
    case = world.cases["a_agent"]
    command = as_admin("remove-team-member", "--team", "Deliveries", "--email", AGENT)
    with pytest.raises(SystemExit, match="1 unclosed case"):
        run(*command)
    session.rollback()
    case.assigned_to_user_id = None
    session.commit()
    assert "Removed" in run(*command)
