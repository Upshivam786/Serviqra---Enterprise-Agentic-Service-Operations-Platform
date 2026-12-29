"""Saving a reply or an internal note at most once, however often it is sent (D85, M5).

The rules are those of D36, and so is the table: a key counts for one user, a repeat
gets the first note back, and the same key with another text, case or kind is refused.
"""

from uuid import UUID

from sqlalchemy.orm import Session

from app.models import CaseNote, CaseVisibility
from app.services import case_notes, case_policy, tool_calls
from app.services.case_policy import CallerContext


def add_note_once(
    session: Session,
    caller: CallerContext,
    case_id: UUID,
    *,
    body: str,
    visibility: CaseVisibility,
    request_id: UUID,
    hash_key: bytes,
) -> CaseNote:
    inputs = {"case_id": str(case_id), "visibility": visibility.value, "body": body}
    result, _ = tool_calls.apply_once(
        session,
        caller,
        tool=None,
        request_id=request_id,
        # A name that no tool has.
        input_hash=tool_calls.input_hash(hash_key, "api:add_note", inputs),
        case_id=case_id,
        deny_access=lambda who, case: case_policy.deny_add_note(who, case, visibility),
        change=lambda who: case_notes.add_note(
            session, who, case_id, body=body, visibility=visibility
        ),
        result_of=lambda _case, note: {"note_id": str(note.id)},
    )
    return session.get_one(CaseNote, UUID(result["note_id"]))
