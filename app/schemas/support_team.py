"""What staff need to assign a case, and nothing else about teams or people."""

from uuid import UUID

from pydantic import BaseModel, ConfigDict


class TeamResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str


class TeamListResponse(BaseModel):
    items: list[TeamResponse]
    total: int


class AssignableAgentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    full_name: str


class AssignableAgentListResponse(BaseModel):
    items: list[AssignableAgentResponse]
    total: int
