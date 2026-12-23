"""User provisioning. Reached only through the operator CLI, never the API."""

from uuid import UUID

from sqlalchemy.orm import Session

from app.models import RoleName, User
from app.repositories import customers as customer_repository
from app.repositories import users as user_repository
from app.security.passwords import hash_password
from app.services import audit

MIN_PASSWORD_LENGTH = 12


class UserProvisioningError(Exception):
    """The user cannot be created as requested."""


def create_first_administrator(
    session: Session, *, email: str, full_name: str, password: str
) -> User:
    """The one way to create a user without an administrator (U4)."""
    # Simultaneous runs queue here; the later one then sees the first administrator.
    user_repository.lock_administrator_role(session)
    if user_repository.administrator_exists(session):
        raise UserProvisioningError("An administrator already exists")
    return _create_user(
        session,
        created_by=None,
        email=email,
        full_name=full_name,
        password=password,
        role=RoleName.ADMINISTRATOR,
    )


def create_user(
    session: Session,
    administrator: User,
    *,
    email: str,
    full_name: str,
    password: str,
    role: RoleName,
    customer_id: UUID | None = None,
) -> User:
    return _create_user(
        session,
        created_by=administrator,
        email=email,
        full_name=full_name,
        password=password,
        role=role,
        customer_id=customer_id,
    )


def _create_user(
    session: Session,
    *,
    created_by: User | None,
    email: str,
    full_name: str,
    password: str,
    role: RoleName,
    customer_id: UUID | None = None,
) -> User:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise UserProvisioningError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters")
    if (role is RoleName.CUSTOMER) != (customer_id is not None):
        raise UserProvisioningError(
            "A customer ID is required for, and only for, the customer role"
        )
    if user_repository.get_by_email(session, email):
        raise UserProvisioningError("Email is already registered")

    user = User(
        email=email.lower(),
        full_name=full_name,
        password_hash=hash_password(password),
        roles=[user_repository.get_role(session, role)],
    )
    session.add(user)
    session.flush()

    if customer_id is not None:
        customer = customer_repository.get_by_id(session, customer_id)
        if customer is None:
            raise UserProvisioningError("Customer does not exist")
        if customer.user_id is not None:
            raise UserProvisioningError("Customer is already linked to a user")
        customer.user_id = user.id

    audit.record(
        session,
        action="user.created",
        entity_type="user",
        entity_id=user.id,
        actor_user_id=created_by.id if created_by else None,
        details={"role": role.value, "bootstrap": created_by is None},
    )
    session.commit()
    return user
