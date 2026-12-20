from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import CheckConstraint, ForeignKey, String, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UuidPk, checked_enum


class RoleName(StrEnum):
    CUSTOMER = "customer"
    SUPPORT_AGENT = "support_agent"
    MANAGER = "manager"
    ADMINISTRATOR = "administrator"
    AUDITOR = "auditor"


class UserRole(Base):
    __tablename__ = "user_roles"

    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    role_id: Mapped[UUID] = mapped_column(
        ForeignKey("roles.id", ondelete="RESTRICT"), primary_key=True, index=True
    )
    assigned_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Role(Base):
    """Reference data, inserted by the initial migration."""

    __tablename__ = "roles"

    id: Mapped[UuidPk]
    name: Mapped[RoleName] = mapped_column(checked_enum(RoleName, "name"), unique=True)
    description: Mapped[str] = mapped_column(String(255))


class User(TimestampMixin, Base):
    __tablename__ = "users"
    __table_args__ = (
        # With the unique constraint, this makes uniqueness case-insensitive.
        CheckConstraint("email = lower(email)", name="email_lowercase"),
        # Defence in depth: a plaintext password cannot be stored by mistake.
        CheckConstraint("password_hash LIKE '$argon2id$%'", name="password_hash_argon2id"),
    )

    id: Mapped[UuidPk]
    email: Mapped[str] = mapped_column(String(320), unique=True)
    full_name: Mapped[str] = mapped_column(String(200))
    password_hash: Mapped[str] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(default=True, server_default="true")

    roles: Mapped[list[Role]] = relationship(secondary="user_roles", lazy="selectin")

    @property
    def role_names(self) -> set[RoleName]:
        return {role.name for role in self.roles}
