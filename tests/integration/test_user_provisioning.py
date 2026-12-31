"""Creating users: the service and the `create-user` command (U4)."""

import threading

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models import AuditEvent, Customer, RoleName, User
from app.repositories import users as user_repository
from app.services.users import (
    UserProvisioningError,
    create_first_administrator,
    create_user,
)
from tests.integration.conftest import PASSWORD

VALID = {
    "email": "New@Example.com",
    "full_name": "New User",
    "password": "long-enough-password",
    "role": RoleName.MANAGER,
}
ADMIN = "admin@example.com"
FIRST = ("create-user", "--name", "First", "--role", "administrator", "--bootstrap", "--email")


@pytest.fixture
def admin(make_user):
    return make_user(RoleName.ADMINISTRATOR, email=ADMIN)


def new_user(role="manager", *extra, admin_email=ADMIN):
    args = ("create-user", "--name", "New", "--role", role, "--email", "new@example.com")
    return (*args, *extra, "--admin-email", admin_email)


def durable_emails(session):
    session.rollback()
    return set(session.scalars(select(User.email)))


def created_audits(session):
    session.rollback()
    return session.scalars(select(AuditEvent).where(AuditEvent.action == "user.created")).all()


def test_create_staff_user(session, admin):
    user = create_user(session, admin, **VALID)
    assert user.email == "new@example.com"
    assert user.role_names == {RoleName.MANAGER}
    (event,) = created_audits(session)
    assert (event.entity_id, event.actor_user_id) == (user.id, admin.id)
    assert event.details == {"role": "manager", "bootstrap": False}


def test_create_customer_user_links_the_customer(session, admin):
    customer = Customer(name="C", email="c@example.com")
    session.add(customer)
    session.commit()
    args = VALID | {"role": RoleName.CUSTOMER, "customer_id": customer.id}
    user = create_user(session, admin, **args)
    assert customer.user_id == user.id
    with pytest.raises(UserProvisioningError, match="already linked"):
        create_user(session, admin, **(args | {"email": "second@example.com"}))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"password": "short"}, "at least 12"),
        ({"role": RoleName.CUSTOMER}, "customer ID is required"),
        ({"email": "ADMIN@example.com"}, "already registered"),
    ],
)
def test_invalid_requests_create_nothing(session, admin, change, message):
    with pytest.raises(UserProvisioningError, match=message):
        create_user(session, admin, **(VALID | change))
    assert durable_emails(session) == {ADMIN}


# --- The command: administrator password, or bootstrap ---------------------------


def test_an_administrator_creates_users(session, run_cli, admin):
    # The administrator's password first, then the new user's, twice.
    out = run_cli(*new_user(), password=[PASSWORD, VALID["password"], VALID["password"]])
    (event,) = created_audits(session)
    assert out == f"Created user {event.entity_id}\n"
    assert event.actor_user_id == admin.id
    # Further administrators are created the same way.
    run_cli(*(arg.replace("new@", "admin2@") for arg in new_user("administrator")))
    assert durable_emails(session) == {ADMIN, "new@example.com", "admin2@example.com"}


@pytest.mark.parametrize(
    ("email", "password", "message"),
    [
        (ADMIN, "wrong", "Incorrect administrator email or password"),
        ("nobody@example.com", PASSWORD, "Incorrect administrator email or password"),
        ("gone@example.com", PASSWORD, "Incorrect administrator email or password"),
        ("manager@example.com", PASSWORD, "Only an administrator can do this"),
    ],
)
def test_other_logins_cannot_create_users(
    session, run_cli, admin, make_user, email, password, message
):
    make_user(RoleName.ADMINISTRATOR, email="gone@example.com", is_active=False)
    make_user(RoleName.MANAGER, email="manager@example.com")
    # A single answer: the new user's password must never be asked for.
    with pytest.raises(SystemExit) as exit_:
        run_cli(*new_user(admin_email=email), password=[password])
    assert exit_.value.code == message
    assert "new@example.com" not in durable_emails(session)


def test_mismatched_new_passwords_create_nothing(session, run_cli, admin):
    with pytest.raises(SystemExit, match="do not match"):
        run_cli(*new_user(), password=[PASSWORD, "one-long-password", "another-long-password"])
    assert durable_emails(session) == {ADMIN}


def test_bootstrap_creates_only_the_first_administrator(session, run_cli):
    run_cli(*FIRST, ADMIN)
    (event,) = created_audits(session)
    assert event.actor_user_id is None
    assert event.details == {"role": "administrator", "bootstrap": True}
    with pytest.raises(SystemExit, match="An administrator already exists"):
        run_cli(*FIRST, "second@example.com")
    assert durable_emails(session) == {ADMIN}
    assert len(created_audits(session)) == 1


def test_bootstrap_is_refused_even_if_the_administrator_is_inactive(session, run_cli, make_user):
    make_user(RoleName.ADMINISTRATOR, email="gone@example.com", is_active=False)
    with pytest.raises(SystemExit, match="An administrator already exists"):
        run_cli(*FIRST, ADMIN)
    assert durable_emails(session) == {"gone@example.com"}


@pytest.mark.parametrize("role", [role.value for role in RoleName if role != "administrator"])
def test_bootstrap_creates_no_other_role(session, run_cli, role):
    args = [role if arg == "administrator" else arg for arg in FIRST]
    with pytest.raises(SystemExit, match="only create an administrator"):
        run_cli(*args, "new@example.com", password=None)
    assert durable_emails(session) == set()


@pytest.mark.parametrize("authority", [(), ("--bootstrap", "--admin-email", ADMIN)])
def test_exactly_one_authority_is_required(run_cli, authority):
    args = ("create-user", "--name", "N", "--role", "administrator", "--email", "n@example.com")
    with pytest.raises(SystemExit) as exit_:
        run_cli(*args, *authority, password=None)
    assert exit_.value.code == 2


def test_two_simultaneous_bootstraps_create_one_administrator(engine, monkeypatch):
    # Real commits on separate connections. Both are released towards the lock at
    # once, and the check waits, so without the lock both would see no administrator.
    start = threading.Barrier(2, timeout=10)
    lock, exists = user_repository.lock_administrator_role, user_repository.administrator_exists

    def lock_together(session):
        start.wait()
        lock(session)

    def check_slowly(session):
        found = exists(session)
        threading.Event().wait(0.3)
        return found

    monkeypatch.setattr(user_repository, "lock_administrator_role", lock_together)
    monkeypatch.setattr(user_repository, "administrator_exists", check_slowly)
    results = []

    def bootstrap(n):
        with Session(engine) as session:
            try:
                user = create_first_administrator(
                    session,
                    email=f"admin{n}@example.com",
                    full_name="First",
                    password=VALID["password"],
                )
                results.append(user.email)
            except UserProvisioningError as exc:
                results.append(str(exc))

    try:
        threads = [threading.Thread(target=bootstrap, args=(n,)) for n in (1, 2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        with Session(engine) as session:
            (email,) = session.scalars(select(User.email))
        assert sorted(results) == sorted([email, "An administrator already exists"])
    finally:
        # `engine` has already made certain that this is the test database.
        with engine.begin() as connection:
            connection.execute(text("TRUNCATE users CASCADE"))


def test_no_api_route_can_create_users_or_grant_roles(client):
    paths = client.get("/openapi.json").json()["paths"]
    writes = {(m, p) for p, ops in paths.items() for m in ops if m != "get"}
    assert writes == {
        ("post", "/api/v1/auth/login"),
        ("post", "/api/v1/auth/session"),
        ("delete", "/api/v1/auth/session"),
        ("post", "/api/v1/cases"),
        ("put", "/api/v1/cases/{case_id}/assignment"),
        ("post", "/api/v1/cases/{case_id}/claim"),
        ("post", "/api/v1/cases/{case_id}/status"),
        ("post", "/api/v1/cases/{case_id}/escalate"),
        ("post", "/api/v1/cases/{case_id}/confirm-closure"),
        ("post", "/api/v1/cases/{case_id}/reopen"),
        ("patch", "/api/v1/cases/{case_id}"),
        ("post", "/api/v1/cases/{case_id}/replies"),
        ("post", "/api/v1/cases/{case_id}/internal-notes"),
        ("post", "/api/v1/cases/{case_id}/approvals"),
        ("post", "/api/v1/cases/{case_id}/drafts"),
        ("post", "/api/v1/cases/{case_id}/drafts/{draft_id}/classification/accept"),
        ("post", "/api/v1/cases/{case_id}/drafts/{draft_id}/classification/reject"),
        ("post", "/api/v1/cases/{case_id}/drafts/{draft_id}/reply/preview"),
        ("post", "/api/v1/cases/{case_id}/drafts/{draft_id}/reply/accept"),
        ("post", "/api/v1/cases/{case_id}/drafts/{draft_id}/reply/reject"),
        ("post", "/api/v1/cases/{case_id}/refund-runs"),
        ("post", "/api/v1/cases/{case_id}/refund-runs/{run_id}/stop"),
        ("post", "/api/v1/approvals/{approval_id}/cancel"),
        ("post", "/api/v1/approvals/{approval_id}/approve"),
        ("post", "/api/v1/approvals/{approval_id}/reject"),
        ("post", "/api/v1/documents"),
        ("post", "/api/v1/documents/{document_id}/remove"),
        ("put", "/api/v1/documents/{document_id}/readers"),
        ("post", "/api/v1/knowledge/search"),
        ("post", "/api/v1/documents/{document_id}/versions"),
        ("post", "/api/v1/documents/{document_id}/versions/{number}/approve"),
        ("post", "/api/v1/documents/{document_id}/versions/{number}/discard"),
        ("post", "/api/v1/documents/{document_id}/versions/{number}/retry"),
    }
