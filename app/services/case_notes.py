"""Replies and internal notes on a case (FR-007), and the reply that resumes it (FR-005).

Callers send no case version. Instead a note waits for the case's row, then
decides on what the case has become (D18), so a simultaneous change does not
cost the writer their text. A reply increases the version, which makes changes
based on an older view fail; an internal note leaves the case row untouched,
because customers would notice.

The text is stored as sent and appears nowhere else: not in the history, the
audit log or any error.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.orm import Session

from app.models import Case, CaseEvent, CaseEventType, CaseNote, CaseStatus, CaseVisibility
from app.models.case import MAX_TEXT_LENGTH
from app.repositories import cases as case_repository
from app.services import audit, case_policy
from app.services.caller import reload_caller_context
from app.services.case_assignment import case_change
from app.services.case_policy import CallerContext, CaseFacts
from app.services.cases import is_valid_text
from app.services.errors import CaseNotFoundError, InvalidNoteTextError


@dataclass(frozen=True)
class NotePage:
    case: Case
    notes: Sequence[CaseNote]
    total: int  # of the notes this caller may read, never of all notes


def add_reply(session: Session, caller: CallerContext, case_id: UUID, *, body: str) -> CaseNote:
    """A note the customer can read, written by them or by staff."""
    return add_note(session, caller, case_id, body=body, visibility=CaseVisibility.CUSTOMER)


def add_internal_note(
    session: Session, caller: CallerContext, case_id: UUID, *, body: str
) -> CaseNote:
    """A note only staff can read. It changes nothing a customer can see."""
    return add_note(session, caller, case_id, body=body, visibility=CaseVisibility.INTERNAL)


def add_note(
    session: Session,
    caller: CallerContext,
    case_id: UUID,
    *,
    body: str,
    visibility: CaseVisibility,
) -> CaseNote:
    # Checked before locking too, so nobody can hold up a case they may not write to.
    case = case_repository.get_any(session, case_id)
    if case is None:
        raise CaseNotFoundError
    denial = case_policy.deny_add_note(caller, CaseFacts.of(case), visibility)
    if denial:
        raise denial
    if not is_valid_text(body, MAX_TEXT_LENGTH):
        raise InvalidNoteTextError

    with case_change(session):
        case = case_repository.lock(session, case_id)
        caller = reload_caller_context(session, caller)
        if case is None or caller is None:
            raise CaseNotFoundError
        facts = CaseFacts.of(case)
        denial = case_policy.deny_add_note(caller, facts, visibility)
        if denial:
            raise denial

        # Not now(), which is from before the wait: history would show this
        # note ahead of the change it waited for.
        saved_at = case_repository.clock(session)
        note = CaseNote(
            case_id=case.id,
            author_user_id=caller.user_id,
            visibility=visibility,
            body=body,
            created_at=saved_at,
        )
        session.add(note)
        is_reply = visibility is CaseVisibility.CUSTOMER
        resumes = is_reply and case_policy.reply_moves_case(caller, facts)  # D4
        if resumes:
            denial = case_policy.deny_system_transition(facts, CaseStatus.IN_PROGRESS)
            if denial:
                raise denial
            case.status = CaseStatus.IN_PROGRESS
        if is_reply:
            case.updated_at = saved_at  # also increments the version
        session.flush()

        session.add(
            CaseEvent(
                case_id=case.id,
                actor_user_id=caller.user_id,
                event_type=CaseEventType.CUSTOMER_NOTE_ADDED
                if is_reply
                else CaseEventType.INTERNAL_NOTE_ADDED,
                visibility=visibility,
                occurred_at=saved_at,
                details={"note_id": str(note.id)},
            )
        )
        session.flush()  # before the status change it causes
        audit.record(
            session,
            action="case.note_added",
            entity_type="case",
            entity_id=case.id,
            actor_user_id=caller.user_id,
            details={"note_id": str(note.id), "visibility": visibility.value},
        )
        if resumes:
            _record_resumption(session, case.id, note, facts.status)
    return note


def _record_resumption(
    session: Session, case_id: UUID, note: CaseNote, from_status: CaseStatus
) -> None:
    """The system, not the customer, moved the case on (D4): both records have no actor."""
    session.add(
        CaseEvent(
            case_id=case_id,
            event_type=CaseEventType.STATUS_CHANGED,
            visibility=CaseVisibility.CUSTOMER,
            from_status=from_status,
            to_status=CaseStatus.IN_PROGRESS,
            occurred_at=note.created_at,
        )
    )
    audit.record(
        session,
        action="case.status_changed",
        entity_type="case",
        entity_id=case_id,
        details={
            "from_status": from_status.value,
            "to_status": CaseStatus.IN_PROGRESS.value,
            "note_id": str(note.id),
        },
    )


def latest_notes(
    session: Session,
    caller: CallerContext,
    case_id: UUID,
    visibility: CaseVisibility,
    limit: int,
    *,
    up_to_seq: int,
) -> NotePage:
    """The newest notes of one visibility, oldest first, without those saved later on."""
    case = _viewable(session, caller, case_id, {"limit": limit, "latest": True})
    if visibility not in case_policy.visible_visibilities(caller, CaseFacts.of(case)):
        return NotePage(case=case, notes=[], total=0)
    notes, total = case_repository.latest_notes(session, case_id, visibility, limit, up_to_seq)
    return NotePage(case=case, notes=notes, total=total)


def list_notes(
    session: Session, caller: CallerContext, case_id: UUID, limit: int, offset: int
) -> NotePage:
    case = _viewable(session, caller, case_id, {"limit": limit, "offset": offset})
    visible = case_policy.visible_visibilities(caller, CaseFacts.of(case))
    notes, total = case_repository.list_notes(session, case_id, visible, limit, offset)
    return NotePage(case=case, notes=notes, total=total)


def _viewable(session: Session, caller: CallerContext, case_id: UUID, details: dict) -> Case:
    """The case, if the caller may see it. Records the read where that is required."""
    case = case_repository.get_any(session, case_id)
    if case_policy.read_requires_audit(caller):
        # Committed before returning: if this fails, no note is released.
        audit.record(
            session,
            action="case.notes_viewed",
            entity_type="case",
            entity_id=case_id,
            actor_user_id=caller.user_id,
            details={"found": case is not None} | details,
        )
        session.commit()
    if case is None:
        raise CaseNotFoundError
    denial = case_policy.deny_view(caller, CaseFacts.of(case))
    if denial:
        raise denial
    return case
