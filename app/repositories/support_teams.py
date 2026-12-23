"""Support team queries.

`lock_*` functions lock the row until the transaction ends, so what they
report stays true until then. Every transaction takes them in the same order,
which prevents deadlocks: team, membership, user, and the case last.
"""

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.models import Case, CaseStatus, Role, RoleName, SupportTeam, SupportTeamMember, User
from app.models.user import UserRole


def set_lock_timeout(session: Session, milliseconds: int) -> None:
    """For the current transaction only."""
    session.execute(
        text("SELECT set_config('lock_timeout', :timeout, true)"), {"timeout": f"{milliseconds}ms"}
    )


def get_by_name(session: Session, name: str) -> SupportTeam | None:
    return session.scalar(select(SupportTeam).where(SupportTeam.name == name))


def list_with_members(session: Session) -> Sequence[tuple[SupportTeam, User | None]]:
    """Each team with each of its members; a team without members appears once."""
    rows = session.execute(
        select(SupportTeam, User)
        .outerjoin(SupportTeamMember, SupportTeamMember.team_id == SupportTeam.id)
        .outerjoin(User, User.id == SupportTeamMember.user_id)
        .order_by(SupportTeam.name, User.email)
    )
    return [(team, user) for team, user in rows]


def lock_team(session: Session, team_id: UUID) -> bool | None:
    """Whether the team is active, or None if it does not exist."""
    return session.scalar(
        select(SupportTeam.is_active).where(SupportTeam.id == team_id).with_for_update(read=True)
    )


def lock_membership(
    session: Session, team_id: UUID, user_id: UUID, *, for_removal: bool = False
) -> bool:
    """Whether the user is a member of the team."""
    query = select(SupportTeamMember.user_id).where(
        SupportTeamMember.team_id == team_id, SupportTeamMember.user_id == user_id
    )
    return session.scalar(query.with_for_update(read=not for_removal)) is not None


def lock_user(session: Session, user_id: UUID) -> bool:
    """Whether the user exists and is active."""
    return bool(
        session.scalar(select(User.is_active).where(User.id == user_id).with_for_update(read=True))
    )


def role_names(session: Session, user_id: UUID) -> set[RoleName]:
    return set(
        session.scalars(
            select(Role.name)
            .join(UserRole, UserRole.role_id == Role.id)
            .where(UserRole.user_id == user_id)
        )
    )


def count_unclosed_cases(session: Session, team_id: UUID, user_id: UUID) -> int:
    """The team's cases assigned to the user that are not closed."""
    return session.scalars(
        select(func.count())
        .select_from(Case)
        .where(
            Case.team_id == team_id,
            Case.assigned_to_user_id == user_id,
            Case.status != CaseStatus.CLOSED,
        )
    ).one()
