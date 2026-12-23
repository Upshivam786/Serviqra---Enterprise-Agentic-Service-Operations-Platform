"""Support team administration. Reached only through the operator CLI (D9), never the API."""

from sqlalchemy.orm import Session

from app.models import RoleName, SupportTeam, SupportTeamMember, User
from app.repositories import support_teams as team_repository
from app.repositories import users as user_repository
from app.services import audit
from app.services.auth import authenticate
from app.services.case_policy import has_role_conflict

MAX_NAME_LENGTH = 100
MAX_DESCRIPTION_LENGTH = 255


class TeamAdministrationError(Exception):
    """The team or its members cannot be changed as requested."""


def authenticate_administrator(session: Session, email: str, password: str) -> User:
    """Changes need a password-verified, active administrator (U4)."""
    user = authenticate(session, email, password)
    if RoleName.ADMINISTRATOR not in user.role_names:
        raise TeamAdministrationError("Only an administrator can change support teams")
    return user


def _get_team(session: Session, name: str) -> SupportTeam:
    team = team_repository.get_by_name(session, name.strip())
    if team is None:
        raise TeamAdministrationError("Support team does not exist")
    return team


def _get_user(session: Session, email: str) -> User:
    user = user_repository.get_by_email(session, email)
    if user is None:
        raise TeamAdministrationError("User does not exist")
    return user


def create_team(
    session: Session, administrator: User, *, name: str, description: str | None = None
) -> SupportTeam:
    name = name.strip()
    description = (description or "").strip() or None
    if not name or len(name) > MAX_NAME_LENGTH or not name.isprintable():
        raise TeamAdministrationError(
            f"Team name must be 1 to {MAX_NAME_LENGTH} printable characters"
        )
    if description and (len(description) > MAX_DESCRIPTION_LENGTH or not description.isprintable()):
        raise TeamAdministrationError(
            f"Description must be at most {MAX_DESCRIPTION_LENGTH} printable characters"
        )
    if team_repository.get_by_name(session, name):
        raise TeamAdministrationError("Team name is already in use")
    team = SupportTeam(name=name, description=description)
    session.add(team)
    session.flush()
    audit.record(
        session,
        action="support_team.created",
        entity_type="support_team",
        entity_id=team.id,
        actor_user_id=administrator.id,
        details={"name": name},
    )
    session.commit()
    return team


def add_member(session: Session, administrator: User, *, team_name: str, email: str) -> User:
    team, user = _get_team(session, team_name), _get_user(session, email)
    team_repository.lock_team(session, team.id)
    if team_repository.lock_membership(session, team.id, user.id):
        raise TeamAdministrationError("User is already a member of this team")
    active = team_repository.lock_user(session, user.id)
    roles = team_repository.role_names(session, user.id)
    if not active or RoleName.SUPPORT_AGENT not in roles or has_role_conflict(roles):
        raise TeamAdministrationError("Only active support agents can be team members")
    session.add(
        SupportTeamMember(team_id=team.id, user_id=user.id, added_by_user_id=administrator.id)
    )
    _record_member_change(session, administrator, "support_team.member_added", team, user)
    session.commit()
    return user


def remove_member(session: Session, administrator: User, *, team_name: str, email: str) -> User:
    team, user = _get_team(session, team_name), _get_user(session, email)
    team_repository.lock_team(session, team.id)
    # Waits for assignments being made to this member, so the count below sees them.
    if not team_repository.lock_membership(session, team.id, user.id, for_removal=True):
        raise TeamAdministrationError("User is not a member of this team")
    unclosed = team_repository.count_unclosed_cases(session, team.id, user.id)
    if unclosed:
        raise TeamAdministrationError(
            f"User still has {unclosed} unclosed case(s) in this team; reassign them first"
        )
    session.delete(session.get_one(SupportTeamMember, (team.id, user.id)))
    _record_member_change(session, administrator, "support_team.member_removed", team, user)
    session.commit()
    return user


def _record_member_change(
    session: Session, administrator: User, action: str, team: SupportTeam, user: User
) -> None:
    audit.record(
        session,
        action=action,
        entity_type="support_team",
        entity_id=team.id,
        actor_user_id=administrator.id,
        details={"user_id": str(user.id)},
    )
