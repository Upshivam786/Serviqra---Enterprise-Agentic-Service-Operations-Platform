from uuid import UUID

from sqlalchemy import CheckConstraint, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UuidPk


class Customer(TimestampMixin, Base):
    """A customer record, optionally linked to the login that owns it."""

    __tablename__ = "customers"
    __table_args__ = (CheckConstraint("email = lower(email)", name="email_lowercase"),)

    id: Mapped[UuidPk]
    user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), unique=True
    )
    name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str] = mapped_column(String(320), unique=True)
    # Invented, set only by the commands `seed` and `sample-cases`.
    # Nobody else's cases go to a model.
    is_sample: Mapped[bool] = mapped_column(default=False, server_default="false")

    orders: Mapped[list["Order"]] = relationship(  # noqa: F821
        back_populates="customer", passive_deletes="all"
    )
