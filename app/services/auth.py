import logging

from sqlalchemy.orm import Session

from app.models import RoleName, User
from app.repositories import users as user_repository
from app.security.passwords import dummy_hash, hash_password, needs_rehash, verify_password
from app.services import audit

logger = logging.getLogger(__name__)


class InvalidCredentialsError(Exception):
    """Login failed. Deliberately does not say why."""


class NotAnAdministratorError(Exception):
    """The login is valid, but not an administrator's."""


def authenticate(session: Session, email: str, password: str) -> User:
    user = user_repository.get_by_email(session, email)
    password_ok = verify_password(password, user.password_hash if user else dummy_hash())

    if user is None:
        logger.warning("login failed", extra={"reason": "unknown_email"})
        raise InvalidCredentialsError
    if not password_ok or not user.is_active:
        reason = "inactive_user" if password_ok else "wrong_password"
        audit.record(
            session,
            action="auth.login_failed",
            entity_type="user",
            entity_id=user.id,
            details={"reason": reason},
        )
        session.commit()
        logger.warning("login failed", extra={"reason": reason, "user_id": user.id})
        raise InvalidCredentialsError

    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
    audit.record(
        session,
        action="auth.login_succeeded",
        entity_type="user",
        entity_id=user.id,
        actor_user_id=user.id,
    )
    session.commit()
    return user


def authenticate_administrator(session: Session, email: str, password: str) -> User:
    """CLI changes need a password-verified, active administrator (U4)."""
    user = authenticate(session, email, password)
    if RoleName.ADMINISTRATOR not in user.role_names:
        raise NotAnAdministratorError
    return user
