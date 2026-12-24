"""AI drafts of a case, for staff. The services decide who may do what.

For customers and everyone else, drafts do not exist: every route answers as for
a hidden case. Nothing here sends or changes anything until a part is accepted.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, status

from app.api.v1.pagination import PageOffset
from app.models import DraftPart
from app.schemas.draft import (
    ClassificationAcceptRequest,
    DraftListResponse,
    DraftRejectRequest,
    DraftResponse,
    ReplyAcceptRequest,
    ReplyPreviewRequest,
    ReplyPreviewResponse,
    draft_list_response,
    draft_response,
    preview_response,
)
from app.schemas.error import error_responses
from app.security.dependencies import CurrentCaller, DraftLimitsDep, DraftModelDep, SessionDep
from app.services import draft_decisions, drafts
from app.services.errors import (
    CaseClosedError,
    CaseNotFoundError,
    CasePermissionError,
    ConcurrentUpdateError,
    DraftBudgetError,
    DraftDecidedError,
    DraftExpiredError,
    DraftLimitError,
    DraftNotFoundError,
    DraftOutdatedError,
    DraftsOffError,
    InvalidNoteTextError,
    NothingToDecideError,
    RoleConflictError,
    SampleCaseOnlyError,
    ServiceBusyError,
    SourceLossNotConfirmedError,
    SourcesNotEditableError,
    StaleCaseError,
)

router = APIRouter(prefix="/cases/{case_id}/drafts", tags=["drafts"])

_READING = (RoleConflictError, CaseNotFoundError)
_AS_AGENT = (*_READING, CasePermissionError, CaseClosedError, SampleCaseOnlyError)
_DECIDING = (
    *_AS_AGENT,
    DraftNotFoundError,
    NothingToDecideError,
    DraftDecidedError,
    DraftExpiredError,
    DraftOutdatedError,
    ConcurrentUpdateError,
)


@router.post(
    "",
    status_code=status.HTTP_202_ACCEPTED,
    responses=error_responses(
        *_AS_AGENT,
        DraftsOffError,
        DraftLimitError,
        DraftBudgetError,
        ServiceBusyError,
        ConcurrentUpdateError,
    ),
)
def request_draft(
    case_id: UUID,
    caller: CurrentCaller,
    session: SessionDep,
    model: DraftModelDep,
    limits: DraftLimitsDep,
) -> DraftResponse:
    """Ask for a draft, as the assigned agent. It is made in the background: read it later.

    Asking again while one is being made gives the same one. A new one replaces an open one.
    """
    run = drafts.request_draft(session, caller, case_id, model, limits)
    return draft_response(draft_decisions.get_draft(session, caller, case_id, run.id))


@router.get("", responses=error_responses(*_READING))
def list_drafts(
    case_id: UUID,
    caller: CurrentCaller,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: PageOffset = 0,
) -> DraftListResponse:
    """Newest first. For staff who may read the internal notes of the case."""
    page = draft_decisions.list_drafts(session, caller, case_id, limit, offset)
    return draft_list_response(page)


@router.get("/{draft_id}", responses=error_responses(*_READING, DraftNotFoundError))
def get_draft(
    case_id: UUID, draft_id: UUID, caller: CurrentCaller, session: SessionDep
) -> DraftResponse:
    """What the AI drafted, its sources, and separately what a person decided."""
    return draft_response(draft_decisions.get_draft(session, caller, case_id, draft_id))


@router.post(
    "/{draft_id}/classification/accept", responses=error_responses(*_DECIDING, StaleCaseError)
)
def accept_classification(
    case_id: UUID,
    draft_id: UUID,
    body: ClassificationAcceptRequest,
    caller: CurrentCaller,
    session: SessionDep,
) -> DraftResponse:
    """Set the category and priority of the case, as suggested or edited."""
    view = draft_decisions.accept_classification(
        session,
        caller,
        case_id,
        draft_id,
        version=body.version,
        category=body.category,
        priority=body.priority,
    )
    return draft_response(view)


@router.post("/{draft_id}/classification/reject", responses=error_responses(*_DECIDING))
def reject_classification(
    case_id: UUID,
    draft_id: UUID,
    body: DraftRejectRequest,
    caller: CurrentCaller,
    session: SessionDep,
) -> DraftResponse:
    part = DraftPart.CLASSIFICATION
    return draft_response(
        draft_decisions.reject(session, caller, case_id, draft_id, part, reason=body.reason)
    )


@router.post(
    "/{draft_id}/reply/preview",
    responses=error_responses(
        *_AS_AGENT,
        DraftNotFoundError,
        NothingToDecideError,
        DraftOutdatedError,
        SourcesNotEditableError,
    ),
)
def preview_reply(
    case_id: UUID,
    draft_id: UUID,
    body: ReplyPreviewRequest,
    caller: CurrentCaller,
    session: SessionDep,
) -> ReplyPreviewResponse:
    """What the customer would get, with a warning for each sentence that lost its source.

    Changes nothing. Show the warning, and send its sentences back when accepting.
    """
    return preview_response(
        draft_decisions.preview_reply(session, caller, case_id, draft_id, text=body.text)
    )


@router.post(
    "/{draft_id}/reply/accept",
    responses=error_responses(
        *_DECIDING,
        StaleCaseError,
        SourceLossNotConfirmedError,
        SourcesNotEditableError,
        InvalidNoteTextError,
    ),
)
def accept_reply(
    case_id: UUID,
    draft_id: UUID,
    body: ReplyAcceptRequest,
    caller: CurrentCaller,
    session: SessionDep,
) -> DraftResponse:
    """Send the final text to the customer, as drafted or edited, as your own reply."""
    view = draft_decisions.accept_reply(
        session,
        caller,
        case_id,
        draft_id,
        version=body.version,
        text=body.text,
        confirmed_sentences=body.confirmed_sentences,
    )
    return draft_response(view)


@router.post("/{draft_id}/reply/reject", responses=error_responses(*_DECIDING))
def reject_reply(
    case_id: UUID,
    draft_id: UUID,
    body: DraftRejectRequest,
    caller: CurrentCaller,
    session: SessionDep,
) -> DraftResponse:
    """The customer gets nothing. Say why, so that drafts can be improved."""
    part = DraftPart.REPLY
    return draft_response(
        draft_decisions.reject(session, caller, case_id, draft_id, part, reason=body.reason)
    )
