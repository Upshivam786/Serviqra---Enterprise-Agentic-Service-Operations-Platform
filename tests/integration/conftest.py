"""Integration fixtures, backed by the database in docker-compose.test.yml.

The schema is built once by the real migrations. Each test runs inside a
transaction that is rolled back, so tests cannot affect each other.
"""

import sys
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import cli
from app.db import build_engine, get_session
from app.main import create_app
from app.models import (
    Case,
    CaseCategory,
    Customer,
    Order,
    OrderStatus,
    RoleName,
    SupportTeam,
    SupportTeamMember,
    User,
)
from app.repositories.users import get_role
from app.security.passwords import hash_password
from app.security.tokens import create_access_token
from app.services.caller import build_caller_context
from app.services.payment_provider import SimulatedPaymentProvider
from tests.conftest import TEST_DATABASE

PASSWORD = "synthetic-test-password"


@pytest.fixture(scope="session")
def alembic_config(settings):
    config = Config(Path(__file__).parents[2] / "alembic.ini")
    config.attributes["settings"] = settings
    return config


@pytest.fixture(scope="session")
def engine(settings, alembic_config):
    engine = build_engine(settings)
    with engine.begin() as connection:
        # The schema is about to be dropped: be certain this is the test database.
        assert connection.scalar(text("SELECT current_database()")) == TEST_DATABASE
        connection.execute(text("DROP SCHEMA public CASCADE"))
        connection.execute(text("CREATE SCHEMA public"))
    command.upgrade(alembic_config, "head")
    yield engine
    engine.dispose()


@pytest.fixture
def session(engine):
    with engine.connect() as connection:
        transaction = connection.begin()
        with Session(
            connection, join_transaction_mode="create_savepoint", expire_on_commit=False
        ) as session:
            yield session
        transaction.rollback()


@pytest.fixture
def client(settings, session):
    app = create_app(settings)
    app.dependency_overrides[get_session] = lambda: session
    # Otherwise it would commit for real, outside the test's transaction.
    app.state.payment_provider = SimulatedPaymentProvider(lambda: nullcontext(session))
    with TestClient(app) as client:
        yield client


@pytest.fixture(scope="session")
def password_hash():
    return hash_password(PASSWORD)


@pytest.fixture
def make_user(session, password_hash):
    def make(*roles: RoleName, email="user@example.com", is_active=True) -> User:
        user = User(
            email=email,
            full_name="Synthetic User",
            password_hash=password_hash,
            is_active=is_active,
            roles=[get_role(session, role) for role in roles],
        )
        session.add(user)
        session.commit()
        return user

    return make


@pytest.fixture
def auth(settings):
    def headers(user: User) -> dict[str, str]:
        return {"Authorization": f"Bearer {create_access_token(user.id, settings)}"}

    return headers


@pytest.fixture
def shop(session, make_user):
    """Two customers with a login and one order each."""

    def account(n: int):
        user = make_user(RoleName.CUSTOMER, email=f"login{n}@example.com")
        customer = Customer(name=f"Customer {n}", email=f"c{n}@example.com", user_id=user.id)
        order = Order(
            order_number=f"TEST-{n}",
            customer=customer,
            status=OrderStatus.PROCESSING,
            category="Books",
            amount="10.50",
            currency="INR",
        )
        session.add(order)
        session.commit()
        return SimpleNamespace(user=user, customer=customer, order=order)

    return SimpleNamespace(a=account(1), b=account(2))


@pytest.fixture
def world(session, shop, make_user):
    """Callers of every kind, and one case for each way of relating to them."""
    active, inactive, other = (
        SupportTeam(name="Deliveries"),
        SupportTeam(name="Legacy", is_active=False),
        SupportTeam(name="Billing"),
    )
    session.add_all([active, inactive, other])
    session.flush()

    def staff(name, *roles, teams=()):
        user = make_user(*roles, email=f"{name}@example.com")
        session.add_all(SupportTeamMember(team_id=team.id, user_id=user.id) for team in teams)
        session.flush()
        return user

    agent = staff("agent", RoleName.SUPPORT_AGENT, teams=[active, inactive])
    teammate = staff("teammate", RoleName.SUPPORT_AGENT, teams=[active])
    users = {
        "customer_a": shop.a.user,
        "customer_b": shop.b.user,
        "unlinked_customer": make_user(RoleName.CUSTOMER, email="unlinked@example.com"),
        "agent": agent,
        "teammate": teammate,
        "teamless_agent": staff("teamless", RoleName.SUPPORT_AGENT),
        "manager": staff("manager", RoleName.MANAGER),
        "administrator": staff("admin", RoleName.ADMINISTRATOR),
        "auditor": staff("auditor", RoleName.AUDITOR),
        "agent_manager": staff("lead", RoleName.SUPPORT_AGENT, RoleName.MANAGER),
        "roleless": staff("nobody"),
    }
    # Name: (owner, team, assignee). Created in this order, one minute apart.
    layout = {
        "a_triage": (shop.a, None, None),
        "b_triage": (shop.b, None, None),
        "a_queue": (shop.a, active, None),
        "b_inactive_queue": (shop.b, inactive, None),
        "b_other_queue": (shop.b, other, None),
        "a_agent": (shop.a, active, agent),
        "b_teammate": (shop.b, active, teammate),
        "b_agent_in_other_team": (shop.b, other, agent),
    }
    now = datetime.now(UTC)
    cases = {
        name: Case(
            customer_id=owner.customer.id,
            created_by_user_id=owner.user.id,
            team_id=team and team.id,
            assigned_to_user_id=assignee and assignee.id,
            category=CaseCategory.ORDERS_DELIVERY,
            created_at=now + timedelta(minutes=n),
            subject="Parcel has not arrived",
            description="Ordered two weeks ago.",
        )
        for n, (name, (owner, team, assignee)) in enumerate(layout.items())
    }
    session.add_all(cases.values())
    session.commit()
    return SimpleNamespace(
        cases=cases,
        users=users,
        callers={name: build_caller_context(session, user) for name, user in users.items()},
    )


@pytest.fixture
def run_cli(session, settings, monkeypatch, capsys):
    """Run a CLI command; return what it printed. Failures raise SystemExit.

    Every password prompt gets the same answer, or the next one of a list.
    """
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "build_session_factory", lambda _: lambda: nullcontext(session))

    def run(*args, password=PASSWORD):
        answers = iter(password) if isinstance(password, list) else None

        def getpass(_prompt):
            assert password is not None, "this command must not ask for a password"
            return next(answers) if answers else password

        monkeypatch.setattr(cli.getpass, "getpass", getpass)
        monkeypatch.setattr(sys, "argv", ["app.cli", *args])
        capsys.readouterr()
        cli.main()
        return capsys.readouterr().out

    return run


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
        yield SimpleNamespace(agents=agents, manager=manager, customer=login, team=team, case=case)
    finally:
        # History rows cannot be deleted, but TRUNCATE is allowed. `engine` has
        # already made certain that this is the test database.
        with engine.begin() as connection:
            connection.execute(
                text("TRUNCATE users, customers, support_teams, simulated_refunds CASCADE")
            )
