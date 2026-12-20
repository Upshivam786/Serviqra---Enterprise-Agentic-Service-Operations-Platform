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


def create_user(
    session: Session,
    *,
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
        details={"role": role.value},
    )
    session.commit()
    return user
