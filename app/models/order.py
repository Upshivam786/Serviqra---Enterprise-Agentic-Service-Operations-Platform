from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID

from sqlalchemy import CheckConstraint, ForeignKey, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UuidPk, checked_enum
from app.models.customer import Customer


class OrderStatus(StrEnum):
    PROCESSING = "processing"
    IN_TRANSIT = "in_transit"
    DELAYED = "delayed"
    DELIVERED = "delivered"
    LOST_IN_TRANSIT = "lost_in_transit"
    CANCELLED = "cancelled"


class Order(TimestampMixin, Base):
    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint("amount >= 0", name="amount_non_negative"),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="currency_format"),
        CheckConstraint(
            "(status = 'delivered') = (delivered_at IS NOT NULL)",
            name="delivered_at_matches_status",
        ),
        # Target of the cases (order_id, customer_id) foreign key.
        UniqueConstraint("id", "customer_id"),
    )

    id: Mapped[UuidPk]
    order_number: Mapped[str] = mapped_column(String(32), unique=True)
    customer_id: Mapped[UUID] = mapped_column(
        ForeignKey("customers.id", ondelete="RESTRICT"), index=True
    )
    status: Mapped[OrderStatus] = mapped_column(checked_enum(OrderStatus, "status"), index=True)
    category: Mapped[str] = mapped_column(String(100))
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    # ISO 4217 code. No default, so every order states its currency.
    currency: Mapped[str] = mapped_column(String(3))
    delivered_at: Mapped[datetime | None]
    refunded: Mapped[bool] = mapped_column(default=False, server_default="false")

    customer: Mapped[Customer] = relationship(back_populates="orders")
