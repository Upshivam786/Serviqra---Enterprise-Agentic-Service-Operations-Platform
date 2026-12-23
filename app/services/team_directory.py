"""Looking up active teams and the agents who can be assigned their cases (FR-006).

Read-only. Teams are changed only through the operator CLI (support_teams.py).
"""

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.orm import Session

from app.models import SupportTeam
from app.repositories import support_teams as team_repository
from app.services import audit, case_policy
from app.services.case_policy import CallerContext
from app.services.errors import TeamNotFoundError


@dataclass(frozen=True)
class TeamPage:
    teams: Sequence[SupportTeam]
    total: int  # of the teams this caller may look up


@dataclass(frozen=True)
class AssignableAgent:
    id: UUID
    full_name: str


@dataclass(frozen=True)
class AgentPage:
    agents: Sequence[AssignableAgent]
    total: int


def list_teams(session: Session, caller: CallerContext, limit: int, offset: int) -> TeamPage:
    denial = case_policy.deny_team_directory(caller)
    if denial:
        raise denial
    teams, total = team_repository.list_active(
        session, case_policy.directory_team_ids(caller), limit, offset
    )
    _record_read(
        session,
        caller,
        "support_team.listed",
        {"limit": limit, "offset": offset, "team_ids": [str(team.id) for team in teams]},
    )
    return TeamPage(teams=teams, total=total)


def list_agents(
    session: Session, caller: CallerContext, team_id: UUID, limit: int, offset: int
) -> AgentPage:
    """The team's agents a case can be assigned to now.

    A missing, inactive or other agents' team all give the same error.
    """
    denial = case_policy.deny_team_directory(caller)
    if denial:
        raise denial
    allowed = case_policy.directory_team_ids(caller)
    found = (allowed is None or team_id in allowed) and team_repository.is_active(session, team_id)
    agents: list[AssignableAgent] = []
    total = 0
    if found:
        rows, total = team_repository.list_assignable(session, team_id, limit, offset)
        agents = [AssignableAgent(id=user_id, full_name=name) for user_id, name in rows]
    _record_read(
        session,
        caller,
        "support_team.agents_listed",
        {
            "found": found,
            "limit": limit,
            "offset": offset,
            "user_ids": [str(agent.id) for agent in agents],
        },
        entity_id=team_id,
    )
    if not found:
        raise TeamNotFoundError
    return AgentPage(agents=agents, total=total)


def _record_read(
    session: Session,
    caller: CallerContext,
    action: str,
    details: dict,
    entity_id: UUID | None = None,
) -> None:
    if not case_policy.read_requires_audit(caller):
        return
    # Committed before returning: if this fails, nothing is released.
    audit.record(
        session,
        action=action,
        entity_type="support_team",
        entity_id=entity_id,
        actor_user_id=caller.user_id,
        details=details,
    )
    session.commit()
