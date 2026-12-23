from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Role, RoleName, User, UserRole


def get_by_id(session: Session, user_id: UUID) -> User | None:
    return session.get(User, user_id)


def get_by_email(session: Session, email: str) -> User | None:
    return session.scalar(select(User).where(User.email == email.lower()))


def get_role(session: Session, name: RoleName) -> Role:
    return session.scalars(select(Role).where(Role.name == name)).one()


def lock_administrator_role(session: Session) -> None:
    """Hold back every other new administrator until this transaction ends.

    Granting a role takes a share lock on its row, which this lock excludes.
    """
    session.execute(select(Role.id).where(Role.name == RoleName.ADMINISTRATOR).with_for_update())


def administrator_exists(session: Session) -> bool:
    """Whether anyone holds the administrator role, active or not."""
    query = (
        select(UserRole.user_id)
        .join(Role, Role.id == UserRole.role_id)
        .where(Role.name == RoleName.ADMINISTRATOR)
        .limit(1)
    )
    return session.scalar(query) is not None
