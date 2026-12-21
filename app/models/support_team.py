from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, ForeignKey, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UuidPk


class SupportTeam(TimestampMixin, Base):
    """A group of support agents that cases can be routed to (FR-006).

    Teams are deactivated rather than deleted, so case history keeps its team.
    """

    __tablename__ = "support_teams"
    __table_args__ = (
        CheckConstraint("name ~ '^[^[:space:]]([^[:cntrl:]]*[^[:space:]])?$'", name="name_trimmed"),
    )

    id: Mapped[UuidPk]
    name: Mapped[str] = mapped_column(String(100), unique=True)
    description: Mapped[str | None] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(default=True, server_default="true")


class SupportTeamMember(Base):
    """Membership of a user in a support team.

    Only support agents may be members; that rule lives in the service layer,
    because roles are rows, not columns.
    """

    __tablename__ = "support_team_members"

    team_id: Mapped[UUID] = mapped_column(
        ForeignKey("support_teams.id", ondelete="RESTRICT"), primary_key=True
    )
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), primary_key=True, index=True
    )
    added_at: Mapped[datetime] = mapped_column(server_default=func.now())
    # NULL means the system acted, e.g. the operator CLI.
    added_by_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )
