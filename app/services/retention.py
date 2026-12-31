"""Deleting what is kept only for a time (Phase 6 design, section 10; D67, D104, D105).

Once a day the worker removes old memory entries, the texts of old drafts, and old
tool calls. Nothing else is ever deleted here: no case, message, approval, refund or
audit record, and nothing that an unfinished run still needs. What was deleted is
recorded in numbers only.
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Self
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.repositories import case_memory as memory_repository
from app.repositories import cases as case_repository
from app.repositories import drafts as draft_repository
from app.repositories import retention as retention_repository
from app.repositories import tool_calls as tool_call_repository
from app.services import audit
from app.services.case_assignment import case_change
from app.services.refund_runs import request_key

DELETED = "retention.deleted"
EVERY = timedelta(days=1)
_JOB = UUID(int=1)  # the worker finds its work by an ID, and there is only this one


@dataclass(frozen=True)
class KeepPeriods:
    memory: timedelta = timedelta(days=365)
    draft_texts: timedelta = timedelta(days=90)
    tool_calls: timedelta = timedelta(days=90)

    @classmethod
    def of(cls, settings: Settings) -> Self:
        return cls(
            memory=timedelta(days=settings.memory_keep_days),
            draft_texts=timedelta(days=settings.draft_text_keep_days),
            tool_calls=timedelta(days=settings.tool_call_keep_days),
        )


DEFAULT_PERIODS = KeepPeriods()


def due(session: Session, now: datetime, _limit: int, skip: Collection[UUID]) -> Sequence[UUID]:
    if _JOB in skip or retention_repository.was_recorded(session, DELETED, now - EVERY):
        return []
    return [_JOB]


def delete_old(session: Session, periods: KeepPeriods) -> bool:
    """False if another worker did it a moment ago. All of it is saved together, or nothing."""
    with case_change(session):
        # The next worker waits here, and then sees the record of the first.
        retention_repository.lock(session)
        now = case_repository.clock(session)
        if retention_repository.was_recorded(session, DELETED, now - EVERY):
            return False
        # A run could still repeat its call after a long standstill, whatever the period.
        needed = [
            (user_id, request_key(run_id))
            for run_id, user_id in draft_repository.unfinished_refund_runs(session)
        ]
        numbers = {
            "memory_entries": memory_repository.delete_old(session, now - periods.memory),
            "draft_texts": draft_repository.delete_old_texts(session, now - periods.draft_texts),
            "tool_calls": tool_call_repository.delete_old(
                session, now - periods.tool_calls, needed
            ),
        }
        audit.record(session, action=DELETED, entity_type="retention", details=numbers)
    return True
