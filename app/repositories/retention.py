from datetime import datetime

from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session

from app.models import AuditEvent


def lock(session: Session) -> None:
    """One worker at a time deletes, until the transaction ends."""
    session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended("retention", 0))))


def was_recorded(session: Session, action: str, since: datetime) -> bool:
    query = exists().where(AuditEvent.occurred_at > since, AuditEvent.action == action)
    return bool(session.scalar(select(query)))
