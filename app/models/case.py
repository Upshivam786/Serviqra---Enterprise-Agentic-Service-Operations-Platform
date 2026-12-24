"""Service cases (FR-001 to FR-009), their notes and their history.

`case_events` is the case history shown to users. It is deliberately separate
from `audit_events`, the governance record, and the two must never be merged.
"""

from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Sequence,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UuidPk, checked_enum
from app.models.customer import Customer
from app.models.order import Order
from app.models.support_team import SupportTeam
from app.models.user import User

MAX_SUBJECT_LENGTH = 200
MAX_TEXT_LENGTH = 5000
MAX_REASON_LENGTH = 1000

# now() is fixed for a whole transaction, so notes or events written together
# share a timestamp. Each row also gets `seq`, a database-generated number that
# grows with every insert; notes and events are ordered by (timestamp, seq).

# Case numbers read CASE-000001. The sequence stops at 999999 rather than let
# the six-digit format wrap and collide; widening it is a migration.
case_number_seq = Sequence(
    "case_number_seq", minvalue=1, maxvalue=999_999, cycle=False, metadata=Base.metadata
)


class CaseCategory(StrEnum):
    ACCOUNT_ACCESS = "account_access"
    BILLING_PAYMENTS = "billing_payments"
    ORDERS_DELIVERY = "orders_delivery"
    REFUNDS_RETURNS = "refunds_returns"
    TECHNICAL_SUPPORT = "technical_support"
    GENERAL_INQUIRY = "general_inquiry"


class CasePriority(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class CaseStatus(StrEnum):
    OPEN = "open"
    IN_PROGRESS = "in_progress"
    WAITING_FOR_APPROVAL = "waiting_for_approval"
    WAITING_FOR_CUSTOMER = "waiting_for_customer"
    ESCALATED = "escalated"
    RESOLVED = "resolved"
    CLOSED = "closed"


class CaseVisibility(StrEnum):
    """Who may see a note or history event."""

    CUSTOMER = "customer"  # the customer and authorized staff
    INTERNAL = "internal"  # authorized staff only


class CaseContentKind(StrEnum):
    """Free text attached to a case event (migration 0003).

    Reasons are internal; resolution summaries are shown to the customer. The
    database ties each kind to its visibility and to one kind of event.
    """

    ESCALATION_REASON = "escalation_reason"  # status_changed -> escalated
    REOPEN_REASON = "reopen_reason"  # reopened -> in_progress
    RESOLUTION_SUMMARY = "resolution_summary"  # status_changed -> resolved


class CaseEventType(StrEnum):
    CREATED = "created"
    STATUS_CHANGED = "status_changed"
    CLOSURE_CONFIRMED = "closure_confirmed"
    REOPENED = "reopened"
    TEAM_ASSIGNED = "team_assigned"
    ASSIGNED = "assigned"
    CLAIMED = "claimed"
    UNASSIGNED = "unassigned"
    PRIORITY_CHANGED = "priority_changed"
    CATEGORY_CHANGED = "category_changed"
    CUSTOMER_NOTE_ADDED = "customer_note_added"
    INTERNAL_NOTE_ADDED = "internal_note_added"
    APPROVAL_REQUESTED = "approval_requested"
    APPROVAL_DECIDED = "approval_decided"
    APPROVAL_FINISHED = "approval_finished"


class Case(TimestampMixin, Base):
    __tablename__ = "cases"
    __table_args__ = (
        # The order, when given, must belong to the case's customer (D13).
        ForeignKeyConstraint(
            ["order_id", "customer_id"], ["orders.id", "orders.customer_id"], ondelete="RESTRICT"
        ),
        CheckConstraint("case_number ~ '^CASE-[0-9]{6}$'", name="case_number_format"),
        CheckConstraint("subject ~ '[^[:space:]]'", name="subject_not_blank"),
        CheckConstraint(
            f"description ~ '[^[:space:]]' AND char_length(description) <= {MAX_TEXT_LENGTH}",
            name="description_length",
        ),
        CheckConstraint(
            "assigned_to_user_id IS NULL OR team_id IS NOT NULL", name="assignee_requires_team"
        ),
        CheckConstraint(
            "(status IN ('resolved', 'closed')) = (resolved_at IS NOT NULL)",
            name="resolved_at_matches_status",
        ),
        CheckConstraint(
            "(status = 'closed') = (closed_at IS NOT NULL)", name="closed_at_matches_status"
        ),
        # The current resolution summary: set exactly while resolved or closed,
        # and always a resolution_summary of this same case (U1, migration 0003).
        # IS NOT NULL first: a NULL kind would make the CHECK "unknown", which
        # passes, and would also switch the foreign key off.
        CheckConstraint(
            "(resolution_content_id IS NULL AND resolution_content_kind IS NULL) OR "
            "(resolution_content_id IS NOT NULL AND resolution_content_kind IS NOT NULL "
            "AND resolution_content_kind = 'resolution_summary')",
            name="resolution_content_kind",
        ),
        CheckConstraint(
            "(status IN ('resolved', 'closed')) = (resolution_content_id IS NOT NULL)",
            name="resolution_content_matches_status",
        ),
        # Checked at commit: the ORM writes the case row before the event and
        # content it points at, all in one transaction.
        ForeignKeyConstraint(
            ["resolution_content_id", "id", "resolution_content_kind"],
            ["case_event_content.id", "case_event_content.case_id", "case_event_content.kind"],
            name="fk_cases_resolution_content",
            ondelete="RESTRICT",
            deferrable=True,
            initially="DEFERRED",
            use_alter=True,
        ),
        CheckConstraint("version >= 1", name="version_positive"),
        Index(None, "customer_id", "created_at"),
        Index(None, "assigned_to_user_id", "status"),
        # The team queue: unassigned cases of a team (D2: NULL team = triage).
        Index(
            "ix_cases_unassigned_team_id",
            "team_id",
            postgresql_where=text("assigned_to_user_id IS NULL"),
        ),
    )

    id: Mapped[UuidPk]
    case_number: Mapped[str] = mapped_column(
        String(20),
        unique=True,
        server_default=text("'CASE-' || lpad(nextval('case_number_seq')::text, 6, '0')"),
    )
    customer_id: Mapped[UUID] = mapped_column(ForeignKey("customers.id", ondelete="RESTRICT"))
    order_id: Mapped[UUID | None] = mapped_column(index=True)
    created_by_user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )
    team_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("support_teams.id", ondelete="RESTRICT")
    )
    assigned_to_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )
    subject: Mapped[str] = mapped_column(String(MAX_SUBJECT_LENGTH))
    description: Mapped[str] = mapped_column(Text)
    category: Mapped[CaseCategory] = mapped_column(checked_enum(CaseCategory, "category"))
    # Reserved for agent classification (FR-003); always NULL in Phase 2.
    intent: Mapped[str | None] = mapped_column(String(64))
    priority: Mapped[CasePriority] = mapped_column(
        checked_enum(CasePriority, "priority"),
        default=CasePriority.MEDIUM,
        server_default=CasePriority.MEDIUM.value,
    )
    status: Mapped[CaseStatus] = mapped_column(
        checked_enum(CaseStatus, "status"),
        default=CaseStatus.OPEN,
        server_default=CaseStatus.OPEN.value,
        index=True,
    )
    resolution_content_id: Mapped[UUID | None] = mapped_column()
    # Always 'resolution_summary' when set; part of the pointer's foreign key so
    # the database can check the kind of the row pointed at. Never user input.
    resolution_content_kind: Mapped[str | None] = mapped_column(String(32))
    resolved_at: Mapped[datetime | None]
    closed_at: Mapped[datetime | None]
    # Optimistic locking: every UPDATE checks and increments this.
    version: Mapped[int] = mapped_column(server_default="1")

    __mapper_args__ = {"version_id_col": version}

    customer: Mapped[Customer] = relationship()
    # Read-only: customer_id also belongs to the customer relationship.
    order: Mapped[Order | None] = relationship(
        primaryjoin="Case.order_id == Order.id", foreign_keys=[order_id], viewonly=True
    )
    team: Mapped[SupportTeam | None] = relationship()
    assignee: Mapped[User | None] = relationship(foreign_keys=[assigned_to_user_id])
    resolution_content: Mapped["CaseEventContent | None"] = relationship(
        primaryjoin="Case.resolution_content_id == CaseEventContent.id",
        foreign_keys=[resolution_content_id],
        viewonly=True,
    )
    notes: Mapped[list["CaseNote"]] = relationship(
        back_populates="case",
        order_by=lambda: (CaseNote.created_at, CaseNote.seq),
        passive_deletes="all",
    )
    events: Mapped[list["CaseEvent"]] = relationship(
        back_populates="case",
        order_by=lambda: (CaseEvent.occurred_at, CaseEvent.seq),
        passive_deletes="all",
    )


class CaseNote(Base):
    """A note on a case. Notes are never edited or deleted."""

    __tablename__ = "case_notes"
    __table_args__ = (
        CheckConstraint(
            f"body ~ '[^[:space:]]' AND char_length(body) <= {MAX_TEXT_LENGTH}", name="body_length"
        ),
        Index(None, "case_id", "created_at", "seq"),
    )

    id: Mapped[UuidPk]
    # Tie-breaker for notes sharing a timestamp; see the module comment.
    seq: Mapped[int] = mapped_column(BigInteger, Identity(always=True), unique=True)
    case_id: Mapped[UUID] = mapped_column(ForeignKey("cases.id", ondelete="RESTRICT"))
    author_user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )
    visibility: Mapped[CaseVisibility] = mapped_column(checked_enum(CaseVisibility, "visibility"))
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    case: Mapped[Case] = relationship(back_populates="notes")


class CaseEvent(Base):
    """One entry of a case's history, as shown to users (FR-007).

    `details` holds structured metadata only (identifiers, field names, enum
    values). Never free text: no note bodies, descriptions or reasons.
    """

    __tablename__ = "case_events"
    __table_args__ = (
        Index(None, "case_id", "occurred_at", "seq"),
        # Target of the case_event_content foreign key (strict kind-to-event link).
        UniqueConstraint("id", "case_id", "event_type", "to_status"),
    )

    id: Mapped[UuidPk]
    # Tie-breaker for events sharing a timestamp; see the module comment.
    seq: Mapped[int] = mapped_column(BigInteger, Identity(always=True), unique=True)
    case_id: Mapped[UUID] = mapped_column(ForeignKey("cases.id", ondelete="RESTRICT"))
    occurred_at: Mapped[datetime] = mapped_column(server_default=func.now())
    # NULL means the system acted.
    actor_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )
    event_type: Mapped[CaseEventType] = mapped_column(checked_enum(CaseEventType, "event_type"))
    visibility: Mapped[CaseVisibility] = mapped_column(checked_enum(CaseVisibility, "visibility"))
    from_status: Mapped[CaseStatus | None] = mapped_column(checked_enum(CaseStatus, "from_status"))
    to_status: Mapped[CaseStatus | None] = mapped_column(checked_enum(CaseStatus, "to_status"))
    details: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb")
    )

    case: Mapped[Case] = relationship(back_populates="events")
    # Setting content.event copies event_id, case_id, event_type and to_status.
    content: Mapped[list["CaseEventContent"]] = relationship(
        back_populates="event", passive_deletes="all"
    )


class CaseEventContent(Base):
    """Free text belonging to one case event: reasons and resolution summaries.

    Rows are never changed or deleted (a database trigger enforces it), so every
    earlier resolution summary survives reopening. There is no timestamp column:
    the time of a content row is the `occurred_at` of its event.
    """

    __tablename__ = "case_event_content"
    __table_args__ = (
        # event_type and to_status are copies, checked against the event by this
        # key, so the kind-to-event rule below holds for the real event.
        ForeignKeyConstraint(
            ["event_id", "case_id", "event_type", "to_status"],
            [
                "case_events.id",
                "case_events.case_id",
                "case_events.event_type",
                "case_events.to_status",
            ],
            name="fk_case_event_content_event",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("event_id", "kind"),
        # Target of the cases.resolution_content_id foreign key.
        UniqueConstraint("id", "case_id", "kind"),
        CheckConstraint(
            "(kind = 'resolution_summary') = (visibility = 'customer')",
            name="kind_matches_visibility",
        ),
        CheckConstraint(
            "(kind = 'escalation_reason' AND event_type = 'status_changed' "
            "AND to_status = 'escalated') OR "
            "(kind = 'reopen_reason' AND event_type = 'reopened' "
            "AND to_status = 'in_progress') OR "
            "(kind = 'resolution_summary' AND event_type = 'status_changed' "
            "AND to_status = 'resolved')",
            name="kind_matches_event",
        ),
        CheckConstraint(
            "body ~ '[^[:space:]]' AND char_length(body) <= "
            f"CASE WHEN kind = 'resolution_summary' THEN {MAX_TEXT_LENGTH} "
            f"ELSE {MAX_REASON_LENGTH} END",
            name="body_length",
        ),
        Index(None, "case_id", "kind"),
    )

    id: Mapped[UuidPk]
    event_id: Mapped[UUID]
    case_id: Mapped[UUID]
    event_type: Mapped[CaseEventType] = mapped_column(checked_enum(CaseEventType, "event_type"))
    to_status: Mapped[CaseStatus] = mapped_column(checked_enum(CaseStatus, "to_status"))
    kind: Mapped[CaseContentKind] = mapped_column(checked_enum(CaseContentKind, "kind"))
    visibility: Mapped[CaseVisibility] = mapped_column(checked_enum(CaseVisibility, "visibility"))
    body: Mapped[str] = mapped_column(Text)

    event: Mapped[CaseEvent] = relationship(back_populates="content")
