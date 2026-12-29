"""The audit records of sign-ins, which the limit on failed ones counts.

Each is saved under an ID made from a keyed hash, so the records never tell who
tried or from where. The index on the entity finds them.
"""

from collections.abc import Iterable
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import AuditEvent

ENTITY, STARTED, SUCCEEDED = "sign_in", "auth.attempt_started", "auth.attempt_succeeded"


def lock(session: Session, keys: Iterable[UUID]) -> None:
    """One attempt at a time may be counted for each key, until the transaction ends."""
    # Always in the same order, so that two attempts never wait for each other.
    for key in sorted(keys):
        session.execute(
            select(func.pg_advisory_xact_lock(func.hashtextextended(f"sign-in:{key}", 0)))
        )


def since(session: Session, key: UUID, start: datetime) -> list[tuple[str, datetime]]:
    """What happened under this key, oldest first."""
    query = (
        select(AuditEvent.action, AuditEvent.occurred_at)
        .where(
            AuditEvent.entity_type == ENTITY,
            AuditEvent.entity_id == key,
            AuditEvent.occurred_at > start,
        )
        .order_by(AuditEvent.occurred_at)
    )
    return [(action, at) for action, at in session.execute(query)]


def add(session: Session, action: str, keys: Iterable[UUID], at: datetime) -> None:
    session.add_all(
        AuditEvent(action=action, entity_type=ENTITY, entity_id=key, occurred_at=at) for key in keys
    )
