"""The only way to turn an authenticated user into a CallerContext.

Case services, and later order services, take a CallerContext rather than a
User, so the customer-plus-staff refusal (R3) here cannot be skipped. It runs
before anything about cases or orders is read.
"""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import RoleName, SupportTeam, SupportTeamMember, User
from app.repositories import customers as customer_repository
from app.services import case_policy
from app.services.case_policy import CallerContext
from app.services.errors import CasePermissionError, PermissionDeniedError, RoleConflictError


def build_caller_context(session: Session, user: User) -> CallerContext:
    roles = frozenset(user.role_names)
    if case_policy.has_role_conflict(roles):
        raise RoleConflictError
    if not user.is_active:
        # Authentication already refuses inactive users; this guards other entry points.
        raise CasePermissionError

    is_customer = RoleName.CUSTOMER in roles
    customer_id = None
    if is_customer:
        customer = customer_repository.get_by_user_id(session, user.id)
        customer_id = customer.id if customer else None

    staff_roles = roles & case_policy.STAFF_ROLES
    team_ids: frozenset = frozenset()
    active_team_ids: frozenset = frozenset()
    if RoleName.SUPPORT_AGENT in staff_roles:
        memberships = session.execute(
            select(SupportTeamMember.team_id, SupportTeam.is_active)
            .join(SupportTeam, SupportTeam.id == SupportTeamMember.team_id)
            .where(SupportTeamMember.user_id == user.id)
        ).all()
        team_ids = frozenset(team_id for team_id, _ in memberships)
        active_team_ids = frozenset(team_id for team_id, active in memberships if active)

    return CallerContext(
        user_id=user.id,
        is_customer=is_customer,
        customer_id=customer_id,
        staff_roles=staff_roles,
        team_ids=team_ids,
        active_team_ids=active_team_ids,
    )


def reload_caller_context(session: Session, caller: CallerContext) -> CallerContext | None:
    """The same caller as they are now, or None if they may no longer use cases at all.

    For operations that waited for a lock, during which roles can change.
    """
    return load_caller_context(session, caller.user_id)


def load_caller_context(session: Session, user_id: UUID) -> CallerContext | None:
    """A user as they are now, or None if they may not use cases."""
    user = session.get(User, user_id)
    if user is None:
        return None
    session.refresh(user, ["is_active", "roles"])
    try:
        return build_caller_context(session, user)
    except PermissionDeniedError:
        return None
