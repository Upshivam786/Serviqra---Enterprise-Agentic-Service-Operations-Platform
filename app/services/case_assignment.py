"""Assigning and claiming cases (FR-006).

case_policy decides; this module reads the facts under row locks and writes
the case, its history and the audit record in one transaction. The locks keep
the team, membership and user as they were checked until the case is saved.
The case itself is protected by its version: of two simultaneous changes, the
second to save finds the version moved on and is refused with a 409.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

from sqlalchemy import event
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from app.models import Case, CaseEvent, CaseEventType, CaseVisibility, RoleName
from app.repositories import cases as case_repository
from app.repositories import support_teams as team_repository
from app.services import audit, case_policy
from app.services.case_policy import CallerContext, CaseFacts, EligibilityFacts
from app.services.errors import (
    AssigneeNotEligibleError,
    CaseNotFoundError,
    ConcurrentUpdateError,
    StaleCaseError,
    TeamNotFoundError,
)

LOCK_TIMEOUT_MS = 5000
_LOCK_NOT_AVAILABLE, _DEADLOCK_DETECTED = "55P03", "40P01"
_JOINED = "joined_case_changes"


@contextmanager
def case_change(session: Session) -> Iterator[None]:
    """Commit everything in the block, or roll all of it back.

    Inside one_transaction it does neither: the outer block does, for everything.
    """
    if session.info.get(_JOINED):
        yield
        return
    try:
        team_repository.set_lock_timeout(session, LOCK_TIMEOUT_MS)
        yield
        session.commit()
    except StaleDataError:
        session.rollback()
        raise StaleCaseError from None
    except DBAPIError as exc:
        session.rollback()
        if getattr(exc.orig, "sqlstate", None) in (_LOCK_NOT_AVAILABLE, _DEADLOCK_DETECTED):
            raise ConcurrentUpdateError from None
        raise
    except Exception:
        session.rollback()
        raise


@contextmanager
def one_transaction(session: Session) -> Iterator[None]:
    """Save every case_change in the block together, or none of them."""

    def refuse(_session: Session) -> None:
        if session.info.get(_JOINED):
            raise RuntimeError("a service committed inside one_transaction")

    event.listen(session, "before_commit", refuse)
    try:
        with case_change(session):
            session.info[_JOINED] = True
            try:
                yield
            finally:
                del session.info[_JOINED]
    finally:
        event.remove(session, "before_commit", refuse)


def lock_eligibility(session: Session, team_id: UUID, user_id: UUID) -> EligibilityFacts:
    team_active = team_repository.lock_team(session, team_id)
    if team_active is None:
        raise TeamNotFoundError
    is_member = team_repository.lock_membership(session, team_id, user_id)
    user_active = team_repository.lock_user(session, user_id)
    roles = team_repository.role_names(session, user_id)
    return EligibilityFacts(
        team_active=team_active,
        is_member=is_member,
        user_active=user_active,
        # An agent who is also a customer is refused every case operation (R3).
        is_support_agent=RoleName.SUPPORT_AGENT in roles
        and not case_policy.has_role_conflict(roles),
    )


def _id(value: UUID | None) -> str | None:
    return str(value) if value else None


def add_assignment_events(
    session: Session,
    caller: CallerContext,
    case: Case,
    old_team_id: UUID | None,
    old_assignee_id: UUID | None,
    *,
    claimed: bool = False,
) -> None:
    """Record in the history how the saved team and assignee differ from the old ones."""

    def add_event(event_type: CaseEventType, old: UUID | None, new: UUID | None) -> None:
        session.add(
            CaseEvent(
                case_id=case.id,
                actor_user_id=caller.user_id,
                event_type=event_type,
                visibility=CaseVisibility.INTERNAL,  # D5: customers never see these
                details={"from": _id(old), "to": _id(new)},
            )
        )
        session.flush()  # one at a time, so history keeps this order

    if case.team_id != old_team_id:
        add_event(CaseEventType.TEAM_ASSIGNED, old_team_id, case.team_id)
    if case.assigned_to_user_id != old_assignee_id:
        if claimed:
            event_type = CaseEventType.CLAIMED
        elif case.assigned_to_user_id is None:
            event_type = CaseEventType.UNASSIGNED
        else:
            event_type = CaseEventType.ASSIGNED
        add_event(event_type, old_assignee_id, case.assigned_to_user_id)


def assignment_details(
    case: Case, old_team_id: UUID | None, old_assignee_id: UUID | None
) -> dict[str, str | None]:
    """The old and new team and assignee, for the audit record."""
    return {
        "from_team_id": _id(old_team_id),
        "to_team_id": _id(case.team_id),
        "from_assignee_id": _id(old_assignee_id),
        "to_assignee_id": _id(case.assigned_to_user_id),
    }


def _save(
    session: Session,
    caller: CallerContext,
    case: Case,
    *,
    team_id: UUID | None,
    assignee_id: UUID | None,
    claimed: bool = False,
) -> None:
    old_team_id, old_assignee_id = case.team_id, case.assigned_to_user_id
    case.team_id, case.assigned_to_user_id = team_id, assignee_id
    # Checks and increments the version; waits for a simultaneous change first.
    session.flush()

    add_assignment_events(session, caller, case, old_team_id, old_assignee_id, claimed=claimed)
    audit.record(
        session,
        action="case.claimed" if claimed else "case.assignment_changed",
        entity_type="case",
        entity_id=case.id,
        actor_user_id=caller.user_id,
        details=assignment_details(case, old_team_id, old_assignee_id),
    )
    session.refresh(case, ["updated_at"])  # set by the database


def assign_case(
    session: Session,
    caller: CallerContext,
    case_id: UUID,
    *,
    version: int,
    team_id: UUID | None,
    assignee_id: UUID | None,
) -> Case:
    """Set the team and assignee of a case: assigns, reassigns and unassigns.

    No assignee puts the case in the team's queue; no team either returns it to
    triage (D2). `version` is the one the caller last saw.
    """
    case = case_repository.get_any(session, case_id)
    if case is None:
        raise CaseNotFoundError
    denial = case_policy.deny_assignment(caller, CaseFacts.of(case))
    if denial:
        raise denial
    if case.version != version:
        raise StaleCaseError
    if team_id is None and assignee_id is not None:
        raise AssigneeNotEligibleError
    if (team_id, assignee_id) == (case.team_id, case.assigned_to_user_id):
        return case  # nothing to change or record

    with case_change(session):
        if team_id is not None:
            if assignee_id is not None:
                denial = case_policy.deny_eligibility(
                    lock_eligibility(session, team_id, assignee_id)
                )
            else:
                team_active = team_repository.lock_team(session, team_id)
                if team_active is None:
                    raise TeamNotFoundError
                denial = case_policy.deny_team(team_active)
            if denial:
                raise denial
        _save(session, caller, case, team_id=team_id, assignee_id=assignee_id)
    return case


def claim_case(session: Session, caller: CallerContext, case_id: UUID) -> Case:
    """Assign an unassigned case of the agent's team to the agent (R4)."""
    case = case_repository.get_any(session, case_id)
    if case is None:
        raise CaseNotFoundError
    facts = CaseFacts.of(case)
    denial = case_policy.deny_claim(caller, facts)
    if denial:
        raise denial
    with case_change(session):
        eligibility = lock_eligibility(session, case.team_id, caller.user_id)
        denial = case_policy.deny_claim(caller, facts, eligibility)
        if denial:
            raise denial
        _save(
            session,
            caller,
            case,
            team_id=case.team_id,
            assignee_id=caller.user_id,
            claimed=True,
        )
    return case
