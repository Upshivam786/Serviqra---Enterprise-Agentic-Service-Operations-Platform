"""What is remembered of closed cases (Phase 6 design, section 9). Nothing is written yet."""

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import CheckConstraint, ForeignKey, Index, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, UuidPk, checked_enum
from app.models.case import MAX_TEXT_LENGTH, CaseCategory


class RefundOutcome(StrEnum):
    MADE = "made"
    REJECTED = "rejected"


class CaseMemory(Base):
    """One entry for each closed case. Code writes it, never a model."""

    __tablename__ = "case_memory"
    __table_args__ = (
        CheckConstraint(
            f"solution ~ '[^[:space:]]' AND char_length(solution) <= {MAX_TEXT_LENGTH}",
            name="solution_length",
        ),
        Index(None, "customer_id", "closed_at"),
    )

    id: Mapped[UuidPk]
    case_id: Mapped[UUID] = mapped_column(ForeignKey("cases.id", ondelete="RESTRICT"), unique=True)
    customer_id: Mapped[UUID] = mapped_column(ForeignKey("customers.id", ondelete="RESTRICT"))
    category: Mapped[CaseCategory] = mapped_column(checked_enum(CaseCategory, "category"))
    refund: Mapped[RefundOutcome | None] = mapped_column(checked_enum(RefundOutcome, "refund"))
    # As staff wrote it for the customer. It can hold names and contact details, which
    # must be taken out before a model gets it (D112).
    solution: Mapped[str] = mapped_column(Text)
    closed_at: Mapped[datetime]
