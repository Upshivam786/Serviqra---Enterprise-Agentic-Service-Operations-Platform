"""What changed in a case after somebody asked for an approval (D111).

Worked out from the case history, so nothing more is saved. It never stops or
withdraws a request: it only makes sure that whoever goes on has been told.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy.orm import Session

from app.models import ApprovalRequest, CaseEvent, CaseEventType
from app.repositories import cases as case_repository

_T = CaseEventType


class CaseChange(StrEnum):
    CUSTOMER_WROTE = "customer_wrote"
    STAFF_WROTE = "staff_wrote"
    STATUS_CHANGED = "status_changed"
    ASSIGNMENT_CHANGED = "assignment_changed"
    CLASSIFICATION_CHANGED = "classification_changed"


_WORDS = {
    CaseChange.CUSTOMER_WROTE: "the customer wrote again",
    CaseChange.STAFF_WROTE: "staff wrote to the customer",
    CaseChange.STATUS_CHANGED: "the status of the case changed",
    CaseChange.ASSIGNMENT_CHANGED: "the case was assigned anew",
    CaseChange.CLASSIFICATION_CHANGED: "the category or priority changed",
}
_KINDS = {
    _T.STATUS_CHANGED: CaseChange.STATUS_CHANGED,
    _T.REOPENED: CaseChange.STATUS_CHANGED,
    _T.CLOSURE_CONFIRMED: CaseChange.STATUS_CHANGED,
    _T.TEAM_ASSIGNED: CaseChange.ASSIGNMENT_CHANGED,
    _T.ASSIGNED: CaseChange.ASSIGNMENT_CHANGED,
    _T.CLAIMED: CaseChange.ASSIGNMENT_CHANGED,
    _T.UNASSIGNED: CaseChange.ASSIGNMENT_CHANGED,
    _T.PRIORITY_CHANGED: CaseChange.CLASSIFICATION_CHANGED,
    _T.CATEGORY_CHANGED: CaseChange.CLASSIFICATION_CHANGED,
}


@dataclass(frozen=True)
class Changes:
    kinds: tuple[CaseChange, ...] = ()  # each once, in the order of CaseChange
    marker: str | None = None  # of the newest change. Another one gives another marker

    def warning(self, before: str) -> str | None:
        """For staff. `before` is what they are about to do."""
        if not self.kinds:
            return None
        words = [_WORDS[kind] for kind in self.kinds]
        listed = " and ".join(filter(None, [", ".join(words[:-1]), words[-1]]))
        return f"{listed[0].upper()}{listed[1:]} after this was requested. Read the case {before}."


BEFORE_DECIDING = "before you decide"
BEFORE_SENDING = "before you send anything"
NONE = Changes()


def since(
    session: Session, until: Mapping[ApprovalRequest, datetime | None]
) -> dict[UUID, Changes]:
    """By the ID of the request: what changed after it was made, up to the given moment."""
    found: dict[UUID, list[tuple[CaseEvent, UUID | None]]] = {request.id: [] for request in until}
    for request_id, event, customer in case_repository.events_since_requests(session, list(found)):
        found[request_id].append((event, customer))
    return {request.id: _described(found[request.id], end) for request, end in until.items()}


def _described(events: Iterable[tuple[CaseEvent, UUID | None]], until: datetime | None) -> Changes:
    kinds, marker = set(), None
    for event, customer_user_id in events:  # oldest first
        if until is not None and event.occurred_at > until:
            break
        kind = _kind(event, customer_user_id)
        if kind is not None:
            kinds.add(kind)
            marker = str(event.id)
    return Changes(tuple(kind for kind in CaseChange if kind in kinds), marker)


def _kind(event: CaseEvent, customer_user_id: UUID | None) -> CaseChange | None:
    """None for what the approval itself caused, and for internal notes."""
    if event.event_type is _T.CUSTOMER_NOTE_ADDED:
        by_customer = event.actor_user_id == customer_user_id
        return CaseChange.CUSTOMER_WROTE if by_customer else CaseChange.STAFF_WROTE
    if event.event_type is _T.STATUS_CHANGED and event.actor_user_id is None:
        return None  # by the system: the request itself, or a reply that is listed anyway
    return _KINDS.get(event.event_type)
