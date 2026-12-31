"""Runs of the draft workflow, their drafts, and what the calls to a model cost."""

from collections.abc import Collection, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, Text, cast, delete, exists, func, or_, select, update
from sqlalchemy.orm import Session

from app.models import (
    CHECKPOINT_TABLES,
    ApprovalRequest,
    AuditEvent,
    Draft,
    DraftCitation,
    DraftDecision,
    DraftRun,
    DraftRunStatus,
    DraftStatus,
    ModelCall,
    RunKind,
)

_ALL_COSTS = "draft_costs"


def lock_requests(session: Session, user_id: UUID) -> None:
    """One new run of a person at a time may be counted, until the transaction ends."""
    _lock(session, f"drafts:{user_id}")


def lock_costs(session: Session) -> None:
    """One reservation at a time, over all workers. It is held only for a moment."""
    _lock(session, _ALL_COSTS)


def _lock(session: Session, name: str) -> None:
    session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(name, 0))))


def nth_newest_run(session: Session, user_id: UUID, since: datetime, n: int) -> datetime | None:
    """When the person's n-th newest run since then was asked for, if there are that many."""
    return session.scalar(
        select(DraftRun.created_at)
        .where(DraftRun.requested_by_user_id == user_id, DraftRun.created_at > since)
        .order_by(DraftRun.created_at.desc())
        .offset(n - 1)
        .limit(1)
    )


def _of_person(user_id: UUID) -> ColumnElement[bool]:
    runs = select(DraftRun.id).where(DraftRun.requested_by_user_id == user_id)
    return ModelCall.run_id.in_(runs)


def cost_since(session: Session, since: datetime, user_id: UUID | None = None) -> Decimal:
    """What was spent and reserved, by one person or by everyone."""
    query = select(func.coalesce(func.sum(ModelCall.cost), 0)).where(ModelCall.started_at > since)
    if user_id is not None:
        query = query.where(_of_person(user_id))
    return Decimal(session.scalar(query))


def frees_enough_at(
    session: Session, since: datetime, excess: Decimal, period: timedelta, user_id: UUID | None
) -> datetime | None:
    """When enough old calls are out of the period to have `excess` less in it."""
    freed = func.sum(ModelCall.cost).over(order_by=(ModelCall.started_at, ModelCall.id))
    query = select(ModelCall.started_at, freed.label("freed")).where(ModelCall.started_at > since)
    if user_id is not None:
        query = query.where(_of_person(user_id))
    calls = query.subquery()
    started = session.scalar(select(func.min(calls.c.started_at)).where(calls.c.freed >= excess))
    return started + period if started else None


def calls_and_cost(session: Session, run_id: UUID) -> tuple[int, Decimal]:
    calls, cost = session.execute(
        select(func.count(), func.coalesce(func.sum(ModelCall.cost), 0)).where(
            ModelCall.run_id == run_id
        )
    ).one()
    return calls, Decimal(cost)


# --- Runs -----------------------------------------------------------------------


def lock_run(session: Session, run_id: UUID) -> DraftRun | None:
    query = select(DraftRun).where(DraftRun.id == run_id).with_for_update()
    return session.scalar(query.execution_options(populate_existing=True))


def lock_unfinished(session: Session, case_id: UUID) -> DraftRun | None:
    """The run of this case that is queued or running."""
    query = select(DraftRun).where(DraftRun.case_id == case_id, DraftRun.finished_at.is_(None))
    return session.scalar(query.with_for_update().execution_options(populate_existing=True))


def unfinished_refund_runs(session: Session) -> Sequence[tuple[UUID, UUID]]:
    """The ID of each, and of its person."""
    query = select(DraftRun.id, DraftRun.requested_by_user_id)
    query = query.where(DraftRun.finished_at.is_(None), DraftRun.kind == RunKind.REFUND)
    return [(run_id, user_id) for run_id, user_id in session.execute(query)]


def due(session: Session, now: datetime, limit: int, skip: Collection[UUID]) -> Sequence[UUID]:
    """Runs to start or go on with, also after the worker that had them died. Oldest first."""
    return session.scalars(
        select(DraftRun.id)
        .where(
            DraftRun.status.in_((DraftRunStatus.QUEUED, DraftRunStatus.RUNNING)),
            or_(DraftRun.next_attempt_at.is_(None), DraftRun.next_attempt_at <= now),
            DraftRun.id.not_in(skip),
        )
        .order_by(DraftRun.created_at, DraftRun.id)
        .limit(limit)
    ).all()


def decided_meanwhile(
    session: Session, _now: datetime, limit: int, skip: Collection[UUID]
) -> Sequence[UUID]:
    """Paused runs whose approval request has ended. Oldest first."""
    return session.scalars(
        select(DraftRun.id)
        .join(ApprovalRequest, ApprovalRequest.id == DraftRun.approval_request_id)
        .where(
            DraftRun.status == DraftRunStatus.WAITING_FOR_APPROVAL,
            ApprovalRequest.finished_at.is_not(None),
            DraftRun.id.not_in(skip),
        )
        .order_by(ApprovalRequest.finished_at, DraftRun.id)
        .limit(limit)
    ).all()


def lock_open_drafts(session: Session, case_id: UUID) -> Sequence[Draft]:
    return session.scalars(
        select(Draft)
        .join(DraftRun, DraftRun.id == Draft.run_id)
        .where(DraftRun.case_id == case_id, Draft.status == DraftStatus.OPEN)
        .with_for_update(of=Draft)
    ).all()


def runs_that_asked(session: Session, request_ids: Collection[UUID]) -> dict[UUID, UUID]:
    """The run of the AI behind each of these approval requests, if there is one."""
    if not request_ids:
        return {}
    query = select(DraftRun.approval_request_id, DraftRun.id)
    return dict(session.execute(query.where(DraftRun.approval_request_id.in_(request_ids))).all())


# --- Drafts and decisions -------------------------------------------------------


def runs_of(
    session: Session, case_id: UUID, limit: int, offset: int
) -> tuple[Sequence[DraftRun], int]:
    """Newest first."""
    of_case = DraftRun.case_id == case_id
    total = session.scalar(select(func.count()).select_from(DraftRun).where(of_case))
    query = select(DraftRun).where(of_case).order_by(DraftRun.created_at.desc(), DraftRun.id)
    return session.scalars(query.limit(limit).offset(offset)).all(), total


def run_of(session: Session, case_id: UUID, run_id: UUID) -> DraftRun | None:
    query = select(DraftRun).where(DraftRun.id == run_id, DraftRun.case_id == case_id)
    return session.scalar(query.execution_options(populate_existing=True))


def draft_of(session: Session, run_id: UUID, *, lock: bool = False) -> Draft | None:
    query = select(Draft).where(Draft.run_id == run_id)
    if lock:
        query = query.with_for_update()
    return session.scalar(query.execution_options(populate_existing=True))


def lock_draft(session: Session, draft_id: UUID) -> Draft | None:
    query = select(Draft).where(Draft.id == draft_id).with_for_update()
    return session.scalar(query.execution_options(populate_existing=True))


def citations_of(session: Session, draft_id: UUID) -> Sequence[DraftCitation]:
    return session.scalars(
        select(DraftCitation)
        .where(DraftCitation.draft_id == draft_id)
        .order_by(DraftCitation.sentence.nulls_last(), DraftCitation.question, DraftCitation.id)
    ).all()


def decisions_of(session: Session, draft_id: UUID) -> Sequence[DraftDecision]:
    query = select(DraftDecision).where(DraftDecision.draft_id == draft_id)
    return session.scalars(query.order_by(DraftDecision.decided_at)).all()


def audited(session: Session, action: str, draft_id: UUID) -> Sequence[dict[str, Any]]:
    """What the audit records of these decisions say: values and numbers, never a text."""
    return session.scalars(
        select(AuditEvent.details).where(
            AuditEvent.entity_type == "draft",
            AuditEvent.entity_id == draft_id,
            AuditEvent.action == action,
        )
    ).all()


def open_since(
    session: Session, before: datetime, limit: int, skip: Collection[UUID]
) -> Sequence[UUID]:
    return session.scalars(
        select(Draft.id)
        .where(Draft.status == DraftStatus.OPEN, Draft.created_at <= before, Draft.id.not_in(skip))
        .order_by(Draft.created_at)
        .limit(limit)
    ).all()


def delete_old_texts(session: Session, closed_before: datetime) -> int:
    """Of every draft closed by then. Decisions and numbers stay."""
    texts = (Draft.summary, Draft.reply, Draft.category_reason, Draft.priority_reason)
    has_text = or_(*(column.is_not(None) for column in texts), Draft.questions != [])
    query = update(Draft).where(Draft.closed_at <= closed_before, has_text)
    values = dict.fromkeys((column.key for column in texts), None) | {"questions": []}
    return session.execute(query.values(values)).rowcount


# --- Checkpoints of LangGraph -----------------------------------------------------


def delete_checkpoints(session: Session, run_id: UUID) -> None:
    for table in CHECKPOINT_TABLES:
        session.execute(delete(table).where(table.c.thread_id == str(run_id)))


def finished_with_checkpoints(
    session: Session, _now: datetime, limit: int, skip: Collection[UUID]
) -> Sequence[UUID]:
    """Left behind by a worker that was slower than the one that finished the run."""
    # In any of them: a worker that failed in a step saves only that, without the step.
    run_id = cast(DraftRun.id, Text)
    is_left = or_(*(exists().where(t.c.thread_id == run_id) for t in CHECKPOINT_TABLES))
    return session.scalars(
        select(DraftRun.id)
        .where(DraftRun.finished_at.is_not(None), is_left, DraftRun.id.not_in(skip))
        .limit(limit)
    ).all()
