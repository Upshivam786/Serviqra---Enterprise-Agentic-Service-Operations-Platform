"""The audit records of searches that started, which the limit per person counts."""

from datetime import timedelta
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import AuditEvent

ACTION = "knowledge.search_started"


def lock(session: Session, user_id: UUID) -> None:
    """One search of a person at a time may be counted, until the transaction ends."""
    key = func.hashtextextended(f"search:{user_id}", 0)
    session.execute(select(func.pg_advisory_xact_lock(key)))


def seconds_until_free(session: Session, user_id: UUID, allowed: int, period: timedelta) -> float:
    """0 if fewer than `allowed` started within the period, else how long to wait."""
    now = func.clock_timestamp()
    # Once this one is older than the period, fewer than `allowed` are left.
    decisive = session.scalar(
        select(func.extract("epoch", AuditEvent.occurred_at + period - now))
        .where(
            AuditEvent.actor_user_id == user_id,
            AuditEvent.action == ACTION,
            AuditEvent.occurred_at > now - period,
        )
        .order_by(AuditEvent.occurred_at.desc())
        .offset(allowed - 1)
        .limit(1)
    )
    return max(float(decisive), 0.001) if decisive is not None else 0
