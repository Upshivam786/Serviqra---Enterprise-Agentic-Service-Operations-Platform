from uuid import UUID

from pydantic import BaseModel

from app.models import RoleName, User


class UserResponse(BaseModel):
    id: UUID
    email: str
    full_name: str
    roles: list[RoleName]

    @classmethod
    def from_user(cls, user: User) -> "UserResponse":
        return cls(
            id=user.id,
            email=user.email,
            full_name=user.full_name,
            roles=sorted(user.role_names),
        )
