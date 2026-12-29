"""The command `sample-cases`: invented data for trying the app."""

import json
from collections import Counter

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import sample_cases
from app.core.config import Environment
from app.models import Base, Case, CaseNote, CaseStatus, Customer, RoleName, SupportTeamMember, User
from app.repositories.users import get_by_email
from app.security.passwords import verify_password
from app.services.caller import build_caller_context
from app.services.case_notes import add_reply
from app.services.seed import DATA_DIR
from tests.integration.conftest import PASSWORD

ADMIN = "admin@example.com"
COMMAND = ("sample-cases", "--admin-email", ADMIN)
NEW = "sample-only-password"
ANSWERS = [PASSWORD, NEW, NEW]
STAFF = ("sample-agent@example.com", "sample-manager@example.com")


@pytest.fixture
def admin(make_user):
    return make_user(RoleName.ADMINISTRATOR, email=ADMIN)


def everything(session):
    """Every row of every table, except the audit records."""
    session.rollback()
    return {
        table.name: sorted(map(repr, session.execute(select(table))))
        for table in Base.metadata.sorted_tables
        if table.name != "audit_events"
    }


def test_adds_cases_and_two_accounts(session, run_cli, admin, caplog):
    out = run_cli(*COMMAND, password=ANSWERS)
    assert out == (
        "Created sample-manager@example.com\nCreated sample-agent@example.com\n"
        "Added 12 invented cases. Already there: 0\n"
    )
    assert NEW not in out + caplog.text
    session.rollback()
    cases = session.scalars(select(Case)).all()
    assert len(cases) == 12
    states = Counter(case.status for case in cases)
    assert set(states) == set(CaseStatus) - {CaseStatus.WAITING_FOR_APPROVAL}
    unassigned = [case for case in cases if case.assigned_to_user_id is None]
    assert Counter(case.team_id is None for case in unassigned) == {False: 3, True: 1}
    kinds = Counter(session.scalars(select(CaseNote.visibility)))
    assert len(kinds) == 2 and min(kinds.values()) >= 5

    roles = {RoleName.SUPPORT_AGENT, RoleName.MANAGER}
    accounts = [get_by_email(session, email) for email in STAFF]
    assert {role for user in accounts for role in user.role_names} == roles
    assert all(verify_password(NEW, user.password_hash) for user in accounts)
    # Marked as invented. Nobody can sign in as one of these customers.
    owners = session.scalars(select(Customer)).all()
    assert len(owners) == 3 and all(owner.is_sample for owner in owners)
    for owner in owners:
        hashed = session.get_one(User, owner.user_id).password_hash
        assert not verify_password(NEW, hashed) and not verify_password(PASSWORD, hashed)


def test_a_second_run_adds_and_changes_nothing(session, run_cli, admin):
    run_cli(*COMMAND, password=ANSWERS)
    # Somebody worked with it meanwhile.
    agent = get_by_email(session, STAFF[0])
    mine = select(Case).where(
        Case.assigned_to_user_id == agent.id, Case.status == CaseStatus.IN_PROGRESS
    )
    case = session.scalars(mine).first()
    add_reply(session, build_caller_context(session, agent), case.id, body="Mine")
    before = everything(session)
    # It does not even ask for their password again.
    out = run_cli(*COMMAND, password=[PASSWORD])
    assert out == "Added 0 invented cases. Already there: 12\n"
    assert everything(session) == before


def test_only_what_is_missing_is_added(session, run_cli, admin, monkeypatch):
    real, calls = sample_cases._add, []

    def stop_after_five(*args, **kwargs):
        calls.append(1)
        if len(calls) > 5:
            raise KeyboardInterrupt
        real(*args, **kwargs)

    monkeypatch.setattr(sample_cases, "_add", stop_after_five)
    with pytest.raises(KeyboardInterrupt):
        run_cli(*COMMAND, password=ANSWERS)
    monkeypatch.setattr(sample_cases, "_add", real)
    out = run_cli(*COMMAND, password=[PASSWORD])
    assert out == "Added 7 invented cases. Already there: 5\n"


def test_existing_records_stay_as_they_are(session, run_cli, world):
    before = everything(session)
    run_cli(*COMMAND, password=ANSWERS)
    after = everything(session)
    for table, rows in before.items():
        assert set(rows) <= set(after[table]), table


def test_refused_in_production(session, run_cli, admin, settings, monkeypatch):
    before = everything(session)
    live = settings.model_copy(update={"environment": Environment.PRODUCTION})
    monkeypatch.setattr("app.cli.get_settings", lambda: live)
    with pytest.raises(SystemExit, match="Refusing to add sample cases in production"):
        run_cli(*COMMAND, password=None)
    assert everything(session) == before


@pytest.mark.parametrize(
    ("answers", "message"),
    [
        (["wrong password"], "Incorrect administrator email or password"),
        ([PASSWORD, NEW, NEW + "x"], "Passwords do not match"),
        ([PASSWORD, "short", "short"], "at least 12 characters"),
    ],
)
def test_wrong_passwords_add_nothing(session, run_cli, admin, answers, message):
    before = everything(session)
    with pytest.raises(SystemExit, match=message):
        run_cli(*COMMAND, password=answers)
    assert everything(session) == before


def test_only_an_administrator(session, run_cli, make_user):
    make_user(RoleName.MANAGER, email=ADMIN)
    with pytest.raises(SystemExit, match="Only an administrator can do this"):
        run_cli(*COMMAND, password=[PASSWORD])


@pytest.mark.parametrize("taken", ["role", "blocked", "customer", "customer_login"])
def test_accounts_of_others_are_never_used(session, run_cli, admin, make_user, taken):
    if taken == "role":
        make_user(RoleName.AUDITOR, email=STAFF[0])
    elif taken == "blocked":
        make_user(RoleName.SUPPORT_AGENT, email=STAFF[0], is_active=False)
    else:
        is_login = taken == "customer_login"
        login = make_user(RoleName.CUSTOMER, email="other@example.com") if is_login else None
        customer = json.loads((DATA_DIR / "sample_cases.json").read_text())["customers"][0]
        own_id = {"id": customer["id"], "user_id": login.id} if login else {}
        session.add(Customer(name="A real one", email=customer["email"], **own_id))
        session.commit()
    before = everything(session)
    with pytest.raises(SystemExit, match="already"):
        run_cli(*COMMAND, password=[PASSWORD])
    assert everything(session) == before


def test_an_agent_who_left_the_team_is_not_put_back(session, run_cli, admin):
    run_cli(*COMMAND, password=ANSWERS)
    agent = get_by_email(session, STAFF[0])
    session.delete(session.scalars(select(SupportTeamMember).filter_by(user_id=agent.id)).one())
    session.commit()
    run_cli(*COMMAND, password=[PASSWORD])
    assert session.scalar(select(func.count()).select_from(SupportTeamMember)) == 0


def test_two_runs_at_once(engine, session, run_cli, admin):
    with Session(engine) as other:
        assert not sample_cases.is_running_elsewhere(other)
        with pytest.raises(SystemExit, match="already running"):
            run_cli(*COMMAND, password=None)
    assert session.scalar(select(func.count()).select_from(Case)) == 0
