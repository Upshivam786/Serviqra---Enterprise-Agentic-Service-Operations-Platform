"""What the AI drafted, and what people decided about it (Phase 5 design, section 4).

A run of the kind `refund` also asks a manager for a refund (Phase 6 design). It waits
for the decision, and its draft is the message with the outcome.

A draft changes nothing by itself. Database triggers (migration 0007) keep a saved
draft and every decision from changing, and refuse deletion.
"""

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UuidPk, checked_enum
from app.models.case import MAX_TEXT_LENGTH, CaseCategory, CasePriority

MAX_DRAFT_REASON_LENGTH = 300
MAX_SUMMARY_LENGTH = 2000
MIN_QUOTATION_LENGTH, MAX_QUOTATION_LENGTH = 20, 400


class RunKind(StrEnum):
    DRAFT = "draft"
    REFUND = "refund"


class DraftRunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_FOR_APPROVAL = "waiting_for_approval"  # no worker has it until the request ended
    READY = "ready"
    HANDED_OVER = "handed_over"  # a person has to answer the customer
    FAILED = "failed"
    STOPPED = "stopped"  # by a person


UNFINISHED = "status IN ('queued', 'running', 'waiting_for_approval')"


class DraftStep(StrEnum):
    LOAD = "load"
    CLASSIFY = "classify"
    SUMMARIZE = "summarize"
    QUESTIONS = "questions"
    SEARCH = "search"
    CHECK_SOURCES = "check_sources"
    DRAFT_REPLY = "draft_reply"
    CHECK_REPLY = "check_reply"
    SAVE = "save"
    # Only of refund runs:
    UNDERSTAND = "understand"
    CHECK_POLICY = "check_policy"
    CHECK_RULES = "check_rules"
    ASK_APPROVAL = "ask_approval"
    WAIT = "wait"
    OUTCOME = "outcome"


class HandoverReason(StrEnum):
    NO_POLICY_QUESTION = "no_policy_question"
    NOT_ANSWERED = "not_answered"  # the documents do not answer everything
    NOT_SUPPORTED = "not_supported"  # the drafted reply did not pass the checks
    NO_ANSWER = "no_answer"  # the model refused, or its answers were not usable
    # Only of refund runs, before a manager is asked:
    NO_REFUND_WANTED = "no_refund_wanted"
    OTHER_ORDER = "other_order"  # the customer names an order that is not the one of the case
    REFUND_NOT_ALLOWED = "refund_not_allowed"  # by the company documents
    CASE_CHANGED = "case_changed"
    # A rule said no. These are the codes of its errors.
    CASE_WITHOUT_ORDER = "case_without_order"
    ALREADY_REFUNDED = "already_refunded"
    UNSUPPORTED_CURRENCY = "unsupported_currency"
    NOT_REFUNDABLE = "not_refundable"
    AMOUNT_OVER_LIMIT = "amount_over_limit"
    APPROVAL_OPEN = "approval_open"
    # And after a manager was asked:
    APPROVAL_EXPIRED = "approval_expired"
    APPROVAL_CANCELLED = "approval_cancelled"
    REFUND_FAILED = "refund_failed"


class DraftStatus(StrEnum):
    OPEN = "open"
    DECIDED = "decided"
    OUTDATED = "outdated"
    EXPIRED = "expired"


class DraftPart(StrEnum):
    CLASSIFICATION = "classification"
    REPLY = "reply"


class DraftOutcome(StrEnum):
    ACCEPTED = "accepted"
    EDITED = "edited"
    REJECTED = "rejected"


class RejectionReason(StrEnum):
    WRONG_FACTS = "wrong_facts"
    WRONG_SOURCE = "wrong_source"
    MISSES_QUESTION = "misses_question"
    WRONG_TONE = "wrong_tone"
    NOT_NEEDED = "not_needed"


class DraftRun(TimestampMixin, Base):
    """One request for a draft or a refund, and how far the workflow is."""

    __tablename__ = "draft_runs"
    __table_args__ = (
        CheckConstraint(
            f"({UNFINISHED}) = (finished_at IS NULL)",
            name="finished_at_matches_status",
        ),
        CheckConstraint(
            "(status = 'failed') = (failure_code IS NOT NULL)", name="failure_code_matches_status"
        ),
        CheckConstraint(
            "attempts >= 0 AND (attempts > 0 OR status <> 'running')", name="attempts_match_status"
        ),
        CheckConstraint(
            "next_attempt_at IS NULL OR status IN ('queued', 'running')",
            name="schedule_only_while_unfinished",
        ),
        CheckConstraint("worked_ms >= 0", name="worked_ms_not_negative"),
        # Asking twice gives the same run.
        Index(
            "uq_draft_runs_case_id_unfinished",
            "case_id",
            unique=True,
            postgresql_where=text(UNFINISHED),
        ),
        CheckConstraint(
            "kind = 'refund' OR approval_request_id IS NULL", name="approval_only_for_refunds"
        ),
        CheckConstraint(
            "status <> 'waiting_for_approval' OR approval_request_id IS NOT NULL",
            name="waits_for_its_approval",
        ),
        CheckConstraint(
            "(status = 'stopped') = (stopped_by_user_id IS NOT NULL)",
            name="stopped_by_matches_status",
        ),
        Index(None, "case_id", "created_at"),
        Index(None, "requested_by_user_id", "created_at"),
    )

    id: Mapped[UuidPk]
    case_id: Mapped[UUID] = mapped_column(ForeignKey("cases.id", ondelete="RESTRICT"))
    # The workflow sees and does what this person may, and nothing more.
    requested_by_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    kind: Mapped[RunKind] = mapped_column(
        checked_enum(RunKind, "kind"),
        default=RunKind.DRAFT,
        server_default=RunKind.DRAFT.value,
    )
    # The one request this run made. It is the truth about the decision, not the run.
    approval_request_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("approval_requests.id", ondelete="RESTRICT"), unique=True
    )
    stopped_by_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )
    status: Mapped[DraftRunStatus] = mapped_column(
        checked_enum(DraftRunStatus, "status"),
        default=DraftRunStatus.QUEUED,
        server_default=DraftRunStatus.QUEUED.value,
        index=True,
    )
    step: Mapped[DraftStep | None] = mapped_column(checked_enum(DraftStep, "step"))
    attempts: Mapped[int] = mapped_column(default=0, server_default="0")
    # While running: until when it belongs to one worker.
    next_attempt_at: Mapped[datetime | None]
    # Time spent working, without the waits between attempts.
    worked_ms: Mapped[int] = mapped_column(default=0, server_default="0")
    failure_code: Mapped[str | None] = mapped_column(String(64))
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(64))
    prompt_version: Mapped[int]
    finished_at: Mapped[datetime | None]


class Draft(Base):
    """What a run suggests, saved in one piece when it ends."""

    __tablename__ = "drafts"
    __table_args__ = (
        CheckConstraint("(status = 'open') = (closed_at IS NULL)", name="closed_at_matches_status"),
        CheckConstraint(
            "(category IS NULL) = (priority IS NULL)", name="category_and_priority_together"
        ),
        CheckConstraint(
            f"char_length(category_reason) <= {MAX_DRAFT_REASON_LENGTH} "
            f"AND char_length(priority_reason) <= {MAX_DRAFT_REASON_LENGTH}",
            name="reason_length",
        ),
        CheckConstraint(
            f"summary ~ '[^[:space:]]' AND char_length(summary) <= {MAX_SUMMARY_LENGTH}",
            name="summary_length",
        ),
        CheckConstraint(
            f"reply ~ '[^[:space:]]' AND char_length(reply) <= {MAX_TEXT_LENGTH}",
            name="reply_length",
        ),
        CheckConstraint("jsonb_typeof(questions) = 'array'", name="questions_is_array"),
        # Handed over means that there is no reply to accept by mistake.
        CheckConstraint(
            "handover_reason IS NULL OR reply IS NULL", name="no_reply_when_handed_over"
        ),
    )

    id: Mapped[UuidPk]
    run_id: Mapped[UUID] = mapped_column(
        ForeignKey("draft_runs.id", ondelete="RESTRICT"), unique=True
    )
    status: Mapped[DraftStatus] = mapped_column(
        checked_enum(DraftStatus, "status"),
        default=DraftStatus.OPEN,
        server_default=DraftStatus.OPEN.value,
        index=True,
    )
    category: Mapped[CaseCategory | None] = mapped_column(checked_enum(CaseCategory, "category"))
    category_reason: Mapped[str | None] = mapped_column(Text)
    priority: Mapped[CasePriority | None] = mapped_column(checked_enum(CasePriority, "priority"))
    priority_reason: Mapped[str | None] = mapped_column(Text)
    # For staff only: it may use internal notes.
    summary: Mapped[str | None] = mapped_column(Text)
    # [{"text", "verdict", "passage_ids"}], in the order they were asked.
    questions: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    reply: Mapped[str | None] = mapped_column(Text)
    handover_reason: Mapped[HandoverReason | None] = mapped_column(
        checked_enum(HandoverReason, "handover_reason")
    )
    # What it is based on. If any of this moved on, it cannot be accepted.
    case_version: Mapped[int]
    last_message_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("case_notes.id", ondelete="RESTRICT")
    )
    order_updated_at: Mapped[datetime | None]
    # Older messages did not fit.
    messages_left_out: Mapped[bool] = mapped_column(default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    closed_at: Mapped[datetime | None]


class DraftCitation(Base):
    """A literal quotation from a passage that answers one of the questions."""

    __tablename__ = "draft_citations"
    __table_args__ = (
        CheckConstraint("question >= 0", name="question_not_negative"),
        CheckConstraint("sentence >= 0", name="sentence_not_negative"),
        CheckConstraint(
            f"char_length(quotation) BETWEEN {MIN_QUOTATION_LENGTH} AND {MAX_QUOTATION_LENGTH}",
            name="quotation_length",
        ),
    )

    id: Mapped[UuidPk]
    draft_id: Mapped[UUID] = mapped_column(ForeignKey("drafts.id", ondelete="RESTRICT"), index=True)
    question: Mapped[int]  # its position in Draft.questions
    sentence: Mapped[int | None]  # of the reply, if there is one
    chunk_id: Mapped[UUID] = mapped_column(ForeignKey("document_chunks.id", ondelete="RESTRICT"))
    version_id: Mapped[UUID] = mapped_column(
        ForeignKey("document_versions.id", ondelete="RESTRICT"), index=True
    )
    quotation: Mapped[str] = mapped_column(Text)


class DraftDecision(Base):
    """What a person decided about one part of a draft. At most once for each part."""

    __tablename__ = "draft_decisions"
    __table_args__ = (
        UniqueConstraint("draft_id", "part"),
        CheckConstraint(
            "(outcome = 'rejected') = (reason IS NOT NULL)", name="reason_matches_outcome"
        ),
        CheckConstraint(
            "(outcome = 'edited') = (changed_share IS NOT NULL)", name="share_matches_outcome"
        ),
        CheckConstraint("changed_share BETWEEN 0 AND 1", name="share_range"),
        # Only an accepted reply becomes a note, and it always does.
        CheckConstraint(
            "(part = 'reply' AND outcome <> 'rejected') = (note_id IS NOT NULL)",
            name="note_matches_outcome",
        ),
    )

    id: Mapped[UuidPk]
    draft_id: Mapped[UUID] = mapped_column(ForeignKey("drafts.id", ondelete="RESTRICT"))
    part: Mapped[DraftPart] = mapped_column(checked_enum(DraftPart, "part"))
    outcome: Mapped[DraftOutcome] = mapped_column(checked_enum(DraftOutcome, "outcome"))
    reason: Mapped[RejectionReason | None] = mapped_column(checked_enum(RejectionReason, "reason"))
    changed_share: Mapped[Decimal | None] = mapped_column(Numeric(4, 3))
    decided_by_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    decided_at: Mapped[datetime] = mapped_column(server_default=func.now())
    note_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("case_notes.id", ondelete="RESTRICT"), unique=True
    )


class ModelCall(Base):
    """One call to a chat model: numbers and codes, and never any text.

    Saved before the call with the most it can cost, so that the limits hold for
    calls that run at the same time. The real cost replaces that afterwards. If
    it never becomes known, the highest one stays.
    """

    __tablename__ = "model_calls"
    __table_args__ = (
        CheckConstraint("cost >= 0", name="cost_not_negative"),
        CheckConstraint(
            "input_tokens >= 0 AND output_tokens >= 0 AND duration_ms >= 0",
            name="numbers_not_negative",
        ),
        CheckConstraint(
            "(outcome IS NULL) = (finished_at IS NULL)", name="finished_at_matches_outcome"
        ),
        Index(None, "started_at"),
    )

    id: Mapped[UuidPk]
    run_id: Mapped[UUID] = mapped_column(
        ForeignKey("draft_runs.id", ondelete="RESTRICT"), index=True
    )
    step: Mapped[DraftStep] = mapped_column(checked_enum(DraftStep, "step"))
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(64))
    cost: Mapped[Decimal] = mapped_column(Numeric(12, 8))  # in US dollars
    input_tokens: Mapped[int | None]
    output_tokens: Mapped[int | None]
    duration_ms: Mapped[int | None]
    outcome: Mapped[str | None] = mapped_column(String(64))  # "answered", or an error code
    started_at: Mapped[datetime]
    finished_at: Mapped[datetime | None]
