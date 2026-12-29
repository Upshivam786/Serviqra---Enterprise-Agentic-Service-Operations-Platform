"""Creating, listing and viewing cases (FR-001, FR-002, FR-007, FR-009).

Every decision about who may do what comes from case_policy; this module
collects the facts, runs the transaction and records history and audit events.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from sqlalchemy.orm import Session

from app.models import (
    Case,
    CaseCategory,
    CaseEvent,
    CaseEventContent,
    CaseEventType,
    CaseStatus,
    CaseVisibility,
)
from app.models.case import MAX_SUBJECT_LENGTH, MAX_TEXT_LENGTH
from app.repositories import cases as case_repository
from app.repositories import orders as order_repository
from app.services import audit, case_policy
from app.services.case_policy import CallerContext, CaseFacts
from app.services.errors import (
    CaseNotFoundError,
    InvalidCaseTextError,
    OrderNotAvailableError,
)


class AssignedFilter(StrEnum):
    ME = "me"
    NONE = "none"


@dataclass(frozen=True)
class CasePage:
    cases: Sequence[Case]
    total: int  # of the cases this caller may see, never of all cases


@dataclass(frozen=True)
class CaseDetail:
    """A case and the part of its history the caller may read.

    Use `events`, never `case.events` or `case.notes`: those relationships are
    not filtered by visibility. The same goes for `content`, the reasons and
    resolution summaries by event ID, and `event.content`.
    """

    case: Case
    events: Sequence[CaseEvent]
    content: Mapping[UUID, CaseEventContent]


def is_valid_text(value: str, max_length: int) -> bool:
    """Not blank, not too long, and possible to store."""
    try:
        value.encode()  # refuses lone surrogates, which cannot be stored
    except UnicodeEncodeError:
        return False
    # PostgreSQL text cannot hold NUL characters.
    return bool(value.strip()) and len(value) <= max_length and "\x00" not in value


def create_case(
    session: Session,
    caller: CallerContext,
    *,
    subject: str,
    description: str,
    category: CaseCategory = CaseCategory.GENERAL_INQUIRY,
    order_id: UUID | None = None,
) -> Case:
    """Open a case for the calling customer, with its first history and audit records."""
    denial = case_policy.deny_create(caller)
    if denial:
        raise denial
    if not (
        is_valid_text(subject, MAX_SUBJECT_LENGTH) and is_valid_text(description, MAX_TEXT_LENGTH)
    ):
        raise InvalidCaseTextError
    if (
        order_id is not None
        and order_repository.get_for_customer(session, caller.customer_id, order_id) is None
    ):
        # Same answer for "missing" and "not yours", so IDs cannot be probed.
        raise OrderNotAvailableError

    try:
        case = Case(
            customer_id=caller.customer_id,
            order_id=order_id,
            created_by_user_id=caller.user_id,
            subject=subject,
            description=description,
            category=category,
            status=CaseStatus.OPEN,
        )
        session.add(case)
        session.flush()  # assigns the case number
        session.add(
            CaseEvent(
                case_id=case.id,
                actor_user_id=caller.user_id,
                event_type=CaseEventType.CREATED,
                visibility=CaseVisibility.CUSTOMER,
                to_status=CaseStatus.OPEN,
            )
        )
        # Identifiers and enum values only: never the subject or description.
        audit.record(
            session,
            action="case.created",
            entity_type="case",
            entity_id=case.id,
            actor_user_id=caller.user_id,
            details={
                "case_number": case.case_number,
                "category": category.value,
                "order_id": str(order_id) if order_id else None,
            },
        )
        session.commit()
    except Exception:
        # Explicit, so a caller that handles the error cannot commit a partial case.
        session.rollback()
        raise
    return case


def list_cases(
    session: Session,
    caller: CallerContext,
    limit: int,
    offset: int,
    *,
    assigned: AssignedFilter | None = None,
    status: CaseStatus | None = None,
) -> CasePage:
    """The cases the caller may see. The filters only leave some of these out."""
    if assigned and (denial := case_policy.deny_assignment_filter(caller)):
        raise denial
    only = case_repository.CaseFilter(
        status=status,
        assignee_id=caller.user_id if assigned is AssignedFilter.ME else None,
        unassigned=assigned is AssignedFilter.NONE,
    )
    scope = case_policy.case_scope(caller)
    if scope.every_case:
        cases, total = case_repository.list_all(session, limit, offset, only)
    else:
        cases, total = case_repository.list_matching(
            session,
            limit,
            offset,
            only,
            customer_id=scope.customer_id,
            assignee_id=scope.assignee_id,
            queue_team_ids=scope.queue_team_ids,
        )
    if case_policy.read_requires_audit(caller):
        # Committed before returning: if this fails, no case data is released.
        audit.record(
            session,
            action="case.listed",
            entity_type="case",
            actor_user_id=caller.user_id,
            details={
                "limit": limit,
                "offset": offset,
                **({"assigned": assigned.value} if assigned else {}),
                **({"status": status.value} if status else {}),
                "case_ids": [str(case.id) for case in cases],
            },
        )
        session.commit()
    return CasePage(cases=cases, total=total)


def get_case(session: Session, caller: CallerContext, case_id: UUID) -> CaseDetail:
    case = case_repository.get_any(session, case_id)
    if case_policy.read_requires_audit(caller):
        # Committed before returning: if this fails, no case data is released.
        audit.record(
            session,
            action="case.viewed",
            entity_type="case",
            entity_id=case_id,
            actor_user_id=caller.user_id,
            details={"found": case is not None},
        )
        session.commit()
    if case is None:
        raise CaseNotFoundError
    facts = CaseFacts.of(case)
    denial = case_policy.deny_view(caller, facts)
    if denial:
        raise denial
    visibilities = case_policy.visible_visibilities(caller, facts)
    return CaseDetail(
        case=case,
        events=case_repository.list_events(session, case.id, visibilities),
        content=case_repository.event_content(session, case.id, visibilities),
    )
