from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Role, RoleName, User


def get_by_id(session: Session, user_id: UUID) -> User | None:
    return session.get(User, user_id)


def get_by_email(session: Session, email: str) -> User | None:
    return session.scalar(select(User).where(User.email == email.lower()))


def get_role(session: Session, name: RoleName) -> Role:
    return session.scalars(select(Role).where(Role.name == name)).one()
