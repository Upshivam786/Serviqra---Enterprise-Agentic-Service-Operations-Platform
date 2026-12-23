"""Support team queries.

`lock_*` functions lock the row until the transaction ends, so what they
report stays true until then. Every transaction takes them in the same order,
which prevents deadlocks: team, membership, user, and the case last.
"""

from collections.abc import Collection, Sequence
from uuid import UUID

from sqlalchemy import ColumnElement, Row, exists, func, select, text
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


def list_active(
    session: Session, team_ids: Collection[UUID] | None, limit: int, offset: int
) -> tuple[Sequence[SupportTeam], int]:
    """One page of the active teams, and their total: of these IDs, or all if None."""
    where = [SupportTeam.is_active]
    if team_ids is not None:
        where.append(SupportTeam.id.in_(team_ids))
    teams = session.scalars(
        select(SupportTeam)
        .where(*where)
        .order_by(SupportTeam.name, SupportTeam.id)
        .limit(limit)
        .offset(offset)
    ).all()
    total = session.scalar(select(func.count()).select_from(SupportTeam).where(*where))
    return teams, total or 0


def is_active(session: Session, team_id: UUID) -> bool:
    return bool(session.scalar(select(SupportTeam.is_active).where(SupportTeam.id == team_id)))


def list_assignable(
    session: Session, team_id: UUID, limit: int, offset: int
) -> tuple[Sequence[Row[tuple[UUID, str]]], int]:
    """One page of the team's members who can be assigned cases, as (id, name), and the total.

    Must admit exactly the members case_policy.deny_eligibility admits (tested).
    """

    def has_role(role: RoleName) -> ColumnElement[bool]:
        return exists().where(
            UserRole.user_id == User.id, UserRole.role_id == Role.id, Role.name == role
        )

    where = (
        SupportTeamMember.team_id == team_id,
        User.is_active,
        has_role(RoleName.SUPPORT_AGENT),
        ~has_role(RoleName.CUSTOMER),  # R3
    )
    members = select(User.id, User.full_name).join(
        SupportTeamMember, SupportTeamMember.user_id == User.id
    )
    agents = session.execute(
        members.where(*where).order_by(User.full_name, User.id).limit(limit).offset(offset)
    ).all()
    total = session.scalar(select(func.count()).select_from(members.where(*where).subquery()))
    return agents, total or 0
