from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import ToolCall


def lock(session: Session, user_id: UUID, request_id: UUID) -> None:
    """Let one call at a time use this ID, until the transaction ends.

    There is no row to lock yet. Different IDs with the same hash only wait.
    """
    key = func.hashtextextended(f"tool_call:{user_id}:{request_id}", 0)
    session.execute(select(func.pg_advisory_xact_lock(key)))


def get(session: Session, user_id: UUID, request_id: UUID) -> ToolCall | None:
    return session.scalar(
        select(ToolCall).where(ToolCall.user_id == user_id, ToolCall.request_id == request_id)
    )
