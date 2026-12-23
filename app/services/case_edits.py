"""Changing a case's category and priority (parts of FR-003 and FR-004)."""

from uuid import UUID

from sqlalchemy.orm import Session

from app.models import (
    Case,
    CaseCategory,
    CaseEvent,
    CaseEventType,
    CasePriority,
    CaseVisibility,
)
from app.repositories import cases as case_repository
from app.services import audit, case_policy
from app.services.case_assignment import case_change
from app.services.case_policy import CallerContext, CaseFacts
from app.services.errors import (
    CaseNotFoundError,
    NotFoundError,
    PermissionDeniedError,
    StaleCaseError,
)

_EVENT_TYPES = {
    "category": CaseEventType.CATEGORY_CHANGED,
    "priority": CaseEventType.PRIORITY_CHANGED,
}


def edit_case(
    session: Session,
    caller: CallerContext,
    case_id: UUID,
    *,
    version: int,
    category: CaseCategory | None = None,
    priority: CasePriority | None = None,
) -> Case:
    """Set the values given; None leaves a value as it is."""
    case = case_repository.get_any(session, case_id)
    if case is None:
        raise CaseNotFoundError
    denial = case_policy.deny_edit_fields(caller, CaseFacts.of(case))
    if isinstance(denial, NotFoundError | PermissionDeniedError):
        raise denial
    # As for status changes: an outdated view explains any other denial best.
    if case.version != version:
        raise StaleCaseError
    if denial:
        raise denial

    wanted = {"category": category, "priority": priority}
    changes = {
        field: {"from": getattr(case, field).value, "to": value.value}
        for field, value in wanted.items()
        if value is not None and value != getattr(case, field)
    }
    if not changes:
        return case  # nothing to change or record

    with case_change(session):
        for field in changes:
            setattr(case, field, wanted[field])
        # Checks and increments the version; waits for a simultaneous change first.
        session.flush()
        for field, change in changes.items():
            session.add(
                CaseEvent(
                    case_id=case.id,
                    actor_user_id=caller.user_id,
                    event_type=_EVENT_TYPES[field],
                    visibility=CaseVisibility.INTERNAL,  # D5
                    details=change,
                )
            )
            session.flush()  # one at a time, so history keeps this order
        audit.record(
            session,
            action="case.updated",
            entity_type="case",
            entity_id=case.id,
            actor_user_id=caller.user_id,
            details=changes,
        )
        session.refresh(case, ["updated_at"])  # set by the database
    return case
