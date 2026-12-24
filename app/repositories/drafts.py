"""Runs of the draft workflow, their drafts, and what the calls to a model cost."""

from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.orm import Session

from app.models import DraftRun, ModelCall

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
