"""Applying a call at most once, and recording every call of a tool (D36).

A call that changes something is identified by its user and a request ID that
the server chooses. The change, its history, its audit records and the
`tool_calls` row are saved in one transaction. So either all of it exists and
a repeat gets the first result, or none of it does and the call can be repeated.

The same rules hold for notes sent to the API with an `Idempotency-Key`. There the
client chooses the ID, which counts only for its own user.
"""

import hashlib
import hmac
import json
from collections.abc import Callable
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.models import Case, ToolCall, User
from app.repositories import cases as case_repository
from app.repositories import tool_calls as tool_call_repository
from app.services import audit
from app.services.caller import reload_caller_context
from app.services.case_assignment import one_transaction
from app.services.case_policy import CallerContext, CaseFacts
from app.services.errors import (
    CaseNotFoundError,
    DomainError,
    NotFoundError,
    PermissionDeniedError,
    RequestIdReusedError,
)

SUCCEEDED, REPEATED = "succeeded", "repeated"


def input_hash(key: bytes, name: str, inputs: dict[str, Any]) -> str:
    """Tells whether a repeat asks for the same thing, without storing what was asked."""
    content = json.dumps([name, inputs], sort_keys=True)
    return hmac.new(key, content.encode(), hashlib.sha256).hexdigest()


def apply_once[T](
    session: Session,
    caller: CallerContext,
    *,
    tool: str | None,
    request_id: UUID,
    input_hash: str,
    case_id: UUID,
    deny_access: Callable[[CallerContext, CaseFacts], DomainError | None],
    change: Callable[[CallerContext], T],
    result_of: Callable[[Case, T], dict[str, Any]],
    by: dict[str, str] | None = None,
) -> tuple[dict[str, Any], str]:
    """The result of `change`, or the saved one if this call was applied before.

    `change` calls the service that makes the change, with all of its rules.
    `deny_access` says whether the caller may still do such a thing at all: a
    saved result is only for them. `result_of` must return no free text. `tool` is
    None for a request to the API: the change itself is recorded, as always.
    """
    with one_transaction(session):
        # Before everything else, so that a repeat waits for the first call and
        # is recognized whatever has happened to the case since.
        tool_call_repository.lock(session, caller.user_id, request_id)
        current = reload_caller_context(session, caller)
        if current is None:
            raise CaseNotFoundError
        saved = tool_call_repository.get(session, caller.user_id, request_id)
        if saved is None:
            changed = change(current)
            session.flush()
            result = result_of(case_repository.get_any(session, case_id), changed)
            session.add(
                ToolCall(
                    user_id=current.user_id,
                    request_id=request_id,
                    input_hash=input_hash,
                    result=result,
                )
            )
            session.flush()
        else:
            _check_access(session, current, case_id, deny_access)
            if not hmac.compare_digest(saved.input_hash, input_hash):
                raise RequestIdReusedError
            result = saved.result
        outcome = REPEATED if saved else SUCCEEDED
        if tool is not None:
            record_call(session, tool, current.user_id, request_id, outcome, by=by)
    return result, outcome


def _check_access(
    session: Session,
    caller: CallerContext,
    case_id: UUID,
    deny_access: Callable[[CallerContext, CaseFacts], DomainError | None],
) -> None:
    case = case_repository.get_any(session, case_id)
    denial = deny_access(caller, CaseFacts.of(case)) if case else CaseNotFoundError()
    # What has become of the case does not matter, only who may know about it.
    if isinstance(denial, NotFoundError | PermissionDeniedError):
        raise CaseNotFoundError


def record_call(
    session: Session,
    tool: str,
    user_id: UUID,
    request_id: UUID,
    outcome: str,
    *,
    by: dict[str, str] | None = None,
) -> None:
    """Add the audit record of one call: `outcome` is a fixed word or an error code.

    `by` names the agent and the run, if it was not code that acts for the person directly.
    """
    known = session.get(User, user_id) is not None
    audit.record(
        session,
        action="tool.called",
        entity_type="tool_call",
        entity_id=request_id,
        actor_user_id=user_id if known else None,
        details={"tool": tool, "outcome": outcome} | (by or {}),
    )
