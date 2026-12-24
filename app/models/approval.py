"""Requests to run a sensitive action, which a manager must approve first (FR-031 to FR-039).

What a request asks for is fixed when it is made. A database trigger (migration
0004) refuses any later change to it, allows only the approved state changes,
and refuses deletion.
"""

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import UUID

from sqlalchemy import CheckConstraint, ForeignKey, Index, Numeric, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UuidPk, checked_enum
from app.models.case import MAX_REASON_LENGTH


class ApprovalAction(StrEnum):
    CREATE_REFUND_REQUEST = "create_refund_request"


class RefundReason(StrEnum):
    NOT_DELIVERED = "not_delivered"
    RETURN = "return"
    DAMAGED_OR_INCORRECT = "damaged_or_incorrect"


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    EXECUTING = "executing"
    EXECUTED = "executed"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    FAILED = "failed"


class ApprovalRequest(TimestampMixin, Base):
    __tablename__ = "approval_requests"
    __table_args__ = (
        CheckConstraint("action_type = 'create_refund_request'", name="action_type"),
        # The whole payload, so an amount or anything else cannot be slipped in.
        CheckConstraint(
            """action_payload IN ('{"reason_code": "not_delivered"}'::jsonb, """
            """'{"reason_code": "return"}'::jsonb, """
            """'{"reason_code": "damaged_or_incorrect"}'::jsonb)""",
            name="action_payload",
        ),
        CheckConstraint(
            f"reason ~ '[^[:space:]]' AND char_length(reason) <= {MAX_REASON_LENGTH}",
            name="reason_length",
        ),
        CheckConstraint("amount > 0", name="amount_positive"),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="currency_format"),
        CheckConstraint(
            "created_at < overdue_after AND overdue_after < expires_at", name="deadlines_ordered"
        ),
        # FR-034: a decision always has a decision-maker and a timestamp. A
        # request can expire before or after a decision.
        CheckConstraint(
            "CASE WHEN status IN ('pending', 'cancelled') "
            "THEN decided_by_user_id IS NULL AND decided_at IS NULL "
            "WHEN status = 'expired' "
            "THEN (decided_by_user_id IS NULL) = (decided_at IS NULL) "
            "ELSE decided_by_user_id IS NOT NULL AND decided_at IS NOT NULL END",
            name="decision_complete",
        ),
        CheckConstraint("decided_by_user_id <> requested_by_user_id", name="no_self_approval"),
        CheckConstraint(
            "decision_note IS NULL OR (decided_at IS NOT NULL "
            "AND decision_note ~ '[^[:space:]]' "
            f"AND char_length(decision_note) <= {MAX_REASON_LENGTH})",
            name="decision_note_length",
        ),
        # A rejection is always explained, and so is approving a late request.
        CheckConstraint(
            "decision_note IS NOT NULL OR (status <> 'rejected' "
            "AND NOT (outside_window AND decided_at IS NOT NULL))",
            name="decision_note_required",
        ),
        CheckConstraint(
            "(start_by IS NOT NULL) = (decided_at IS NOT NULL AND status <> 'rejected')",
            name="start_by_matches_approval",
        ),
        # Not a decision: the proposer may cancel, but never decide.
        CheckConstraint(
            "(status = 'cancelled') = (cancelled_by_user_id IS NOT NULL)",
            name="cancelled_by_matches_status",
        ),
        CheckConstraint(
            "(status IN ('executed', 'rejected', 'cancelled', 'expired', 'failed')) "
            "= (finished_at IS NOT NULL)",
            name="finished_at_matches_status",
        ),
        CheckConstraint(
            "attempts >= 0 AND (attempts > 0 OR status NOT IN ('executing', 'executed'))",
            name="attempts_match_status",
        ),
        CheckConstraint(
            "status = 'executing' OR (next_attempt_at IS NULL AND claimed_until IS NULL)",
            name="schedule_only_while_executing",
        ),
        CheckConstraint(
            "(status = 'failed') = (failure_code IS NOT NULL)", name="failure_code_matches_status"
        ),
        CheckConstraint(
            "(status = 'executed') = (provider_reference IS NOT NULL)",
            name="provider_reference_matches_status",
        ),
        # An order has at most one open or successful refund request, and a case
        # at most one open request.
        Index(
            "uq_approval_requests_order_id_open_or_executed",
            "order_id",
            unique=True,
            postgresql_where=text("status IN ('pending', 'approved', 'executing', 'executed')"),
        ),
        Index(
            "uq_approval_requests_case_id_open",
            "case_id",
            unique=True,
            postgresql_where=text("status IN ('pending', 'approved', 'executing')"),
        ),
    )

    id: Mapped[UuidPk]

    # What is asked for. The amount and currency are copied from the order.
    action_type: Mapped[ApprovalAction] = mapped_column(String(64))
    action_payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    case_id: Mapped[UUID] = mapped_column(ForeignKey("cases.id", ondelete="RESTRICT"), index=True)
    order_id: Mapped[UUID] = mapped_column(ForeignKey("orders.id", ondelete="RESTRICT"), index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    currency: Mapped[str] = mapped_column(String(3))
    reason: Mapped[str] = mapped_column(Text)
    # Returned or reported later than the policy allows: approving needs a note.
    outside_window: Mapped[bool]
    requested_by_user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )
    overdue_after: Mapped[datetime]
    expires_at: Mapped[datetime]

    status: Mapped[ApprovalStatus] = mapped_column(
        checked_enum(ApprovalStatus, "status"),
        default=ApprovalStatus.PENDING,
        server_default=ApprovalStatus.PENDING.value,
        index=True,
    )
    # When the background worker recorded that the request is overdue.
    overdue_recorded_at: Mapped[datetime | None]
    decided_by_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )
    decided_at: Mapped[datetime | None]
    decision_note: Mapped[str | None] = mapped_column(Text)
    start_by: Mapped[datetime | None]
    cancelled_by_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )

    # Running the approved action.
    attempts: Mapped[int] = mapped_column(default=0, server_default="0")
    next_attempt_at: Mapped[datetime | None]
    claimed_until: Mapped[datetime | None]
    provider_reference: Mapped[str | None] = mapped_column(String(64))
    failure_code: Mapped[str | None] = mapped_column(String(64))
    finished_at: Mapped[datetime | None]


class SimulatedRefund(Base):
    """The simulated payment provider's own records. No real money ever moves.

    There is deliberately no foreign key to our tables: a real provider would
    know only the key it was given.
    """

    __tablename__ = "simulated_refunds"
    __table_args__ = (
        CheckConstraint("amount > 0", name="amount_positive"),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="currency_format"),
    )

    id: Mapped[UuidPk]
    # The approval request's ID. Unique, so the same request is never paid twice.
    idempotency_key: Mapped[UUID] = mapped_column(unique=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    currency: Mapped[str] = mapped_column(String(3))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
