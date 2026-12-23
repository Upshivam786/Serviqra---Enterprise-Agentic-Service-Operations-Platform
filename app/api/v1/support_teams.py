"""Read-only team directory, for assigning cases. Teams are changed through the CLI."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query

from app.api.v1.pagination import PageOffset
from app.schemas.error import error_responses
from app.schemas.support_team import (
    AssignableAgentListResponse,
    AssignableAgentResponse,
    TeamListResponse,
    TeamResponse,
)
from app.security.dependencies import CurrentCaller, SessionDep
from app.services import team_directory
from app.services.errors import CasePermissionError, RoleConflictError, TeamNotFoundError

router = APIRouter(prefix="/support-teams", tags=["support teams"])

PageLimit = Annotated[int, Query(ge=1, le=100)]


@router.get("", responses=error_responses(CasePermissionError, RoleConflictError))
def list_teams(
    caller: CurrentCaller, session: SessionDep, limit: PageLimit = 50, offset: PageOffset = 0
) -> TeamListResponse:
    """Active teams: every one for managers, administrators and auditors; an agent's own."""
    page = team_directory.list_teams(session, caller, limit, offset)
    return TeamListResponse(
        items=[TeamResponse.model_validate(team) for team in page.teams], total=page.total
    )


@router.get(
    "/{team_id}/agents",
    responses=error_responses(CasePermissionError, RoleConflictError, TeamNotFoundError),
)
def list_agents(
    team_id: UUID,
    caller: CurrentCaller,
    session: SessionDep,
    limit: PageLimit = 50,
    offset: PageOffset = 0,
) -> AssignableAgentListResponse:
    """The agents of an active team who can be assigned a case now."""
    page = team_directory.list_agents(session, caller, team_id, limit, offset)
    return AssignableAgentListResponse(
        items=[AssignableAgentResponse.model_validate(agent) for agent in page.agents],
        total=page.total,
    )
