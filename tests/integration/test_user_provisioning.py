import pytest
from sqlalchemy import select

from app.models import AuditEvent, Customer, RoleName, User
from app.services.users import UserProvisioningError, create_user

VALID = {
    "email": "New@Example.com",
    "full_name": "New User",
    "password": "long-enough-password",
    "role": RoleName.MANAGER,
}


def test_create_staff_user(session):
    user = create_user(session, **VALID)
    assert user.email == "new@example.com"
    assert user.role_names == {RoleName.MANAGER}
    event = session.scalars(select(AuditEvent)).one()
    assert (event.action, event.details) == ("user.created", {"role": "manager"})


def test_create_customer_user_links_the_customer(session):
    customer = Customer(name="C", email="c@example.com")
    session.add(customer)
    session.commit()
    args = VALID | {"role": RoleName.CUSTOMER, "customer_id": customer.id}
    user = create_user(session, **args)
    assert customer.user_id == user.id
    with pytest.raises(UserProvisioningError, match="already linked"):
        create_user(session, **(args | {"email": "second@example.com"}))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"password": "short"}, "at least 12"),
        ({"role": RoleName.CUSTOMER}, "customer ID is required"),
        ({"email": "TAKEN@example.com"}, "already registered"),
    ],
)
def test_invalid_requests_create_nothing(session, make_user, change, message):
    make_user(email="taken@example.com")
    with pytest.raises(UserProvisioningError, match=message):
        create_user(session, **(VALID | change))
    assert len(session.scalars(select(User)).all()) == 1


def test_no_api_route_can_create_users_or_grant_roles(client):
    paths = client.get("/openapi.json").json()["paths"]
    writes = {(m, p) for p, ops in paths.items() for m in ops if m != "get"}
    assert writes == {
        ("post", "/api/v1/auth/login"),
        ("post", "/api/v1/cases"),
        ("put", "/api/v1/cases/{case_id}/assignment"),
        ("post", "/api/v1/cases/{case_id}/claim"),
    }
