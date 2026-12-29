from collections.abc import Collection, Sequence
from uuid import UUID

from sqlalchemy import func, literal, select
from sqlalchemy.orm import Session, selectinload

from app.models import Customer, Role, RoleName, User, UserRole


def get_by_id(session: Session, user_id: UUID) -> User | None:
    return session.get(User, user_id)


def list_by_ids(session: Session, user_ids: Collection[UUID]) -> Sequence[User]:
    query = select(User).where(User.id.in_(user_ids)).options(selectinload(User.roles))
    return session.scalars(query.order_by(User.id)).all()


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


def names_in(session: Session, text: str) -> set[str]:
    """The names of our users and customers that appear in this text."""
    lowered = func.lower(literal(text))
    names: set[str] = set()
    for column in (User.full_name, Customer.name):
        query = select(column).where(func.strpos(lowered, func.lower(func.btrim(column))) > 0)
        names |= set(session.scalars(query.distinct()))
    return {name for name in names if name.strip()}
